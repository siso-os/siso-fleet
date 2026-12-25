//! The built program, in a home folder of its own.
use crate::support::{mode, write, Tmp};
use std::fs;
use std::io::{BufRead, BufReader};
use std::os::unix::fs::symlink;
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};

fn cli(home: &Tmp, args: &[&str]) -> Command {
    let mut c = Command::new(env!("CARGO_BIN_EXE_siso-room-fast"));
    c.args(args).env("HOME", &home.0).env("SISO_HOST", "mini").env_remove("XDG_STATE_HOME");
    c.env_remove("SISO_IN_BURST_SLOT").env_remove("SISO_BURST_SLOTS");
    c
}

fn state(home: &Tmp) -> PathBuf {
    let root = home.0.join(".local/state/siso/room-v1");
    fs::create_dir_all(&root).unwrap();
    mode(&root, 0o700);
    root
}

fn out(o: &Output) -> String {
    String::from_utf8(o.stdout.clone()).unwrap()
}

#[test]
fn a_broken_state_answers_unknown_with_a_code_and_no_path() {
    let home = Tmp::new();
    let slot = state(&home).join("0");
    symlink("/etc/hosts", &slot).unwrap();
    for mode in ["agents", "status"] {
        let done = cli(&home, &[mode, "--json"]).output().unwrap();
        assert_eq!(done.status.code(), Some(2));
        assert_eq!(out(&done), "{\"verdict\": \"unknown\", \"reason\": \"probe-error\", \"codes\": [\"probe-error\"]}\n");
    }
    let done = cli(&home, &["agents"]).output().unwrap();
    assert_eq!(out(&done), "Unknown agent capacity (probe-error). Defer new starts.\n");
    let done = cli(&home, &["status"]).output().unwrap();
    assert_eq!(String::from_utf8(done.stderr).unwrap(), "Unknown capacity (probe-error). Check local tools.\n");
}

#[cfg(target_os = "macos")]
#[test]
fn simultaneous_admits_each_leave_one_row() {
    use crate::support::{hold, job};
    use siso_room_fast::state::START_JOURNAL;
    let home = Tmp::new();
    let _build = hold(&state(&home).join("0"), job(1, 1));
    let running: Vec<_> = (0..12)
        .map(|_| cli(&home, &["agents", "--admit", "--json"]).stdout(Stdio::piped()).spawn().unwrap())
        .collect();
    let mut reserved = 0;
    for child in running {
        let done = child.wait_with_output().unwrap();
        let answer: serde_json::Value = serde_json::from_slice(&done.stdout).unwrap();
        assert_eq!((&answer["schema"], &answer["registered_jobs"]), (&"siso.agent-capacity/1".into(), &1.into()));
        match answer["verdict"].as_str().unwrap() {
            "reserved" => {
                assert_eq!(done.status.code(), Some(0));
                reserved += 1;
            }
            "wait" => assert_eq!(done.status.code(), Some(75)),
            other => panic!("{other}"),
        }
    }
    let raw = fs::read(state(&home).join(START_JOURNAL)).unwrap();
    let rows = if raw.is_empty() { 0 } else { serde_json::from_slice::<Vec<(u64, u64)>>(&raw).unwrap().len() };
    assert_eq!(rows, reserved);
}

#[test]
fn a_burst_child_knows_its_slot_and_passes_its_exit_code_on() {
    let home = Tmp::new();
    let show = "echo \"$SISO_IN_BURST_SLOT $SISO_BURST_SLOT $1\"; exit 27";
    let done = cli(&home, &["burst", "--slots", "1", "--timeout=5", "--", "sh", "-c", show, "sh", "literal ; $value"]);
    let done = { done }.output().unwrap();
    assert_eq!((done.status.code(), out(&done).as_str()), (Some(27), "1 0 literal ; $value\n"));
    let killed = cli(&home, &["burst", "--", "sh", "-c", "kill -TERM $$"]).status().unwrap();
    assert_eq!(killed.code(), Some(256 - libc::SIGTERM));
    assert_eq!(cli(&home, &["burst", "--", "/absent/command"]).stderr(Stdio::null()).status().unwrap().code(), Some(1));
}

#[test]
fn a_busy_burst_waits_then_gives_up_and_a_killed_holder_frees_its_slot() {
    let home = Tmp::new();
    // The child outlives its holder, so this also shows that it never got the lock.
    let mut holder = cli(&home, &["burst", "--slots", "1", "--", "sh", "-c", "echo up; exec sleep 3"])
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    let mut line = String::new();
    BufReader::new(holder.stdout.take().unwrap()).read_line(&mut line).unwrap();
    let full = cli(&home, &["burst", "--slots", "1", "--timeout", "0.2", "--", "true"]).output().unwrap();
    assert_eq!(full.status.code(), Some(75));
    assert_eq!(String::from_utf8(full.stderr).unwrap(), "siso-room burst: all 1 compute slots busy after 0s\n");
    holder.kill().unwrap();
    holder.wait().unwrap();
    assert!(cli(&home, &["burst", "--slots", "1", "--timeout", "0.2", "--", "true"]).status().unwrap().success());
}

#[test]
fn no_more_bursts_run_at_once_than_there_are_slots() {
    let home = Tmp::new();
    let log = home.0.join("log");
    write(&log, "");
    let script = "echo + >> \"$1\"; sleep 0.05; echo - >> \"$1\"";
    let bursts: Vec<_> = (0..10)
        .map(|_| cli(&home, &["burst", "--slots", "3", "--", "sh", "-c", script, "sh"]).arg(&log).spawn().unwrap())
        .collect();
    for mut b in bursts {
        assert!(b.wait().unwrap().success());
    }
    let (mut now, mut peak, mut lines) = (0, 0, 0);
    for line in fs::read_to_string(&log).unwrap().lines() {
        now += if line == "+" { 1 } else { -1 };
        peak = peak.max(now);
        lines += 1;
    }
    assert_eq!((now, lines), (0, 20));
    assert!(peak <= 3, "{peak} at once");
}

#[test]
fn unknown_or_mixed_arguments_are_refused() {
    let home = Tmp::new();
    for args in [
        &[][..], &["run", "--", "true"], &["check"], &["agents", "--job", "x"], &["agents", "--", "true"],
        &["status", "--admit"], &["status", "agents"], &["burst"], &["burst", "--"], &["burst", "--json", "--", "true"],
        &["burst", "--slots", "x", "--", "true"], &["burst", "--timeout"],
    ] {
        let done = cli(&home, args).output().unwrap();
        assert_eq!((done.status.code(), done.stdout.len()), (Some(2), 0), "{args:?}");
    }
    assert!(!home.0.join(".local").exists());
    assert!(cli(&home, &["--help"]).output().unwrap().status.success());
}
