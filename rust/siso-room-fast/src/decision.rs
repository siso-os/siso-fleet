//! May another agent start here now?
use crate::host::{Room, Sample, MINI_HOLD_GIB, MINI_SYSTEM_RESERVE_GIB};
use crate::state::{self, Start};
use crate::{Result, GIB, MIB};
use std::path::Path;

const AGENT_DISK_MIB: i128 = 256;
/// (floor, cap, share of the 90th-percentile worker) for the RAM that one new agent is charged.
const MINI_RESERVE: (i128, i128, f64) = (192, 384, 1.15);
const RESERVE: (i128, i128, f64) = (256, 1536, 1.25);

pub fn floor_tier(host: &str, disk_mib: i128) -> &'static str {
    // The room is counted from the admission floor, and the tiers from the line where the host holds new work.
    let margin = match host {
        "laptop" => disk_mib * MIB,
        _ => disk_mib * MIB + (MINI_SYSTEM_RESERVE_GIB - MINI_HOLD_GIB) * GIB,
    };
    match margin {
        m if m >= 10 * GIB => "healthy",
        m if m >= 5 * GIB => "watch",
        m if m >= 0 => "constrained",
        m if m >= -10 * GIB => "hold",
        _ => "emergency",
    }
}

fn unique(reasons: impl IntoIterator<Item = &'static str>) -> Vec<&'static str> {
    let mut out = Vec::new();
    for r in reasons {
        if !out.contains(&r) {
            out.push(r);
        }
    }
    out
}

/// Stable codes for the reasons, so callers never parse prose.
pub fn codes(reasons: &[&'static str]) -> Vec<&'static str> {
    unique(reasons.iter().map(|r| match *r {
        "disk floor" | "low disk" => "disk-floor",
        "SISO Disk deferred" => "disk-deferred",
        "high load" => "cpu-load",
        "sustained load" => "cpu-load-sustained",
        "insufficient RAM budget" | "provider RAM budget" => "ram-budget",
        "insufficient disk budget" | "provider disk budget" => "disk-budget",
        "provider CPU budget" => "cpu-limit",
        "desktop CPU stalls" => "cpu-psi",
        "memory stalls" => "memory-psi",
        other => other,
    }))
}

#[derive(Debug, Clone, PartialEq)]
pub struct Decision {
    pub room: Room,
    pub sample: Sample,
    pub reserve_mib: i128,
    pub recent_starts: i128,
    pub slots: i128,
    pub verdict: &'static str,
    pub reasons: Vec<&'static str>,
}

/// Agents mostly wait on the network, so the Mini refuses one only for memory or disk. The laptop and the worker
/// also refuse after five minutes at twice their processors: the owner works on one and other work runs on the other.
pub fn agent_decision(room: Room, sample: Sample, starts: &[Start]) -> Decision {
    let (least, most, share) = if room.host == "mini" { MINI_RESERVE } else { RESERVE };
    let reserve_mib = ((share * sample.workers.p90_harness_mib as f64).ceil() as i128).clamp(least, most);
    let recent = starts.len() as i128;
    let mut reasons = room.reasons.clone();
    reasons.retain(|r| !matches!(*r, "high load" | "desktop CPU stalls"));
    if room.host != "mini" && sample.load5 >= (sample.cores * 2) as f64 {
        reasons.push("sustained load");
    }
    let by_memory = (room.ram_mib - starts.iter().map(|s| s.1).sum::<i128>()).div_euclid(reserve_mib);
    let by_storage = room.disk_mib / AGENT_DISK_MIB - recent;
    let by_cpu = (sample.cores * 2).max(2) - recent;
    for (fit, reason) in
        [(by_cpu, "provider CPU budget"), (by_memory, "provider RAM budget"), (by_storage, "provider disk budget")]
    {
        if fit <= 0 {
            reasons.push(reason);
        }
    }
    let wait = !reasons.is_empty();
    Decision {
        room,
        sample,
        reserve_mib,
        recent_starts: recent,
        slots: if wait { 0 } else { by_memory.min(by_storage).min(by_cpu) },
        verdict: if wait { "wait" } else { "available" },
        reasons: unique(reasons),
    }
}

/// `probe` and `sample` run under the host's admission lock, so no two callers can be given the same room.
pub fn agents(
    root: &Path,
    admit: bool,
    now: i128,
    probe: impl FnOnce(&[state::Job]) -> Result<Room>,
    sample: impl FnOnce() -> Result<Sample>,
) -> Result<Decision> {
    let held = state::admission(root)?;
    let mut room = probe(&held.active)?;
    if room.ram_mib < 1 {
        room.reasons.push("insufficient RAM budget");
    }
    let journal = state::private_file(&root.join(state::START_JOURNAL), true)?;
    let mut starts = state::pending_starts(&journal, now)?;
    let sample = sample()?;
    let own = starts.len();
    starts.extend(state::legacy_starts(root, now)?);
    let mut result = agent_decision(room, sample, &starts);
    if admit && result.slots > 0 {
        starts.truncate(own);
        starts.push((now, result.reserve_mib));
        state::write_starts(&journal, &starts)?;
        result.verdict = "reserved";
        result.slots -= 1;
    }
    Ok(result)
}

/// Room for a foreground job, after every agent start that is still in flight.
pub fn status(root: &Path, now: i128, probe: impl FnOnce(&[state::Job]) -> Result<Room>) -> Result<Room> {
    let held = state::admission(root)?;
    let mut room = probe(&held.active)?;
    let journal = state::private_file(&root.join(state::START_JOURNAL), true)?;
    let mut starts = state::pending_starts(&journal, now)?;
    starts.extend(state::legacy_starts(root, now)?);
    room.ram_mib = (room.ram_mib - starts.iter().map(|s| s.1).sum::<i128>()).max(0);
    room.disk_mib = (room.disk_mib - starts.len() as i128 * AGENT_DISK_MIB).max(0);
    if room.ram_mib < 1 {
        room.reasons.push("insufficient RAM budget");
    }
    Ok(room)
}
