//! What `siso-disk capacity --no-cpu --json` measures and decides for one job of unstated size.
use crate::state::flock;
use crate::{Fail, Result, CLAIMS_UNREADABLE, GIB};
use serde_json::Value;
use std::ffi::CString;
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::time::{Duration, Instant};

const CLAIM_LIMIT: usize = 128;
const RECORD: usize = 36;
const MAGIC: &[u8] = b"DSK1";
const STATES: [&str; 5] = ["healthy", "watch", "constrained", "hold", "emergency"];
const HOLD: usize = 3;

/// Live claims of other foreground jobs, in bytes.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Claims {
    pub batches: usize,
    pub jobs: i128,
    pub disk: i128,
    pub ram: i128,
    pub floor: i128,
}

/// Bytes, or None where the machine gave no usable reading.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct Memory {
    pub total: Option<i128>,
    pub avail: Option<i128>,
    /// Linux only: the machine without this process's own cgroup limit, and the widest cgroup limit.
    pub host: Option<(Option<i128>, Option<i128>)>,
    pub shared: Option<(i128, i128)>,
    pub psi_avg10: Option<f64>,
    pub level: Option<i128>,
    pub pressure_level: Option<i128>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Report {
    pub ready: bool,
    pub reasons: Vec<&'static str>,
    pub free: i128,
    pub floor: i128,
    pub claims: Claims,
    pub ram_avail: i128,
    pub ram_reserve: i128,
    pub ram_budget: i128,
}

fn unsafe_storage() -> io::Error {
    io::Error::other("unsafe claim storage")
}

fn check(file: &File, directory: bool) -> io::Result<()> {
    let s = file.metadata()?;
    let right = if directory { s.is_dir() } else { s.is_file() && s.nlink() == 1 };
    // SAFETY: geteuid has no preconditions and cannot fail.
    if !right || s.uid() != unsafe { libc::geteuid() } || s.mode() & 0o077 != 0 {
        return Err(unsafe_storage());
    }
    Ok(())
}

fn open_at(dir: &File, name: &str) -> io::Result<File> {
    let name = CString::new(name)?;
    let flags = libc::O_RDONLY | libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC;
    // SAFETY: `dir` is open, `name` is NUL-terminated, and the new descriptor is owned only by the returned File.
    unsafe {
        match libc::openat(dir.as_raw_fd(), name.as_ptr(), flags) {
            -1 => Err(io::Error::last_os_error()),
            fd => Ok(File::from_raw_fd(fd)),
        }
    }
}

fn read_claims_io(folder: &Path) -> io::Result<Claims> {
    let root = match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(folder)
    {
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Claims::default()),
        opened => opened?,
    };
    check(&root, true)?;
    let begin = Instant::now();
    while !flock(&root, libc::LOCK_SH | libc::LOCK_NB)? {
        if begin.elapsed() >= Duration::from_secs(1) {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    let (mut total, mut damaged) = (Claims::default(), 0);
    // Listed only now: an older listing can miss a slot made while we waited for the lock.
    for entry in fs::read_dir(folder)? {
        let name = entry?.file_name().into_string().map_err(|_| unsafe_storage())?;
        if !(0..CLAIM_LIMIT).any(|i| i.to_string() == name) {
            return Err(unsafe_storage());
        }
        let mut slot = open_at(&root, &name)?;
        check(&slot, false)?;
        let idle = flock(&slot, libc::LOCK_SH | libc::LOCK_NB)?;
        let mut raw = Vec::with_capacity(RECORD + 1);
        (&mut slot).take(RECORD as u64 + 1).read_to_end(&mut raw)?;
        let intact = raw.len() == RECORD && raw.starts_with(MAGIC);
        if idle {
            // Bytes left by a job that ended weigh nothing.
            damaged += usize::from(!raw.is_empty() && !intact);
            continue;
        }
        let field = |i: usize| i128::from(u64::from_be_bytes(raw[4 + 8 * i..12 + 8 * i].try_into().unwrap()));
        if !intact {
            return Err(unsafe_storage());
        }
        let (jobs, disk, ram, floor) = (field(0), field(1), field(2), field(3));
        if !(1..=65536).contains(&jobs) || disk.min(ram) == 0 || disk.max(ram).max(floor) >= 1 << 63 {
            return Err(unsafe_storage());
        }
        total.batches += 1;
        total.jobs += jobs;
        total.disk += disk;
        total.ram += ram;
        total.floor = total.floor.max(floor);
    }
    if damaged > 0 && total.batches + damaged == CLAIM_LIMIT {
        return Err(unsafe_storage());
    }
    Ok(total)
}

pub fn read_claims(folder: &Path) -> Result<Claims> {
    read_claims_io(folder).map_err(|_| CLAIMS_UNREADABLE)
}

/// Bytes an ordinary user may still write. None on a read-only or unreadable disk.
#[allow(clippy::unnecessary_cast)] // The field widths differ between macOS and Linux.
pub fn free_bytes(path: &Path) -> Option<i128> {
    let path = CString::new(path.as_os_str().as_bytes()).ok()?;
    // SAFETY: statvfs is plain data, the path is NUL-terminated, and the result is read only on success.
    let s = unsafe {
        let mut s: libc::statvfs = std::mem::zeroed();
        if libc::statvfs(path.as_ptr(), &mut s) != 0 {
            return None;
        }
        s
    };
    if s.f_frsize == 0 || s.f_flag as u64 & libc::ST_RDONLY as u64 != 0 {
        return None;
    }
    Some(s.f_bavail as i128 * s.f_frsize as i128)
}

/// Rising pressure counts at once. Falling pressure has to clear each line by five points.
fn pressure_state(free: i128, floor: i128, previous: usize) -> usize {
    [140, 115, 100, 50]
        .iter()
        .enumerate()
        .filter(|(i, bound)| free * 100 < floor * (*bound + if previous > *i { 5 } else { 0 }))
        .count()
}

fn state_index(name: &Value) -> usize {
    STATES.iter().position(|s| name.as_str() == Some(s)).unwrap_or(0)
}

/// The state that the disk guard last wrote. Unreadable counts as healthy, as it does in siso-disk.
pub fn previous_state(heartbeat: &Path) -> usize {
    let Some(data) = fs::read(heartbeat).ok().and_then(|raw| serde_json::from_slice::<Value>(&raw).ok()) else {
        return 0;
    };
    if data["v"].as_f64() == Some(2.0) {
        return data["state"].as_u64().map_or(0, |i| if i < 5 { i as usize } else { 0 });
    }
    state_index(&data["disk"]["state"])
}

fn memory_reasons(m: &Memory) -> Vec<&'static str> {
    let low = |total: Option<i128>, avail: Option<i128>| {
        matches!((total, avail), (Some(t), Some(a)) if t > 0 && a * 1000 / t < 100)
    };
    let mut out = Vec::new();
    if low(m.total, m.avail) || m.host.is_some_and(|(t, a)| low(t, a)) || m.avail == Some(0) {
        out.push("memory-low");
    }
    if m.psi_avg10.is_some_and(|v| v >= 20.0) {
        out.push("memory-psi");
    }
    if matches!(m.pressure_level, Some(2 | 4)) || m.level.is_some_and(|v| v < 20) {
        out.push("memory-pressure");
    }
    out
}

