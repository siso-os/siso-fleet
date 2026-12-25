//! siso-disk's side of the answer: live claims, floors and memory.
use crate::support::{hold, mode, write, Tmp};
use siso_room_fast::disk::{decide, free_bytes, previous_state, read_claims, Claims, Memory};
use siso_room_fast::host::{combine, Machine};
use siso_room_fast::state::Job;
use siso_room_fast::{Fail, CLAIMS_UNREADABLE, GIB, MIB};
use std::fs;
use std::path::Path;

const CALM: Memory = Memory {
    total: Some(20 * GIB),
    avail: Some(6 * GIB),
    host: None,
    shared: None,
    psi_avg10: None,
    level: Some(60),
    pressure_level: Some(1),
};

fn record(jobs: u64, disk: u64, ram: u64, floor: u64) -> Vec<u8> {
    let mut raw = b"DSK1".to_vec();
    for n in [jobs, disk, ram, floor] {
        raw.extend(n.to_be_bytes());
    }
    raw
}

#[test]
fn only_a_held_claim_counts() {
    let tmp = Tmp::new();
    assert_eq!(read_claims(&tmp.0.join("absent")).unwrap(), Claims::default());
    let _a = hold(&tmp.0.join("0"), record(2, 100, 200, 7));
    let _b = hold(&tmp.0.join("127"), record(1, 10, 20, 9));
    write(&tmp.0.join("3"), record(5, 5, 5, 5));
    write(&tmp.0.join("4"), "");
    let total = Claims { batches: 2, jobs: 3, disk: 110, ram: 220, floor: 9 };
    assert_eq!(read_claims(&tmp.0).unwrap(), total);
    write(&tmp.0.join("5"), "damaged, but nobody holds it");
    assert_eq!(read_claims(&tmp.0).unwrap(), total);
}

#[test]
fn a_claim_that_cannot_be_trusted_makes_all_of_them_unknown() {
    let broken = |set: &dyn Fn(&Path)| {
        let tmp = Tmp::new();
        set(&tmp.0);
        let got = read_claims(&tmp.0);
        mode(&tmp.0, 0o700);
        got
    };
    let huge = 1 << 63;
    for raw in [
        record(0, 1, 1, 1), record(65537, 1, 1, 1), record(1, 0, 1, 1), record(1, 1, 0, 1), record(1, huge, 1, 1),
        record(1, 1, 1, huge), b"DSK2".iter().copied().chain([1; 32]).collect(), record(1, 1, 1, 1)[..35].to_vec(),
        [record(1, 1, 1, 1), vec![0]].concat(), Vec::new(),
    ] {
        let tmp = Tmp::new();
        let _live = hold(&tmp.0.join("0"), &raw);
        assert_eq!(read_claims(&tmp.0), Err(CLAIMS_UNREADABLE), "{raw:?}");
    }
    assert_eq!(broken(&|d| write(&d.join("128"), "")), Err(CLAIMS_UNREADABLE));
    assert_eq!(broken(&|d| write(&d.join("01"), "")), Err(CLAIMS_UNREADABLE));
    assert_eq!(broken(&|d| std::os::unix::fs::symlink("/etc/hosts", d.join("0")).unwrap()), Err(CLAIMS_UNREADABLE));
    assert_eq!(broken(&|d| mode(d, 0o750)), Err(CLAIMS_UNREADABLE));
    assert_eq!(broken(&|d| (0..128).for_each(|i| write(&d.join(i.to_string()), "damaged"))), Err(CLAIMS_UNREADABLE));
}

#[test]
fn a_claim_being_written_is_waited_for_at_most_a_second() {
    let tmp = Tmp::new();
    let writer = fs::File::open(&tmp.0).unwrap();
    assert!(siso_room_fast::state::flock(&writer, libc::LOCK_EX).unwrap());
    let begin = std::time::Instant::now();
    assert_eq!(read_claims(&tmp.0), Err(CLAIMS_UNREADABLE));
    assert!(begin.elapsed().as_secs_f64() >= 1.0);
    std::thread::scope(|s| {
        let reader = s.spawn(|| read_claims(&tmp.0));
        std::thread::sleep(std::time::Duration::from_millis(50));
        drop(writer);
        assert_eq!(reader.join().unwrap().unwrap(), Claims::default());
    });
}

