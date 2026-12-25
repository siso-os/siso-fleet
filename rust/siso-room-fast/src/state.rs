//! Locked state files under `~/.local/state/siso/room-v1`. A kernel lock is the only proof that a job is alive.
use crate::{Fail, Result, BAD_JSON, CLAIMS_UNREADABLE, INCOMPLETE, PROBE_ERROR, STATE_UNSAFE};
use serde_json::Value;
use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, Read};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, FileExt, MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::time::{Duration, Instant};

pub const START_WINDOW: i128 = 15;
pub const START_JOURNAL: &str = "agent-starts-v2";
const LEGACY_JOURNAL: &str = "agent-starts";
const JOURNAL_LIMIT: u64 = 64 * 1024;

/// What a running job reserved, in MiB.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Job {
    pub ram: i128,
    pub disk: i128,
}

/// One agent start: Unix seconds, and the MiB it was charged.
pub type Start = (i128, i128);

pub fn uid() -> u32 {
    // SAFETY: getuid has no preconditions and cannot fail.
    unsafe { libc::getuid() }
}

/// Returns false when somebody else holds the lock and `op` has LOCK_NB.
pub fn flock(file: &File, op: i32) -> io::Result<bool> {
    loop {
        // SAFETY: the descriptor is open for as long as `file` is borrowed.
        if unsafe { libc::flock(file.as_raw_fd(), op) } == 0 {
            return Ok(true);
        }
        let e = io::Error::last_os_error();
        match e.kind() {
            io::ErrorKind::Interrupted => continue,
            io::ErrorKind::WouldBlock => return Ok(false),
            _ => return Err(e),
        }
    }
}

/// Open a file only this account can read, never through a link.
pub fn private_file(path: &Path, create: bool) -> Result<File> {
    let file = OpenOptions::new()
        .read(true)
        .write(true)
        .create(create)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let info = file.metadata()?;
    if !info.is_file() || info.uid() != uid() || info.nlink() != 1 || info.mode() & 0o077 != 0 {
        return Err(STATE_UNSAFE);
    }
    Ok(file)
}

fn private_dir(path: &Path) -> io::Result<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    match DirBuilder::new().mode(0o700).create(path) {
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists && path.is_dir() => Ok(()),
        done => done,
    }
}

fn state_dir(root: &Path) -> Result<()> {
    private_dir(root)?;
    let info = fs::symlink_metadata(root)?;
    if !info.is_dir() || info.uid() != uid() || info.mode() & 0o077 != 0 {
        return Err(STATE_UNSAFE);
    }
    Ok(())
}

/// A non-negative whole number. Python's `count` also refuses booleans and floats.
fn count(v: &Value) -> Result<i128> {
    v.as_u64().map(i128::from).ok_or(PROBE_ERROR)
}

fn read_all(mut file: &File) -> Result<Vec<u8>> {
    let mut raw = Vec::new();
    file.read_to_end(&mut raw)?;
    Ok(raw)
}

fn active_job(slot: &File) -> Result<Job> {
    if slot.metadata()?.len() > 512 {
        return Err(CLAIMS_UNREADABLE);
    }
    let record: Value = serde_json::from_slice(&read_all(slot)?).map_err(|_| BAD_JSON)?;
    let record = record.as_object().ok_or(PROBE_ERROR)?;
    let digest = record.get("digest").ok_or(INCOMPLETE)?.as_str().ok_or(PROBE_ERROR)?;
    if digest.len() != 64 || !digest.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return Err(CLAIMS_UNREADABLE);
    }
    let size = |key: &str| match count(record.get(key).ok_or(INCOMPLETE)?)? {
        0 => Err(CLAIMS_UNREADABLE),
        n => Ok(n),
    };
    Ok(Job { ram: size("ram")?, disk: size("disk")? })
}

/// The host's admission lock, and every idle slot, until dropped.
pub struct Admission {
    pub active: Vec<Job>,
    _locks: Vec<File>,
}

