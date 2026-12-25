//! Which SISO machine this is, and its room for new work.
use crate::disk::{self, Report};
use crate::linux::Desktop;
use crate::process::{worker_pressure, Workers};
use crate::state::Job;
use crate::{Result, GIB, MIB, PROBE_ERROR};
use std::env;
use std::ffi::{CStr, OsStr};
use std::os::unix::ffi::OsStrExt;
use std::path::{Path, PathBuf};

pub const MINI_SYSTEM_RESERVE_GIB: i128 = 4;
pub const MINI_HOLD_GIB: i128 = 30;
pub const LAPTOP_HOLD_GIB: i128 = 20;

/// Free room after every reserve and live claim, before this request.
#[derive(Debug, Clone, PartialEq)]
pub struct Room {
    pub host: String,
    pub running: i128,
    pub ram_mib: i128,
    pub disk_mib: i128,
    pub reasons: Vec<&'static str>,
}

pub enum Machine {
    Mac { load1: f64, cores: i128 },
    Laptop(Desktop),
}

pub fn home() -> Result<PathBuf> {
    if let Some(home) = env::var_os("HOME") {
        return Ok(home.into());
    }
    // SAFETY: getpwuid returns null or a record that stays valid until the next call; nothing else calls it.
    unsafe {
        let user = libc::getpwuid(libc::getuid());
        if user.is_null() || (*user).pw_dir.is_null() {
            return Err(PROBE_ERROR);
        }
        Ok(PathBuf::from(OsStr::from_bytes(CStr::from_ptr((*user).pw_dir).to_bytes())))
    }
}

pub fn room_state(home: &Path) -> PathBuf {
    home.join(".local/state/siso/room-v1")
}

fn disk_state(home: &Path) -> PathBuf {
    env::var_os("XDG_STATE_HOME").map_or_else(|| home.join(".local/state"), PathBuf::from).join("siso-disk")
}

fn valid_host(name: &str) -> bool {
    let plain = |b: u8| b.is_ascii_lowercase() || b.is_ascii_digit();
    name.len() <= 32 && plain(name.as_bytes()[0]) && name.bytes().all(|b| plain(b) || b == b'-')
}

/// `SISO_HOST` when set, else by the machine's own name. A Mac whose name starts with a worker's is that worker, and an
/// unrecognised Mac counts as the Mini.
pub fn name_host(
    forced: Option<&str>,
    mac_name: impl FnOnce() -> Option<String>,
    workers: impl FnOnce() -> Result<Vec<String>>,
) -> Result<String> {
    let forced = forced.unwrap_or("").trim().to_lowercase();
    if !forced.is_empty() {
        return if valid_host(&forced) { Ok(forced) } else { Err(PROBE_ERROR) };
    }
    let Some(name) = mac_name() else { return Ok("laptop".to_owned()) };
    let name = name.trim().to_lowercase();
    Ok(workers()?.into_iter().find(|worker| name.starts_with(worker.as_str())).unwrap_or_else(|| "mini".to_owned()))
}

/// The private overlay's file with the names of the workers, where bin/fleet_overlay.py looks for it. `SISO_OVERLAY` names a
/// place, or switches it off. Without that, the checkout this was built from comes first and then the usual ones, because
/// `bin/siso-room` runs this program from the build cache and the checkout may be gone.
fn overlay_file(named: Option<&str>, built: &Path, home: &Path) -> Option<PathBuf> {
    const FILE: &str = "bin-siso-room.json";
    let inside = |place: &Path| {
        let tries = [place.to_owned(), place.join("factory/overlay").join(FILE), place.join(FILE)];
        tries.into_iter().find(|path| path.is_file())
    };
    let Some(named) = named.map(str::trim) else {
        let usual = [built.to_owned(), home.join(".config/siso/overlay"), home.join("Projects/siso-os")];
        return usual.iter().find_map(|place| inside(place));
    };
    if ["", "0", "false", "none", "/dev/null"].contains(&named.to_lowercase().as_str()) {
        return None;
    }
    inside(&named.strip_prefix("~/").map_or_else(|| PathBuf::from(named), |rest| home.join(rest)))
}

/// `workers` in that file, as `workers()` in bin/siso-room.py reads it. A file that cannot be used is an error, never no file.
fn read_workers(file: Option<PathBuf>) -> Result<Vec<String>> {
    let usual = || vec!["worker".to_owned()];
    let Some(file) = file else { return Ok(usual()) };
    let all: serde_json::Value = serde_json::from_slice(&std::fs::read(file)?).map_err(|_| PROBE_ERROR)?;
    let Some(workers) = all.as_object().ok_or(PROBE_ERROR)?.get("workers") else { return Ok(usual()) };
    let names = workers.as_array().and_then(|all| all.iter().map(|name| name.as_str().map(str::to_owned)).collect());
    names.ok_or(PROBE_ERROR)
}

