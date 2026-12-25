//! The cases of test_agent_admission.py and test_siso_room.py that concern status, agents and burst.
use crate::support::{hold, job, mode, normal, room, write, Tmp};
use siso_room_fast::decision::{agent_decision, agents, status};
use siso_room_fast::process::{parse_ps, worker_pressure};
use siso_room_fast::state::{burst_slot, START_JOURNAL};
use siso_room_fast::{Fail, BAD_JSON, CLAIMS_UNREADABLE, INCOMPLETE, PROBE_ERROR, STATE_UNSAFE};
use std::fs;
use std::os::unix::fs::{symlink, PermissionsExt};
use std::path::Path;
use std::sync::atomic::{AtomicUsize, Ordering};

fn ask(root: &Path, admit: bool, now: i128) -> Result<(&'static str, i128), Fail> {
    agents(root, admit, now, |_| Ok(room("mini", 6144, 8192, &[])), || Ok(normal())).map(|d| (d.verdict, d.slots))
}

#[test]
fn the_incident_refuses_every_start_with_an_empty_job_list() {
    let mut busy = normal();
    (busy.workers.workers, busy.workers.processes, busy.load1, busy.load5) = (47, 1196, 77.17, 127.74);
    let d = agent_decision(room("mini", 939, 0, &[]), busy, &[]);
    assert_eq!((d.slots, d.verdict), (0, "wait"));
    assert!(d.reasons.contains(&"provider disk budget"));
    for r in [
        room("mini", 6144, 8192, &["disk floor"]),
        room("mini", 6144, 1, &[]),
        room("mini", 6144, 8192, &["memory-pressure"]),
        room("mini", 67, 8192, &[]),
    ] {
        assert_eq!(agent_decision(r, normal(), &[]).slots, 0);
    }
}

#[test]
fn a_machine_busy_with_builds_still_takes_agents() {
    let mut busy = normal();
    (busy.load1, busy.load5, busy.workers.p90_harness_mib) = (190.0, 187.6, 700);
    let d = agent_decision(room("mini", 2818, 8192, &[]), busy.clone(), &[]);
    assert_eq!((d.verdict, d.slots, d.reserve_mib, d.reasons), ("available", 7, 384, vec![]));
    for host in ["laptop", "worker"] {
        let d = agent_decision(room(host, 6144, 8192, &[]), busy.clone(), &[]);
        assert_eq!((d.slots, d.reasons), (0, vec!["sustained load"]));
        let mut calm = busy.clone();
        calm.load5 = 3.0;
        let d = agent_decision(room(host, 2818, 8192, &[]), calm, &[]);
        assert_eq!((d.verdict, d.slots, d.reserve_mib), ("available", 3, 875));
    }
}

#[test]
fn each_host_keeps_its_own_reserve_limits() {
    for (host, p90, reserve) in [
        ("mini", 0, 192), ("mini", 166, 192), ("mini", 167, 193), ("mini", 200, 230), ("mini", 333, 383),
        ("mini", 334, 384), ("mini", 5000, 384), ("laptop", 0, 256), ("worker", 205, 257), ("worker", 800, 1000),
        ("laptop", 1228, 1535), ("worker", 1229, 1536), ("laptop", 5000, 1536),
    ] {
        let mut sample = normal();
        sample.workers.p90_harness_mib = p90;
        let d = agent_decision(room(host, 6144, 8192, &[]), sample, &[]);
        assert_eq!(d.reserve_mib, reserve, "{host} at {p90} MiB");
    }
}

#[test]
fn a_family_counts_once_and_names_nobody() {
    let rows = "912345 1 99 /System/T3\n2 912345 2048 /opt/claude\n3 2 1024 /bin/claude\n4 3 1024 /bin/node\n\
                5 1 2048 /bin/codex\n6 1 1024 /tmp/something-private\n7 912345 307200 /opt/agy\n8 7 512000 /bin/node\n";
    let w = worker_pressure(&parse_ps(rows).unwrap()).unwrap();
    assert_eq!((w.workers, w.processes, w.family_processes), (3, 8, 6));
    assert_eq!((w.family_rss_mib, w.p90_family_mib, w.p90_harness_mib), (806, 800, 800));
    let mut sample = normal();
    sample.workers = w;
    for (host, ram, slots) in [("mini", 999, 2), ("mini", 383, 0), ("worker", 999, 0)] {
        let d = agent_decision(room(host, ram, 8192, &[]), sample.clone(), &[]);
        assert_eq!(d.slots, slots);
        let text = siso_room_fast::report::agents_json(&d);
        assert!(!text.contains("private") && !text.contains("912345"));
    }
    assert_eq!(worker_pressure(&[]), Err(PROBE_ERROR));
    for bad in ["1 2 3", "1 2 x name", "-1 2 3 name"] {
        assert_eq!(parse_ps(bad), Err(PROBE_ERROR), "{bad}");
    }
}

