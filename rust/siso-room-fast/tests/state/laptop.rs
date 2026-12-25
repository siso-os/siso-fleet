//! Linux readings, from made-up /proc and /sys folders.
use crate::support::{write, Tmp};
use siso_room_fast::disk::{decide, Claims};
use siso_room_fast::host::{combine, Machine};
use siso_room_fast::linux::{desktop, memory, processes};
use siso_room_fast::{Fail, GIB, INCOMPLETE, PROBE_ERROR};
use std::fs;
use std::path::{Path, PathBuf};

const AGENTS: &str = "app.slice/app-t3code.slice/app-t3code-agents.slice";
const QUIET: &str = "some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total=0\n";

fn stalls(avg60: f64) -> String {
    format!("some avg10=0.00 avg60={avg60:.2} avg300=0.00 total=1\nfull avg10=9.00 avg60=99.00 avg300=9.00 total=1\n")
}

struct Laptop {
    tmp: Tmp,
}

impl Laptop {
    fn new() -> Self {
        let laptop = Self { tmp: Tmp::new() };
        laptop.proc("meminfo", "MemTotal:       16777216 kB\nMemFree:  1 kB\nMemAvailable:    8388608 kB\n");
        laptop.proc("pressure/memory", QUIET);
        laptop.proc("self/cgroup", "0::/a/b\n");
        fs::create_dir_all(laptop.sys("fs/cgroup/a/b")).unwrap();
        for scope in ["session.slice", "app.slice/app-graphical.slice", "app.slice/app-com.t3tools.T3Code-1.scope", AGENTS] {
            laptop.user(&format!("{scope}/memory.pressure"), QUIET);
            laptop.user(&format!("{scope}/cpu.pressure"), QUIET);
        }
        for (name, value) in [("current", 2 * GIB), ("high", 5 * GIB), ("max", 6 * GIB), ("swap.current", 0)] {
            laptop.user(&format!("{AGENTS}/memory.{name}"), &format!("{value}\n"));
        }
        laptop.user(&format!("{AGENTS}/memory.events"), "oom 0\noom_kill 0\n");
        laptop
    }
    fn root(&self, part: &str) -> PathBuf {
        self.tmp.0.join(part)
    }
    fn sys(&self, path: &str) -> PathBuf {
        self.root("sys").join(path)
    }
    fn proc(&self, path: &str, text: &str) {
        write(&self.root("proc").join(path), text);
    }
    fn user(&self, path: &str, text: &str) {
        write(&self.root("user").join(path), text);
    }
    fn memory(&self) -> siso_room_fast::disk::Memory {
        memory(&self.root("proc"), &self.root("sys"))
    }
    fn desktop(&self) -> siso_room_fast::Result<siso_room_fast::linux::Desktop> {
        desktop(&self.root("user"), &self.root("proc"), 44 * GIB, 2.0, 8)
    }
}

#[test]
fn the_desktops_pressure_and_job_policy_decide() {
    let laptop = Laptop::new();
    laptop.user("session.slice/cpu.pressure", &stalls(12.0));
    laptop.user("app.slice/app-com.t3tools.T3Code-1.scope/memory.pressure", &stalls(3.0));
    laptop.user(&format!("{AGENTS}/deep/t3code-codex-7.scope/memory.current"), &(GIB / 2).to_string());
    laptop.user(&format!("{AGENTS}/deep/t3code-codex-7.scope/memory.high"), "max");
    laptop.user(&format!("{AGENTS}/deep/t3code-codex-7.scope/memory.max"), &(2 * GIB).to_string());
    let sample = laptop.desktop().unwrap();
    assert_eq!((sample.budget_mib, sample.disk_free_gib), (1536, 44));
    assert_eq!(sample.reasons(), ["desktop CPU stalls", "memory stalls"]);
    let claims = Claims { batches: 1, jobs: 1, disk: GIB, ram: GIB, floor: 0 };
    let disk = decide(20 * GIB, Some(44 * GIB), &laptop.memory(), claims, None).unwrap();
    let r = combine("laptop".into(), &disk, &[], &Machine::Laptop(sample));
    assert_eq!((r.ram_mib, r.disk_mib), (512, 23 * 1024));
    assert_eq!(r.reasons, ["desktop CPU stalls", "memory stalls"]);
    // A job elsewhere may claim a lower floor, never below the laptop's own 20 GiB.
    let low = decide(GIB, Some(44 * GIB), &laptop.memory(), claims, None).unwrap();
    assert_eq!(combine("laptop".into(), &low, &[], &Machine::Laptop(sample)).disk_mib, 23 * 1024);
}

