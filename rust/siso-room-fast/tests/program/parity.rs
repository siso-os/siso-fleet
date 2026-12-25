//! The same inputs through bin/siso-room itself. parity.py makes them up and records Python's answers.
use crate::support::{hold, write, Tmp};
use serde_json::{json, Value};
use siso_room_fast::decision::agent_decision;
use siso_room_fast::disk::{decide, Claims, Memory};
use siso_room_fast::host::{combine, Machine, Room, Sample};
use siso_room_fast::process::{parse_ps, worker_pressure, Workers};
use siso_room_fast::{report, state, Fail, GIB};
use std::collections::BTreeMap;
use std::process::Command;

fn int(v: &Value) -> i128 {
    v.as_i64().unwrap().into()
}

fn maybe(v: &Value) -> Option<i128> {
    v.as_i64().map(i128::from)
}

/// Reasons live as long as the program, so a test may leak the few it reads.
fn reason(v: &Value) -> &'static str {
    v.as_str().unwrap().to_owned().leak()
}

fn workers(v: &Value) -> Workers {
    Workers {
        workers: int(&v["workers"]),
        processes: int(&v["processes"]),
        family_processes: int(&v["family_processes"]),
        family_rss_mib: int(&v["family_rss_mib"]),
        p90_family_mib: int(&v["p90_family_mib"]),
        p90_harness_mib: int(&v["p90_harness_mib"]),
    }
}

fn decision(given: &Value) -> Value {
    let (r, s) = (&given[0], &given[1]);
    let room = Room {
        host: r["host"].as_str().unwrap().into(),
        running: int(&r["running"]),
        ram_mib: int(&r["ram_mib"]),
        disk_mib: int(&r["disk_mib"]),
        reasons: r["reasons"].as_array().unwrap().iter().map(reason).collect(),
    };
    let sample = Sample {
        workers: workers(s),
        load1: s["load1"].as_f64().unwrap(),
        load5: s["load5"].as_f64().unwrap(),
        cores: int(&s["cores"]),
    };
    let starts: Vec<_> = given[2].as_array().unwrap().iter().map(|p| (int(&p[0]), int(&p[1]))).collect();
    let d = agent_decision(room, sample, &starts);
    json!([report::agents_json(&d), report::agents_text(&d)])
}

fn bytes(given: &Value) -> Vec<u8> {
    given.as_array().unwrap().iter().map(|b| b.as_u64().unwrap() as u8).collect()
}

fn or_code<T>(got: Result<T, Fail>, show: impl FnOnce(T) -> Value) -> Value {
    got.map_or_else(|e| json!(e.0), show)
}

fn number(n: i128) -> i64 {
    n.try_into().unwrap()
}

fn disk(given: &Value) -> Value {
    let (c, m) = (&given["claims"], &given["mem"]);
    let claims =
        Claims { batches: int(&c[0]) as usize, jobs: int(&c[1]), disk: int(&c[2]), ram: int(&c[3]), floor: int(&c[4]) };
    let mem = Memory {
        total: maybe(&m["mem_total_bytes"]),
        avail: maybe(&m["mem_avail_bytes"]),
        level: maybe(&m["memorystatus_level"]),
        pressure_level: maybe(&m["pressure_level"]),
        ..Memory::default()
    };
    let previous = given["previous"].as_u64().map(|p| p as usize);
    let jobs: Vec<_> = given["jobs"].as_array().unwrap().iter()
        .map(|j| state::Job { ram: int(&j[0]), disk: int(&j[1]) })
        .collect();
    let machine = Machine::Mac { load1: given["load"].as_f64().unwrap(), cores: 8 };
    or_code(decide(4 * GIB, maybe(&given["free"]), &mem, claims, previous), |disk| {
        let r = combine("mini".into(), &disk, &jobs, &machine);
        json!([r.host, number(r.ram_mib), number(r.disk_mib), r.reasons])
    })
}

#[test]
fn python_gives_the_same_answers() {
    let here = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/program/parity.py");
    let room = concat!(env!("CARGO_MANIFEST_DIR"), "/../../bin/siso-room.py");
    let room = std::env::var("SISO_ROOM_PY").unwrap_or_else(|_| room.to_owned());
    let made = Command::new("python3").args(["-B", here, &room]).output().unwrap();
    assert!(made.status.success(), "{}", String::from_utf8_lossy(&made.stderr));
    let tmp = Tmp::new();
    let mut counts = BTreeMap::new();
    for line in made.stdout.split(|b| *b == b'\n').filter(|l| !l.is_empty()) {
        let case: Value = serde_json::from_slice(line).unwrap();
        let (kind, given) = (case["kind"].as_str().unwrap(), &case["given"]);
        *counts.entry(kind.to_owned()).or_insert(0) += 1;
        let got = match kind {
            "workers" => {
                let w = worker_pressure(&parse_ps(given.as_str().unwrap()).unwrap()).unwrap();
                assert_eq!(w, workers(&case["answer"]), "{given}");
                continue;
            }
            "decision" => decision(given),
            "journal" => {
                write(&tmp.0.join("journal"), bytes(given));
                let file = state::private_file(&tmp.0.join("journal"), false).unwrap();
                or_code(state::pending_starts(&file, 100), |starts| {
                    starts.iter().map(|(a, b)| json!([number(*a), number(*b)])).collect()
                })
            }
            "job" => {
                let root = tmp.0.join("room");
                let _ = std::fs::remove_dir_all(&root);
                write(&root.join("0"), "");
                crate::support::mode(&root, 0o700);
                let _live = hold(&root.join("0"), bytes(given));
                let want = case["answer"].get("ram").map(|_| json!([case["answer"]["ram"], case["answer"]["disk"]]));
                let got = or_code(state::admission(&root), |a| json!([number(a.active[0].ram), number(a.active[0].disk)]));
                assert_eq!(got, want.unwrap_or(case["answer"].clone()), "{}", String::from_utf8_lossy(&bytes(given)));
                continue;
            }
            "disk" => disk(given),
            "disk-absent" => continue,
            other => panic!("{other}"),
        };
        assert_eq!(got, case["answer"], "{kind}: {given}");
    }
    println!("compared with Python: {counts:?}");
    assert!(counts["workers"] == 1500 && counts["decision"] == 3000 && counts["journal"] > 400 && counts["job"] == 20);
}