#[test]
fn builds_and_browsers_under_a_worker_do_not_raise_the_reserve() {
    let children = ["postgres", "chromium", "tsgolint", "tsgo", "oxlint", "biome", "live-types", "tsx",
                    "Google Chrome for Testing", "chrome for testing", "clang++", "ld", "lld", "swiftc"];
    let mut rows = String::from("1 0 100 /sbin/init\n10 1 180000 /usr/local/bin/agy\n");
    for (i, name) in children.iter().enumerate() {
        rows += &format!("{} 10 900000 /usr/bin/{name}\n", 11 + i);
    }
    let w = worker_pressure(&parse_ps(&rows).unwrap()).unwrap();
    assert!(w.p90_harness_mib < 300 && w.p90_family_mib > 3000, "{w:?}");
    let mut sample = normal();
    (sample.workers, sample.load1, sample.load5, sample.cores) = (w, 12.0, 5.0, 8);
    let d = agent_decision(room("laptop", 4096, 30000, &["high load", "desktop CPU stalls"]), sample, &[]);
    assert_eq!((d.verdict, d.reasons.len()), ("available", 0));
    assert!(d.slots > 0);
}

#[test]
fn competing_starts_are_charged_before_their_processes_appear() {
    let tmp = Tmp::new();
    let (left, reserved, waited) = (AtomicUsize::new(40), AtomicUsize::new(0), AtomicUsize::new(0));
    std::thread::scope(|s| {
        for _ in 0..8 {
            s.spawn(|| {
                while left.fetch_update(Ordering::SeqCst, Ordering::SeqCst, |n| n.checked_sub(1)).is_ok() {
                    match ask(&tmp.0, true, 100).unwrap().0 {
                        "reserved" => reserved.fetch_add(1, Ordering::SeqCst),
                        _ => waited.fetch_add(1, Ordering::SeqCst),
                    };
                }
            });
        }
    });
    assert_eq!((reserved.into_inner(), waited.into_inner()), (20, 20));
    assert_eq!(ask(&tmp.0, false, 114).unwrap(), ("wait", 0));
    assert_eq!(ask(&tmp.0, false, 115).unwrap(), ("available", 20));
    assert_eq!(ask(&tmp.0, true, 115).unwrap(), ("reserved", 19));
    assert_eq!(fs::read_to_string(tmp.0.join(START_JOURNAL)).unwrap(), "[[115, 230]]");
}

#[test]
fn running_builds_and_pending_starts_share_one_budget() {
    let tmp = Tmp::new();
    let builds = [hold(&tmp.0.join("0"), job(3072, 1024)), hold(&tmp.0.join("10"), job(3072, 1024))];
    write(&tmp.0.join("1"), job(9999, 9999)); // that job has ended
    write(&tmp.0.join("007"), "not a slot");
    let probe = |active: &[siso_room_fast::state::Job]| {
        assert_eq!(active.len(), 2);
        Ok(room("mini", 6800 - active.iter().map(|j| j.ram).sum::<i128>(), 8192, &[]))
    };
    assert_eq!(agents(&tmp.0, true, 100, probe, || Ok(normal())).unwrap().verdict, "reserved");
    let after = status(&tmp.0, 100, probe).unwrap();
    assert_eq!((after.ram_mib, after.disk_mib), (426, 8192 - 256));
    drop(builds);
    status(&tmp.0, 100, |active| Ok(room("mini", active.len() as i128, 0, &[]))).unwrap();
}

#[test]
fn starts_in_the_older_journal_count_too() {
    let tmp = Tmp::new();
    write(&tmp.0.join("agent-starts"), "[90, [95, 500], 80]");
    let r = status(&tmp.0, 100, |_| Ok(room("mini", 2000, 8192, &[]))).unwrap();
    assert_eq!((r.ram_mib, r.disk_mib), (2000 - 1024 - 500, 8192 - 512));
    assert_eq!(ask(&tmp.0, true, 100).unwrap(), ("reserved", 17));
    assert_eq!(fs::read_to_string(tmp.0.join(START_JOURNAL)).unwrap(), "[[100, 230]]");
    write(&tmp.0.join("agent-starts"), "[101]");
    assert_eq!(ask(&tmp.0, true, 100), Err(CLAIMS_UNREADABLE));
}

#[test]
fn a_damaged_journal_or_a_clock_set_back_refuses_and_stays_as_it_was() {
    let tmp = Tmp::new();
    let journal = tmp.0.join(START_JOURNAL);
    ask(&tmp.0, true, 100).unwrap();
    assert_eq!(ask(&tmp.0, true, 99), Err(CLAIMS_UNREADABLE));
    for (text, code) in [
        ("bad", BAD_JSON), ("{}", CLAIMS_UNREADABLE), ("[[100, 0]]", CLAIMS_UNREADABLE), ("[[1, 2, 3]]", PROBE_ERROR),
        ("[true]", PROBE_ERROR), ("[[100, 2.5]]", PROBE_ERROR), ("[-5]", PROBE_ERROR),
    ] {
        write(&journal, text);
        assert_eq!(ask(&tmp.0, true, 101), Err(code), "{text}");
        assert_eq!(fs::read_to_string(&journal).unwrap(), text);
    }
}

