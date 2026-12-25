//! The exact lines that `bin/siso-room` prints.
use crate::decision::{codes, floor_tier, Decision};
use crate::host::Room;
use crate::Fail;

/// Every string here is a fixed reason or a checked host name, so none needs escaping.
fn list(items: &[&str]) -> String {
    let quoted: Vec<String> = items.iter().map(|s| format!("\"{s}\"")).collect();
    format!("[{}]", quoted.join(", "))
}

pub fn agents_json(d: &Decision) -> String {
    let (r, s, w) = (&d.room, &d.sample, &d.sample.workers);
    format!(
        "{{\"schema\": \"siso.agent-capacity/1\", \"host\": \"{}\", \"registered_jobs\": {}, \"ram_mib\": {}, \
         \"disk_above_floor_mib\": {}, \"workers\": {}, \"processes\": {}, \"family_processes\": {}, \
         \"family_rss_mib\": {}, \"p90_family_mib\": {}, \"p90_harness_mib\": {}, \"load1\": {:?}, \"load5\": {:?}, \
         \"cores\": {}, \"reserve_mib\": {}, \"recent_starts\": {}, \"slots\": {}, \"floor_tier\": \"{}\", \
         \"verdict\": \"{}\", \"reasons\": {}, \"codes\": {}}}",
        r.host, r.running, r.ram_mib, r.disk_mib, w.workers, w.processes, w.family_processes, w.family_rss_mib,
        w.p90_family_mib, w.p90_harness_mib, s.load1, s.load5, s.cores, d.reserve_mib, d.recent_starts, d.slots,
        floor_tier(&r.host, r.disk_mib), d.verdict, list(&d.reasons), list(&codes(&d.reasons)),
    )
}

pub fn agents_text(d: &Decision) -> String {
    let (r, s, w) = (&d.room, &d.sample, &d.sample.workers);
    let why = if d.reasons.is_empty() { format!("{} more starts", d.slots) } else { d.reasons.join(", ") };
    format!(
        "{} {} · {} provider workers, {} family processes, {} registered jobs · load {:?}/{} · {} MiB RAM, \
         {} MiB above disk floor · {why}",
        r.host, d.verdict, w.workers, w.family_processes, r.running, s.load1, s.cores, r.ram_mib, r.disk_mib,
    )
}

fn room_verdict(r: &Room) -> &'static str {
    if r.reasons.is_empty() { "available" } else { "wait" }
}

pub fn status_json(r: &Room) -> String {
    format!(
        "{{\"host\": \"{}\", \"running\": {}, \"ram_mib\": {}, \"disk_mib\": {}, \"floor_tier\": \"{}\", \
         \"reasons\": {}, \"codes\": {}, \"verdict\": \"{}\"}}",
        r.host, r.running, r.ram_mib, r.disk_mib, floor_tier(&r.host, r.disk_mib), list(&r.reasons),
        list(&codes(&r.reasons)), room_verdict(r),
    )
}

pub fn status_text(r: &Room) -> String {
    let mut parts = vec![format!(
        "{} · {} · {} jobs already running · {} MiB RAM and {} MiB disk before request",
        r.host, room_verdict(r), r.running, r.ram_mib, r.disk_mib,
    )];
    parts.extend(r.reasons.iter().map(|s| s.to_string()));
    parts.join(" · ")
}

pub fn unknown_json(why: Fail) -> String {
    format!("{{\"verdict\": \"unknown\", \"reason\": \"{0}\", \"codes\": [\"{0}\"]}}", why.0)
}
