use siso_room_fast::host::{Room, Sample};
use siso_room_fast::process::Workers;
use std::fs::{self, File, OpenOptions, Permissions};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};

/// A private folder that goes away with the test.
pub struct Tmp(pub PathBuf);

impl Tmp {
    pub fn new() -> Self {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let name = format!("siso-room-fast-{}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed));
        let path = std::env::temp_dir().join(name);
        fs::create_dir(&path).unwrap();
        mode(&path, 0o700);
        Self(path)
    }
}

impl Drop for Tmp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub fn mode(path: &Path, bits: u32) {
    fs::set_permissions(path, Permissions::from_mode(bits)).unwrap();
}

pub fn write(path: &Path, content: impl AsRef<[u8]>) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, content).unwrap();
    mode(path, 0o600);
}

/// The file as a running job holds it: locked until the result is dropped.
pub fn hold(path: &Path, content: impl AsRef<[u8]>) -> File {
    write(path, content);
    let file = OpenOptions::new().read(true).write(true).custom_flags(libc::O_CLOEXEC).open(path).unwrap();
    assert!(siso_room_fast::state::flock(&file, libc::LOCK_EX | libc::LOCK_NB).unwrap());
    file
}

pub fn job(ram: i128, disk: i128) -> String {
    format!("{{\"digest\": \"{}\", \"ram\": {ram}, \"disk\": {disk}}}", "a".repeat(64))
}

pub fn room(host: &str, ram_mib: i128, disk_mib: i128, reasons: &[&'static str]) -> Room {
    Room { host: host.into(), running: 0, ram_mib, disk_mib, reasons: reasons.to_vec() }
}

pub fn normal() -> Sample {
    let workers = Workers {
        workers: 1,
        processes: 110,
        family_processes: 4,
        family_rss_mib: 200,
        p90_family_mib: 200,
        p90_harness_mib: 200,
    };
    Sample { workers, load1: 1.5, load5: 2.0, cores: 10 }
}
