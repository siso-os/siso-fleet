//! Which processes belong to provider workers. Only names, parents and sizes; never a command line.
use crate::{Result, PROBE_ERROR};
use std::collections::HashMap;

pub const PROVIDERS: [&str; 7] = ["claude", "codex", "gemini", "antigravity", "agy", "opencode", "claude-code"];

/// Children that come and go with tests, builds and browsers. They do not raise the reserve for a new agent.
pub const BURST_TRANSIENT_PROCS: &[&str] = &[
    "postgres", "postmaster", "pg_ctl", "initdb", "chromium", "chrome", "chrome-headless-shell",
    "google chrome for testing", "chrome for testing", "ffmpeg", "tsc", "tsgo", "tsgolint", "oxlint", "biome",
    "live-types", "tsx", "esbuild", "cargo", "rustc", "vitest", "jest", "pytest", "gcc", "clang", "clang++", "cc1",
    "ld", "lld", "swiftc", "gitleaks", "restic", "zstd", "tar", "git", "rg",
    "ugrep",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Proc {
    pub pid: i32,
    pub parent: i32,
    pub rss_kib: u64,
    /// Lower case, without its folder.
    pub name: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Workers {
    pub workers: i128,
    pub processes: i128,
    pub family_processes: i128,
    pub family_rss_mib: i128,
    pub p90_family_mib: i128,
    pub p90_harness_mib: i128,
}

pub fn short_name(command: &str) -> String {
    command.rsplit('/').next().unwrap_or(command).to_lowercase()
}

pub fn is_provider(name: &str) -> bool {
    PROVIDERS.contains(&name)
}

/// The outermost provider above each process, itself included, in the order of `procs`.
pub fn owners(procs: &[Proc]) -> Vec<Option<i32>> {
    let index: HashMap<i32, usize> = procs.iter().enumerate().map(|(i, p)| (p.pid, i)).collect();
    let provider: Vec<bool> = procs.iter().map(|p| is_provider(&p.name)).collect();
    let mut seen = Vec::new();
    procs
        .iter()
        .map(|p| {
            seen.clear();
            let (mut owner, mut at) = (None, p.pid);
            while let Some(&i) = index.get(&at) {
                if seen.contains(&at) {
                    break;
                }
                seen.push(at);
                if provider[i] {
                    owner = Some(at);
                }
                at = procs[i].parent;
            }
            owner
        })
        .collect()
}

fn p90(sorted: &[i128]) -> i128 {
    match sorted.len() {
        0 => 0,
        n => sorted[(0.9 * n as f64).ceil() as usize - 1],
    }
}

pub fn worker_pressure(procs: &[Proc]) -> Result<Workers> {
    if procs.is_empty() {
        return Err(PROBE_ERROR);
    }
    let mut families: HashMap<i32, (u64, u64)> = HashMap::new();
    let mut members = 0;
    for (p, owner) in procs.iter().zip(owners(procs)) {
        let Some(worker) = owner else { continue };
        members += 1;
        let (family, harness) = families.entry(worker).or_default();
        *family += p.rss_kib;
        if p.pid == worker || !BURST_TRANSIENT_PROCS.contains(&p.name.as_str()) {
            *harness += p.rss_kib;
        }
    }
    let mib = |kib: u64| i128::from(kib.div_ceil(1024));
    let mut sizes: Vec<i128> = families.values().map(|v| mib(v.0)).collect();
    let mut harness: Vec<i128> = families.values().map(|v| mib(v.1)).collect();
    sizes.sort_unstable();
    harness.sort_unstable();
    Ok(Workers {
        workers: families.len() as i128,
        processes: procs.len() as i128,
        family_processes: members,
        family_rss_mib: sizes.iter().sum(),
        p90_family_mib: p90(&sizes),
        p90_harness_mib: p90(&harness),
    })
}

/// Rows of `ps -o pid=,ppid=,rss=,comm=`.
pub fn parse_ps(text: &str) -> Result<Vec<Proc>> {
    text.lines()
        .map(|line| {
            let mut rest = line.trim_start();
            let mut number = || -> Result<u64> {
                let (word, tail) = rest.split_once(char::is_whitespace).ok_or(PROBE_ERROR)?;
                rest = tail.trim_start();
                word.parse().map_err(|_| PROBE_ERROR)
            };
            let (pid, parent, rss_kib) = (number()?, number()?, number()?);
            if rest.is_empty() {
                return Err(PROBE_ERROR);
            }
            let id = |n: u64| i32::try_from(n).map_err(|_| PROBE_ERROR);
            Ok(Proc { pid: id(pid)?, parent: id(parent)?, rss_kib, name: short_name(rest) })
        })
        .collect()
}