fn workers() -> Result<Vec<String>> {
    let built = Path::new(concat!(env!("CARGO_MANIFEST_DIR"), "/../.."));
    read_workers(overlay_file(env::var("SISO_OVERLAY").ok().as_deref(), built, &home()?))
}

/// The value that `scutil --get LocalHostName` prints, from the settings file behind it.
#[cfg_attr(not(target_os = "macos"), allow(dead_code))]
fn local_host_name(plist: &str) -> Option<&str> {
    let (_, rest) = plist.split_once("<key>LocalHostName</key>")?;
    let name = rest.trim_start().strip_prefix("<string>")?.split_once("</string>")?.0.trim();
    (!name.is_empty()).then_some(name)
}

#[cfg(target_os = "macos")]
fn machine_name() -> Option<String> {
    let plist = std::fs::read_to_string("/Library/Preferences/SystemConfiguration/preferences.plist");
    if let Some(name) = plist.ok().as_deref().and_then(local_host_name) {
        return Some(name.to_owned());
    }
    let asked = std::process::Command::new("/usr/sbin/scutil").args(["--get", "LocalHostName"]).output();
    let name = asked.map(|o| String::from_utf8_lossy(&o.stdout).trim().to_owned()).unwrap_or_default();
    if !name.is_empty() {
        return Some(name);
    }
    let mut raw = [0u8; 256];
    // SAFETY: one byte is held back, so the name always ends in zero.
    unsafe { libc::gethostname(raw.as_mut_ptr().cast(), raw.len() - 1) };
    Some(String::from_utf8_lossy(raw.split(|b| *b == 0).next().unwrap_or_default()).into_owned())
}

#[cfg(not(target_os = "macos"))]
fn machine_name() -> Option<String> {
    None
}

pub fn host_name() -> Result<String> {
    name_host(env::var("SISO_HOST").ok().as_deref(), machine_name, workers)
}

/// One- and five-minute load. None when the kernel gives no usable number.
pub fn load() -> Result<(f64, f64)> {
    let mut avg = [0f64; 3];
    // SAFETY: the array holds the three numbers asked for.
    let n = unsafe { libc::getloadavg(avg.as_mut_ptr(), 3) };
    if n != 3 || avg[..2].iter().any(|v| !v.is_finite() || *v < 0.0) {
        return Err(PROBE_ERROR);
    }
    Ok((avg[0], avg[1]))
}

/// Two decimals, as Python's `round(x, 2)`.
pub fn round2(x: f64) -> f64 {
    format!("{x:.2}").parse().unwrap_or(x)
}

pub fn combine(host: String, disk: &Report, active: &[Job], machine: &Machine) -> Room {
    // A slot can exist briefly before its job claims from siso-disk. Never add the two together.
    let reserved = disk.claims.ram.max(active.iter().map(|j| j.ram).sum::<i128>() * MIB);
    let used = disk.claims.disk.max(active.iter().map(|j| j.disk).sum::<i128>() * MIB);
    let (budget, floor, mut reasons) = match machine {
        Machine::Mac { load1, cores } => {
            let busy = if *load1 >= *cores as f64 { vec!["high load"] } else { Vec::new() };
            (disk.ram_avail - disk.ram_reserve, disk.floor, busy)
        }
        Machine::Laptop(d) => (d.budget_mib * MIB, disk.floor.max(LAPTOP_HOLD_GIB * GIB), d.reasons()),
    };
    let space = disk.free - used - floor;
    if space < 0 {
        reasons.push("disk floor");
    } else if !disk.ready {
        reasons.extend(&disk.reasons);
    }
    Room {
        host,
        running: active.len() as i128,
        ram_mib: (budget - reserved).min(disk.ram_budget).max(0) / MIB,
        disk_mib: space.max(0) / MIB,
        reasons,
    }
}

#[cfg(target_os = "macos")]
pub fn measure(home: &Path, active: &[Job]) -> Result<Room> {
    let disk = disk::report(home, &disk_state(home), MINI_SYSTEM_RESERVE_GIB, crate::macos::memory)?;
    let host = host_name()?;
    let machine = Machine::Mac { load1: load()?.0, cores: cores()? };
    Ok(combine(host, &disk, active, &machine))
}

#[cfg(not(target_os = "macos"))]
pub fn measure(home: &Path, active: &[Job]) -> Result<Room> {
    let proc = Path::new("/proc");
    let read = || crate::linux::memory(proc, Path::new("/sys"));
    let disk = disk::report(home, &disk_state(home), LAPTOP_HOLD_GIB, read)?;
    let uid = crate::state::uid();
    let user = PathBuf::from(format!("/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service"));
    let free = disk::free_bytes(home).ok_or(PROBE_ERROR)?;
    let usable = std::thread::available_parallelism()?.get() as i128;
    let desktop = crate::linux::desktop(&user, proc, free, round2(load()?.0), usable)?;
    Ok(combine(host_name()?, &disk, active, &Machine::Laptop(desktop)))
}