#[test]
fn a_missing_desktop_reading_is_unknown() {
    let agents = |name: &str| format!("user/{AGENTS}/{name}");
    for (path, code) in [
        ("user/app.slice/app-com.t3tools.T3Code-1.scope".to_owned(), PROBE_ERROR),
        ("user/session.slice/cpu.pressure".to_owned(), Fail("probe-missing")),
        (agents("memory.current"), Fail("probe-missing")),
        (agents("memory.events"), Fail("probe-missing")),
        ("proc/meminfo".to_owned(), INCOMPLETE),
    ] {
        let laptop = Laptop::new();
        let path = laptop.root(&path);
        if path.is_dir() { fs::remove_dir_all(&path) } else { fs::remove_file(&path) }.unwrap();
        assert_eq!(laptop.desktop().unwrap_err(), code, "{}", path.display());
    }
    let laptop = Laptop::new();
    laptop.user(&format!("{AGENTS}/memory.high"), "max");
    assert_eq!(laptop.desktop().unwrap_err(), PROBE_ERROR);
    laptop.user(&format!("{AGENTS}/memory.high"), "1");
    assert_eq!(laptop.desktop().unwrap().budget_mib, 0);
    laptop.user("session.slice/cpu.pressure", "some avg10=0.00 avg60=nan avg300=0.00 total=0");
    assert_eq!(laptop.desktop().unwrap_err(), PROBE_ERROR);
}

#[test]
fn the_tightest_cgroup_limit_holds_and_an_unreadable_one_stops() {
    let laptop = Laptop::new();
    let m = laptop.memory();
    assert_eq!((m.total, m.avail, m.shared), (Some(16 * GIB), Some(8 * GIB), None));
    assert_eq!(m.host, Some((Some(16 * GIB), Some(8 * GIB))));
    let group = |path: &str, text: &str| write(&laptop.sys("fs/cgroup").join(path), text);
    group("a/b/memory.max", &(2 * GIB).to_string());
    group("a/b/memory.current", &(GIB + GIB / 2).to_string());
    group("a/b/memory.stat", &format!("anon 5\ninactive_file {}\n", GIB / 4));
    group("a/memory.max", &(4 * GIB).to_string());
    group("a/memory.current", &GIB.to_string());
    laptop.proc("pressure/memory", "some avg10=25.50 avg60=0.00 avg300=0.00 total=0\n");
    let m = laptop.memory();
    assert_eq!((m.total, m.avail), (Some(2 * GIB), Some(GIB / 2 + GIB / 4)));
    assert_eq!((m.shared, m.psi_avg10), (Some((4 * GIB, 3 * GIB)), Some(25.5)));
    // Other jobs' claims count against the shared limit, and not against this command's own.
    let mut claims = Claims { batches: 1, jobs: 1, disk: 1, ram: 2 * GIB, floor: 0 };
    let budget = |claims| decide(GIB, Some(9 * GIB), &m, claims, None).unwrap().ram_budget;
    assert_eq!(budget(claims), 3 * GIB / 4 - (2 * GIB + 9) / 10);
    claims.ram += GIB / 2;
    assert_eq!(budget(claims), 3 * GIB - (4 * GIB + 9) / 10 - claims.ram);
    group("a/memory.current", "?");
    let m = laptop.memory();
    assert_eq!((m.avail, m.host.unwrap().1), (None, Some(8 * GIB)));
    assert_eq!(decide(GIB, Some(9 * GIB), &m, claims, None), Err(Fail("ram-probe-unavailable")));
    laptop.proc("self/cgroup", "0::/../x\n");
    assert_eq!(laptop.memory().avail, None);
    laptop.proc("self/cgroup", "1:memory:/x\n");
    assert_eq!(laptop.memory().avail, Some(8 * GIB));
    group("cgroup.controllers", "memory");
    assert_eq!(laptop.memory().avail, None);
}

#[test]
fn processes_come_from_proc() {
    let laptop = Laptop::new();
    laptop.proc("10/stat", "10 (claude) S 1 10 10 0 -1");
    laptop.proc("10/statm", "900 256 1 1 0 1 0");
    laptop.proc("11/stat", "11 (a) b (c) R 10 10 10 0 -1");
    laptop.proc("11/statm", "900 1 1 1 0 1 0");
    laptop.proc("12/stat", "12 (Claude) Z 10 10 10 0 -1");
    laptop.proc("12/statm", "0 0 0 0 0 0 0");
    laptop.proc("13/stat", "13 (half"); // ended while we read it
    let mut rows = processes(&laptop.root("proc"), 4).unwrap();
    rows.sort_by_key(|p| p.pid);
    let rows: Vec<_> = rows.iter().map(|p| (p.pid, p.parent, p.rss_kib, p.name.as_str())).collect();
    assert_eq!(rows, [(10, 1, 1024, "claude"), (11, 10, 4, "a) b (c"), (12, 10, 0, "claude <defunct>")]);
    assert_eq!(processes(Path::new("/absent"), 4), Err(PROBE_ERROR));
}

#[cfg(target_os = "linux")]
#[test]
fn proc_and_ps_agree_on_this_machine() {
    let native = processes(Path::new("/proc"), 4).unwrap();
    let ps = std::process::Command::new("ps").args(["-A", "-o", "pid=,ppid=,rss=,comm="]).output().unwrap();
    let listed = siso_room_fast::process::parse_ps(&String::from_utf8_lossy(&ps.stdout)).unwrap();
    let find = |pid: i32| listed.iter().find(|p| p.pid == pid);
    let both: Vec<_> = native.iter().filter_map(|p| Some((p, find(p.pid)?))).collect();
    let same = both.iter().filter(|(a, b)| a.parent == b.parent && a.name == b.name).count();
    assert!(!both.is_empty() && same * 100 >= both.len() * 95, "{same} of {} rows agree", both.len());
}