pub fn admission(root: &Path) -> Result<Admission> {
    state_dir(root)?;
    let mutex = private_file(&root.join("admission"), true)?;
    flock(&mutex, libc::LOCK_EX)?;
    let mut names = Vec::new();
    for entry in fs::read_dir(root)? {
        if let Ok(name) = entry?.file_name().into_string() {
            if name == "0" || (!name.starts_with('0') && !name.is_empty() && name.bytes().all(|b| b.is_ascii_digit())) {
                names.push(name);
            }
        }
    }
    // Numeric order, for numbers of any length.
    names.sort_by(|a, b| (a.len(), a).cmp(&(b.len(), b)));
    let (mut active, mut locks) = (Vec::new(), vec![mutex]);
    for name in names {
        let slot = private_file(&root.join(name), true)?;
        if !flock(&slot, libc::LOCK_EX | libc::LOCK_NB)? {
            active.push(active_job(&slot)?);
        }
        locks.push(slot);
    }
    Ok(Admission { active, _locks: locks })
}

/// Starts from the last 15 seconds. One from the future means the clock went back, and nothing may start.
pub fn pending_starts(journal: &File, now: i128) -> Result<Vec<Start>> {
    if journal.metadata()?.len() > JOURNAL_LIMIT {
        return Err(CLAIMS_UNREADABLE);
    }
    let raw = read_all(journal)?;
    if raw.is_empty() {
        return Ok(Vec::new());
    }
    let old: Value = serde_json::from_slice(&raw).map_err(|_| BAD_JSON)?;
    let mut starts = Vec::new();
    for row in old.as_array().ok_or(CLAIMS_UNREADABLE)? {
        let (when, peak) = match row {
            // Version 1 kept only timestamps. Charge 1 GiB for any such start still in flight.
            Value::Number(n) if n.is_i64() || n.is_u64() => (count(row)?, 1024),
            Value::Array(pair) if pair.len() == 2 => {
                let when = count(&pair[0])?;
                if when > now {
                    return Err(CLAIMS_UNREADABLE);
                }
                (when, count(&pair[1])?)
            }
            _ => return Err(PROBE_ERROR),
        };
        if when > now || peak == 0 {
            return Err(CLAIMS_UNREADABLE);
        }
        if now - when < START_WINDOW {
            starts.push((when, peak));
        }
    }
    Ok(starts)
}

pub fn legacy_starts(root: &Path, now: i128) -> Result<Vec<Start>> {
    match private_file(&root.join(LEGACY_JOURNAL), false) {
        Ok(journal) => {
            flock(&journal, libc::LOCK_SH)?;
            pending_starts(&journal, now)
        }
        Err(Fail("probe-missing")) => Ok(Vec::new()),
        Err(e) => Err(e),
    }
}

pub fn write_starts(journal: &File, starts: &[Start]) -> Result<()> {
    let rows: Vec<String> = starts.iter().map(|(when, peak)| format!("[{when}, {peak}]")).collect();
    let text = format!("[{}]", rows.join(", "));
    journal.write_all_at(text.as_bytes(), 0)?;
    journal.set_len(text.len() as u64)?;
    // fsync as Python calls it. File::sync_all asks macOS for F_FULLFSYNC, which costs far more.
    // SAFETY: the descriptor is open for as long as `journal` is borrowed.
    if unsafe { libc::fsync(journal.as_raw_fd()) } != 0 {
        return Err(io::Error::last_os_error().into());
    }
    Ok(())
}

/// One of `slots` burst locks, or None after `timeout` seconds. The kernel frees it when the file closes.
pub fn burst_slot(root: &Path, slots: i64, timeout: f64) -> Result<Option<(i64, File)>> {
    // bin/siso-room makes a missing room-v1 readable by others here, and admission then refuses it for good.
    private_dir(root)?;
    let dir = root.join("burst-slots");
    private_dir(&dir)?;
    let begin = Instant::now();
    loop {
        for i in 0..slots {
            let file = private_file(&dir.join(format!("slot-{i}.lock")), true)?;
            if flock(&file, libc::LOCK_EX | libc::LOCK_NB)? {
                return Ok(Some((i, file)));
            }
        }
        if begin.elapsed().as_secs_f64() >= timeout.max(0.0) {
            return Ok(None);
        }
        std::thread::sleep(Duration::from_millis(50));
    }
}