#[test]
fn links_and_open_files_are_refused_and_left_alone() {
    let tmp = Tmp::new();
    let other = tmp.0.join("other");
    fs::write(&other, "foreign").unwrap();
    mode(&other, 0o600);
    for name in ["0", "admission", START_JOURNAL, "agent-starts"] {
        let root = tmp.0.join(format!("state-{name}"));
        let path = root.join(name);
        fs::create_dir(&root).unwrap();
        mode(&root, 0o700);
        symlink(&other, &path).unwrap();
        assert_eq!(ask(&root, true, 100), Err(PROBE_ERROR), "{name}");
        assert!(path.is_symlink());
        fs::remove_file(&path).unwrap();
        fs::hard_link(&other, &path).unwrap();
        assert_eq!(ask(&root, true, 100), Err(STATE_UNSAFE), "{name}");
        fs::remove_file(&path).unwrap();
        write(&path, "");
        mode(&path, 0o640);
        assert_eq!(ask(&root, true, 100), Err(STATE_UNSAFE), "{name}");
    }
    assert_eq!(fs::read_to_string(&other).unwrap(), "foreign");

    let open = tmp.0.join("open");
    fs::create_dir(&open).unwrap();
    mode(&open, 0o755);
    assert_eq!(ask(&open, true, 100), Err(STATE_UNSAFE));
    let real = tmp.0.join("real");
    ask(&real, true, 100).unwrap();
    symlink(&real, tmp.0.join("link")).unwrap();
    assert_eq!(ask(&tmp.0.join("link"), true, 100), Err(STATE_UNSAFE));
    for entry in fs::read_dir(&real).unwrap() {
        assert_eq!(entry.unwrap().metadata().unwrap().permissions().mode() & 0o777, 0o600);
    }
}

#[test]
fn a_live_job_that_cannot_be_read_stops_every_start() {
    let tmp = Tmp::new();
    for (text, code) in [
        ("other data".to_owned(), BAD_JSON),
        (String::new(), BAD_JSON),
        ("x".repeat(513), CLAIMS_UNREADABLE),
        (job(0, 1), CLAIMS_UNREADABLE),
        (job(1, 0), CLAIMS_UNREADABLE),
        (job(-1, 1), PROBE_ERROR),
        (job(1, 1).replace("ram", "RAM"), INCOMPLETE),
        (job(1, 1).replace("aaa", "AAA"), CLAIMS_UNREADABLE),
        ("[]".to_owned(), PROBE_ERROR),
    ] {
        let _live = hold(&tmp.0.join("0"), &text);
        assert_eq!(ask(&tmp.0, true, 100), Err(code), "{text}");
        assert_eq!(fs::read_to_string(tmp.0.join("0")).unwrap(), text);
    }
    assert!(!tmp.0.join(START_JOURNAL).exists());
}

#[test]
fn missing_readings_never_reserve() {
    let tmp = Tmp::new();
    let gone = Fail("disk-probe-unavailable");
    assert_eq!(agents(&tmp.0, true, 100, |_| Err(gone), || Ok(normal())).unwrap_err(), gone);
    let no_sample = agents(&tmp.0, true, 100, |_| Ok(room("mini", 6144, 8192, &[])), || Err(PROBE_ERROR));
    assert_eq!(no_sample.unwrap_err(), PROBE_ERROR);
    assert_eq!(fs::read(tmp.0.join(START_JOURNAL)).unwrap(), b"");
    assert_eq!(status(&tmp.0, 100, |_| Ok(room("mini", 0, 0, &[]))).unwrap().reasons, ["insufficient RAM budget"]);
}

#[test]
fn burst_slots_bound_concurrency_and_come_back() {
    let tmp = Tmp::new();
    let root = tmp.0.join("a/room-v1");
    let first = burst_slot(&root, 1, 0.5).unwrap().unwrap();
    assert_eq!(first.0, 0);
    assert!(burst_slot(&root, 1, 0.1).unwrap().is_none());
    assert_eq!(burst_slot(&root, 2, f64::NAN).unwrap().unwrap().0, 1);
    drop(first);
    assert_eq!(burst_slot(&root, 1, 0.0).unwrap().unwrap().0, 0);
    // A burst may be the first command on a machine. The folder it makes has to pass the check afterwards.
    ask(&root, true, 100).unwrap();
    let lock = root.join("burst-slots/slot-0.lock");
    fs::remove_file(&lock).unwrap();
    symlink("/etc/hosts", &lock).unwrap();
    assert_eq!(burst_slot(&root, 1, 0.0).unwrap_err(), PROBE_ERROR);
}