#[test]
fn claims_and_floor_are_never_ignored_or_counted_twice() {
    let claims = Claims { batches: 1, jobs: 1, disk: GIB, ram: GIB, floor: 0 };
    let disk = decide(4 * GIB, Some(6 * GIB), &CALM, claims, None).unwrap();
    assert!(disk.ready);
    assert_eq!((disk.ram_reserve, disk.ram_budget), (2 * GIB, 3 * GIB));
    let mac = |load1| Machine::Mac { load1, cores: 8 };
    let one = [Job { ram: 1024, disk: 1024 }];
    let r = combine("mini".into(), &disk, &one, &mac(1.0));
    assert_eq!((r.ram_mib, r.disk_mib, r.reasons), (3072, 1024, vec![]));
    let three = [one[0], one[0], one[0]];
    let r = combine("mini".into(), &disk, &three, &mac(8.0));
    assert_eq!((r.running, r.ram_mib, r.disk_mib, r.reasons), (3, 1024, 0, vec!["high load", "disk floor"]));
    let higher = Claims { floor: 5 * GIB, ..claims };
    let disk = decide(4 * GIB, Some(6 * GIB + MIB), &CALM, higher, None).unwrap();
    assert_eq!(combine("mini".into(), &disk, &[], &mac(1.0)).disk_mib, 1);
}

#[test]
fn every_stop_signal_defers_on_its_own() {
    let one = Claims { batches: 1, jobs: 1, disk: 1, ram: 1, floor: 0 };
    let ask = |free, mem: Memory, claims, before| decide(4 * GIB, Some(free), &mem, claims, before).unwrap().reasons;
    assert!(ask(9 * GIB, CALM, one, Some(0)).is_empty());
    assert_eq!(ask(3 * GIB, CALM, Claims::default(), None), ["disk-floor"]);
    assert_eq!(ask(3 * GIB, CALM, one, None), ["disk-floor", "active-claims"]);
    assert_eq!(ask(9 * GIB, Memory { avail: Some(GIB), ..CALM }, one, None), ["ram-floor", "active-claims", "memory-low"]);
    assert_eq!(ask(9 * GIB, Memory { pressure_level: Some(2), ..CALM }, one, None), ["memory-pressure"]);
    assert_eq!(ask(9 * GIB, Memory { level: Some(19), ..CALM }, one, None), ["memory-pressure"]);
    assert_eq!(ask(9 * GIB, Memory { psi_avg10: Some(20.0), ..CALM }, one, None), ["memory-psi"]);
    assert_eq!(ask(9 * GIB, CALM, Claims { batches: 128, ..one }, None), ["claim-limit", "active-claims"]);
    // Just above the floor is enough, unless the guard was already holding: then it has to clear five points more.
    assert!(ask(4 * GIB + MIB, CALM, Claims::default(), Some(2)).is_empty());
    assert_eq!(ask(4 * GIB + MIB, CALM, Claims::default(), Some(3)), ["disk-recovery"]);
    for (mem, free, code) in [
        (Memory { avail: None, ..CALM }, Some(GIB), "ram-probe-unavailable"),
        (Memory { total: None, ..CALM }, None, "ram-probe-unavailable"),
        (Memory { avail: Some(21 * GIB), ..CALM }, Some(GIB), "ram-probe-unavailable"),
        (CALM, None, "disk-probe-unavailable"),
    ] {
        assert_eq!(decide(4 * GIB, free, &mem, one, None), Err(Fail(code)));
    }
}

#[test]
fn the_guards_last_state_is_read_in_both_versions() {
    let tmp = Tmp::new();
    let path = tmp.0.join("heartbeat.json");
    assert_eq!(previous_state(&path), 0);
    for (text, state) in [
        (r#"{"v": 2, "state": 3}"#, 3), (r#"{"v": 2, "state": 9}"#, 0), (r#"{"disk": {"state": "emergency"}}"#, 4),
        (r#"{"disk": {"state": "?"}}"#, 0), ("[]", 0), ("bad", 0),
    ] {
        write(&path, text);
        assert_eq!(previous_state(&path), state, "{text}");
    }
    assert!(free_bytes(&tmp.0).unwrap() > 0);
    assert_eq!(free_bytes(&tmp.0.join("absent")), None);
}
