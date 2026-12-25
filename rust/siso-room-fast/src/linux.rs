//! Linux readings from /proc and /sys. Both roots are arguments, so the tests run on any machine.
use crate::disk::Memory;
use crate::process::{short_name, Proc};
use crate::{Fail, Result, GIB, INCOMPLETE, MIB, PROBE_ERROR};
use std::fs;
use std::path::{Component, Path, PathBuf};

const SLICE: &str = "app.slice/app-t3code.slice/app-t3code-agents.slice";

fn text(path: &Path) -> String {
    fs::read(path).map(|raw| String::from_utf8_lossy(&raw).into_owned()).unwrap_or_default()
}

fn unsigned(s: &str) -> Option<i128> {
    (s.len() <= 20 && !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit())).then(|| s.parse().ok())?
}

fn meminfo(proc: &Path, key: &str) -> Option<i128> {
    text(&proc.join("meminfo")).lines().find_map(|line| {
        let mut words = line.split_ascii_whitespace();
        if words.next()?.strip_suffix(':')? != key {
            return None;
        }
        let kib = unsigned(words.next()?)?;
        (words.next() == Some("kB")).then_some(kib * 1024)
    })
}

/// Limit and spare bytes of each cgroup around this process that has a memory limit, innermost first.
fn cgroup_limits(proc: &Path, sys: &Path) -> Option<Vec<(i128, i128)>> {
    let root = sys.join("fs/cgroup");
    let membership = text(&proc.join("self/cgroup"));
    let Some(own) = membership.lines().find_map(|l| l.strip_prefix("0::")) else {
        // No v2 at all is fine. A v2 host that hides our group is not.
        return (!root.join("cgroup.controllers").exists()).then(Vec::new);
    };
    let own = Path::new(own.strip_prefix('/')?);
    if own.components().any(|c| c == Component::ParentDir) {
        return None;
    }
    let mut out = Vec::new();
    for group in own.ancestors().map(|a| root.join(a)) {
        let most = match fs::read_to_string(group.join("memory.max")) {
            Ok(most) => most,
            // The root, and groups without the controller, have no such file.
            Err(e) if e.kind() == std::io::ErrorKind::NotFound && group.is_dir() => continue,
            Err(_) => return None,
        };
        if most.trim() == "max" {
            continue;
        }
        let limit = unsigned(most.trim())?;
        let current = unsigned(text(&group.join("memory.current")).trim())?;
        let cache = text(&group.join("memory.stat"))
            .lines()
            .find_map(|l| unsigned(l.strip_prefix("inactive_file ")?))
            .unwrap_or(0);
        out.push((limit, (limit - current + cache).clamp(0, limit)));
    }
    Some(out)
}

/// One average from the `some` line of a pressure file.
fn pressure(raw: &str, window: &str) -> Option<f64> {
    let some = raw.lines().find(|l| l.starts_with("some "))?;
    some.split(' ').find_map(|w| w.strip_prefix(window)?.strip_prefix('=')?.parse().ok())
}

pub fn memory(proc: &Path, sys: &Path) -> Memory {
    let total = meminfo(proc, "MemTotal").filter(|t| *t > 0);
    let avail = meminfo(proc, "MemAvailable").filter(|a| total.is_some_and(|t| *a <= t));
    let limits = cgroup_limits(proc, sys);
    // Free RAM on the machine proves nothing when our own limit is unreadable.
    let own_avail = avail.filter(|_| limits.is_some());
    let limits = limits.unwrap_or_default();
    let limit = limits.iter().map(|l| l.0).min();
    let spare = limits.iter().map(|l| l.1).min();
    Memory {
        total: total.map(|t| limit.map_or(t, |l| l.min(t))),
        avail: own_avail.map(|a| spare.map_or(a, |s| s.min(a))),
        host: Some((total, avail)),
        shared: limits.last().copied(),
        psi_avg10: pressure(&text(&proc.join("pressure/memory")), "avg10").filter(|v| *v <= 100.0),
        level: None,
        pressure_level: None,
    }
}

/// What `bin/agent-room` measures around the T3 agents on the Omarchy laptop.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Desktop {
    pub budget_mib: i128,
    pub disk_free_gib: i128,
    pub cpu_pct: f64,
    pub memory_pct: f64,
    pub load1: f64,
    pub cores: i128,
}

fn number(path: PathBuf) -> Result<Option<i128>> {
    match fs::read_to_string(path)?.trim() {
        "max" => Ok(None),
        n => n.parse().map(Some).map_err(|_| PROBE_ERROR),
    }
}