/// `previous` is the guard's last state, given only when the path is on the root disk that the guard watches.
pub fn decide(floor: i128, free: Option<i128>, mem: &Memory, claims: Claims, previous: Option<usize>) -> Result<Report> {
    let reserve = |total: i128| (total + 9) / 10;
    let room = |total: Option<i128>, avail: Option<i128>, claimed: i128| match (total, avail) {
        (Some(t), Some(a)) if t > 0 && (0..=t).contains(&a) => Some(a - reserve(t) - claimed),
        _ => None,
    };
    // Jobs share the machine and its widest limit, so claims count there. A narrower limit is this command's own.
    let mut rooms = vec![room(mem.total, mem.avail, if mem.host.is_some() { 0 } else { claims.ram })];
    if let Some((total, avail)) = mem.shared {
        rooms.push(room(Some(total), Some(avail), claims.ram));
    }
    if let Some((total, avail)) = mem.host {
        rooms.push(room(total, avail, claims.ram));
    }
    let ram = rooms.into_iter().collect::<Option<Vec<_>>>().and_then(|r| r.into_iter().min());
    let ram = ram.ok_or(Fail("ram-probe-unavailable"))?;
    let free = free.ok_or(Fail("disk-probe-unavailable"))?;
    let floor = floor.max(claims.floor);

    let mut reasons = Vec::new();
    if free - floor - claims.disk < 0 {
        reasons.push("disk-floor");
    }
    if ram < 0 {
        reasons.push("ram-floor");
    }
    if claims.batches >= CLAIM_LIMIT {
        reasons.push("claim-limit");
    }
    if claims.jobs > 0 && !reasons.is_empty() {
        reasons.push("active-claims");
    }
    reasons.extend(memory_reasons(mem));
    if reasons.is_empty() && previous.is_some_and(|p| pressure_state(free, floor, p) == HOLD) {
        reasons.push("disk-recovery");
    }
    Ok(Report {
        ready: reasons.is_empty(),
        reasons,
        free,
        floor,
        claims,
        ram_avail: mem.avail.unwrap_or(0),
        ram_reserve: reserve(mem.total.unwrap_or(0)),
        ram_budget: ram.max(0),
    })
}

/// Read this machine. `state` is siso-disk's own folder.
pub fn report(home: &Path, state: &Path, floor_gib: i128, memory: impl FnOnce() -> Memory) -> Result<Report> {
    let claims = read_claims(&state.join("claims-v1"))?;
    let free = free_bytes(home);
    let guarded = match (fs::metadata(home), fs::metadata("/")) {
        (Ok(home), Ok(root)) => home.dev() == root.dev(),
        _ => false,
    };
    let previous = guarded.then(|| previous_state(&state.join("heartbeat.json")));
    decide(floor_gib * GIB, free, &memory(), claims, previous)
}