#[cfg(target_os = "macos")]
pub fn cores() -> Result<i128> {
    crate::macos::cores().ok_or(PROBE_ERROR)
}

#[cfg(not(target_os = "macos"))]
pub fn cores() -> Result<i128> {
    // SAFETY: sysconf has no preconditions.
    match unsafe { libc::sysconf(libc::_SC_NPROCESSORS_ONLN) } {
        n if n > 0 => Ok(n as i128),
        _ => Err(PROBE_ERROR),
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Sample {
    pub workers: Workers,
    pub load1: f64,
    pub load5: f64,
    pub cores: i128,
}

pub fn sample() -> Result<Sample> {
    #[cfg(target_os = "macos")]
    let procs = crate::macos::processes()?;
    #[cfg(not(target_os = "macos"))]
    let procs = {
        // SAFETY: sysconf has no preconditions.
        let page = unsafe { libc::sysconf(libc::_SC_PAGESIZE) }.max(1024) as u64;
        crate::linux::processes(Path::new("/proc"), page / 1024)?
    };
    let (load1, load5) = load()?;
    Ok(Sample { workers: worker_pressure(&procs)?, load1: round2(load1), load5: round2(load5), cores: cores()? })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn machines_are_named_as_before() {
        let name = |forced, own: Option<&str>| name_host(forced, || own.map(String::from), || read_workers(None));
        assert_eq!(name(None, None).unwrap(), "laptop");
        assert_eq!(name(None, Some("Workers-MacBook-Pro\n")).unwrap(), "worker");
        assert_eq!(name(Some(" "), Some("Somebody's Mac")).unwrap(), "mini");
        assert_eq!(name(Some(" Worker "), Some("mini")).unwrap(), "worker");
        for bad in ["-x", "a_b", "a/b", &"x".repeat(33)] {
            assert_eq!(name(Some(bad), None), Err(PROBE_ERROR));
        }
        let plist = "<dict>\n<key>LocalHostName</key>\n\t<string>Workers-Mac</string>\n</dict>";
        assert_eq!(local_host_name(plist), Some("Workers-Mac"));
        assert_eq!(local_host_name("bplist00"), None);
    }

    #[test]
    fn the_overlay_names_the_workers() {
        let top = env::temp_dir().join(format!("siso-room-overlay-{}", std::process::id()));
        let (built, home, named) = (top.join("built"), top.join("home"), top.join("named"));
        let write = |place: &Path, text: &str| {
            std::fs::create_dir_all(place).unwrap();
            std::fs::write(place.join("bin-siso-room.json"), text).unwrap();
        };
        let ask = |overlay: Option<&str>, own: &str| {
            name_host(None, || Some(own.to_owned()), || read_workers(overlay_file(overlay, &built, &home)))
        };
        assert_eq!(ask(None, "Worker-2").unwrap(), "worker"); // no overlay anywhere
        write(&home.join("Projects/siso-os/factory/overlay"), r#"{"workers": ["acme"]}"#);
        assert_eq!(ask(None, "Acmes-MacBook-Pro").unwrap(), "acme"); // the checkout this was built from is gone
        assert_eq!(ask(None, "Worker-2").unwrap(), "mini");
        write(&built.join("factory/overlay"), r#"{"workers": ["beta", "bet"]}"#);
        assert_eq!(ask(None, "Betas-Mac").unwrap(), "beta");
        for off in ["", " 0 ", "None", "false", "/dev/null"] {
            assert_eq!(ask(Some(off), "Betas-Mac").unwrap(), "mini");
        }
        write(&named, r#"{"workers": ["gamma"]}"#);
        write(&home.join("own"), "{}");
        let file = named.join("bin-siso-room.json");
        for place in [&named, &file] {
            assert_eq!(ask(place.to_str(), "gamma").unwrap(), "gamma");
        }
        assert_eq!(ask(Some("~/own"), "Worker-2").unwrap(), "worker"); // a file that names nobody
        for broken in ["", "[]", "{", r#"{"workers": "gamma"}"#, r#"{"workers": [1]}"#] {
            write(&named, broken);
            assert_eq!(ask(named.to_str(), "gamma"), Err(PROBE_ERROR), "{broken}");
        }
        std::fs::remove_dir_all(top).unwrap();
    }

    #[test]
    fn rounding_matches_python() {
        for (x, want) in [(0.125, 0.12), (0.375, 0.38), (18.3701171875, 18.37), (2.675, 2.67), (1.005, 1.0)] {
            assert_eq!(round2(x), want);
        }
    }
}