fn scopes(dir: &Path, prefix: &str, deep: bool, out: &mut Vec<PathBuf>) {
    for entry in fs::read_dir(dir).into_iter().flatten().flatten() {
        let (path, name) = (entry.path(), entry.file_name());
        let name = name.to_string_lossy();
        if name.starts_with(prefix) && name.ends_with(".scope") {
            out.push(path.clone());
        }
        if deep && entry.file_type().is_ok_and(|t| t.is_dir()) {
            scopes(&path, prefix, deep, out);
        }
    }
}

pub fn desktop(user: &Path, proc: &Path, free: i128, load1: f64, cores: i128) -> Result<Desktop> {
    let agents = user.join(SLICE);
    let mut desktop = vec![user.join("session.slice"), user.join("app.slice/app-graphical.slice")];
    scopes(&user.join("app.slice"), "app-com.t3tools.T3Code-", false, &mut desktop);
    if desktop.len() < 3 {
        return Err(PROBE_ERROR);
    }
    let current = number(agents.join("memory.current"))?.ok_or(PROBE_ERROR)?;
    let high = number(agents.join("memory.high"))?.ok_or(PROBE_ERROR)?;
    let hard = number(agents.join("memory.max"))?.ok_or(PROBE_ERROR)?;
    let mut spare = high.min(hard) - current;
    // Every Codex run may land in the same scope, so the tightest one decides.
    let mut codex = Vec::new();
    scopes(&agents, "t3code-codex-", true, &mut codex);
    for scope in codex {
        for limit in ["memory.high", "memory.max"] {
            if let Some(cap) = number(scope.join(limit))? {
                spare = spare.min(cap - number(scope.join("memory.current"))?.ok_or(PROBE_ERROR)?);
            }
        }
    }
    let available = meminfo(proc, "MemAvailable").ok_or(INCOMPLETE)?;
    // bin/agent-room reports these two and stops without them.
    number(agents.join("memory.swap.current"))?.ok_or(PROBE_ERROR)?;
    if !fs::read_to_string(agents.join("memory.events"))?.lines().any(|l| l.starts_with("oom_kill ")) {
        return Err(INCOMPLETE);
    }
    let stall = |path: PathBuf| -> Result<f64> {
        let value = pressure(&fs::read_to_string(path)?, "avg60").ok_or(PROBE_ERROR)?;
        (value.is_finite() && value >= 0.0).then_some(value).ok_or(PROBE_ERROR)
    };
    let mut memory_pct = stall(agents.join("memory.pressure"))?.max(stall(proc.join("pressure/memory"))?);
    let mut cpu_pct = 0.0f64;
    for scope in &desktop {
        memory_pct = memory_pct.max(stall(scope.join("memory.pressure"))?);
        cpu_pct = cpu_pct.max(stall(scope.join("cpu.pressure"))?);
    }
    Ok(Desktop {
        budget_mib: (available - 2048 * MIB).min(spare).max(0) / MIB,
        disk_free_gib: free / GIB,
        cpu_pct,
        memory_pct,
        load1,
        cores,
    })
}

impl Desktop {
    pub fn reasons(&self) -> Vec<&'static str> {
        [
            (self.disk_free_gib < 20, "low disk"),
            (self.load1 >= 0.75 * self.cores as f64, "high load"),
            (self.cpu_pct >= 10.0, "desktop CPU stalls"),
            (self.memory_pct >= 2.0, "memory stalls"),
            (self.budget_mib < 1, "insufficient RAM budget"),
        ]
        .into_iter()
        .filter_map(|(hit, reason)| hit.then_some(reason))
        .collect()
    }
}

fn process(dir: &Path, page_kib: u64) -> Option<Proc> {
    let raw = fs::read(dir.join("stat")).ok()?;
    let stat = String::from_utf8_lossy(&raw);
    // The name is in brackets, and may hold brackets and spaces itself.
    let (pid, rest) = stat.split_once(" (")?;
    let (name, rest) = rest.rsplit_once(") ")?;
    let mut fields = rest.split(' ');
    let state = fields.next()?;
    let parent = fields.next()?.parse().ok()?;
    let pages: u64 = fs::read_to_string(dir.join("statm")).ok()?.split(' ').nth(1)?.parse().ok()?;
    // ps marks a finished child, so it no longer reads as a provider.
    let name = if state == "Z" { format!("{name} <defunct>") } else { name.to_owned() };
    Some(Proc { pid: pid.parse().ok()?, parent, rss_kib: pages * page_kib, name: short_name(&name) })
}

pub fn processes(proc: &Path, page_kib: u64) -> Result<Vec<Proc>> {
    let mut out = Vec::new();
    for entry in fs::read_dir(proc).map_err(|_| Fail("probe-error"))?.flatten() {
        if entry.file_name().to_string_lossy().bytes().all(|b| b.is_ascii_digit()) {
            // A process may end between the listing and the read.
            out.extend(process(&entry.path(), page_kib));
        }
    }
    Ok(out)
}
