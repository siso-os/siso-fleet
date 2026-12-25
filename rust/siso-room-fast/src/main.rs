use siso_room_fast::{decision, host, report, state, Fail, Result};
use std::env;
use std::ffi::OsString;
use std::io::Write;
use std::os::unix::process::ExitStatusExt;
use std::process::{exit, Command};
use std::time::{SystemTime, UNIX_EPOCH};

const USAGE: &str = "usage: siso-room-fast agents [--json] [--admit]
       siso-room-fast status [--json]
       siso-room-fast burst [--slots N] [--timeout SECONDS] -- COMMAND

The same answers, files and exit codes as siso-room. Use siso-room for check and run.";

const WAIT: i32 = 75;
const UNKNOWN: i32 = 2;

fn refuse(why: &str) -> ! {
    eprintln!("{USAGE}\nsiso-room-fast: error: {why}");
    exit(2)
}

#[derive(Default)]
struct Options {
    mode: String,
    json: bool,
    admit: bool,
    slots: i64,
    timeout: f64,
    command: Vec<OsString>,
}

fn options() -> Options {
    let mut args: Vec<OsString> = env::args_os().skip(1).collect();
    let mut opt = Options { timeout: 300.0, ..Options::default() };
    let split = args.iter().position(|a| a == "--");
    if let Some(at) = split {
        opt.command = args.split_off(at).into_iter().skip(1).collect();
    }
    let mut args = args.into_iter().map(|a| a.into_string().unwrap_or_else(|_| refuse("arguments must be UTF-8")));
    while let Some(arg) = args.next() {
        let (name, inline) = match arg.split_once('=') {
            Some((name, value)) if name.starts_with("--") => (name, Some(value.to_owned())),
            _ => (arg.as_str(), None),
        };
        let mut value = || inline.clone().or_else(|| args.next()).unwrap_or_else(|| refuse(&format!("{name} needs a value")));
        match name {
            "-h" | "--help" => {
                println!("{USAGE}");
                exit(0)
            }
            "--json" if inline.is_none() => opt.json = true,
            "--admit" if inline.is_none() => opt.admit = true,
            "--slots" => opt.slots = value().trim().parse().unwrap_or_else(|_| refuse("--slots takes a whole number")),
            "--timeout" => opt.timeout = value().trim().parse().unwrap_or_else(|_| refuse("--timeout takes seconds")),
            "agents" | "status" | "burst" if opt.mode.is_empty() => opt.mode = arg,
            "check" | "run" => refuse("check and run stay with siso-room"),
            _ => refuse(&format!("unrecognized argument: {arg}")),
        }
    }
    if opt.mode.is_empty() {
        refuse("choose agents, status or burst");
    }
    if opt.admit && opt.mode != "agents" {
        refuse("--admit is for agents only");
    }
    if opt.mode == "burst" && (opt.command.is_empty() || opt.json) {
        refuse("burst takes -- COMMAND and does not support --json");
    }
    if opt.mode != "burst" && split.is_some() {
        refuse(&format!("{} takes no command", opt.mode));
    }
    opt
}

fn say(line: &str) {
    // A reader that has gone away changes nothing about the answer.
    let _ = writeln!(std::io::stdout(), "{line}");
}

fn now() -> Result<i128> {
    Ok(SystemTime::now().duration_since(UNIX_EPOCH).map_err(|_| siso_room_fast::PROBE_ERROR)?.as_secs().into())
}

fn agents(opt: &Options) -> i32 {
    let answer = host::home().and_then(|home| {
        decision::agents(&host::room_state(&home), opt.admit, now()?, |jobs| host::measure(&home, jobs), host::sample)
    });
    match answer {
        Ok(d) => {
            say(&if opt.json { report::agents_json(&d) } else { report::agents_text(&d) });
            if opt.admit && d.verdict == "wait" { WAIT } else { 0 }
        }
        Err(why) => {
            say(&if opt.json {
                report::unknown_json(why)
            } else {
                format!("Unknown agent capacity ({}). Defer new starts.", why.0)
            });
            UNKNOWN
        }
    }
}

fn status(opt: &Options) -> i32 {
    let answer = host::home()
        .and_then(|home| decision::status(&host::room_state(&home), now()?, |jobs| host::measure(&home, jobs)));
    match answer {
        Ok(r) => {
            say(&if opt.json { report::status_json(&r) } else { report::status_text(&r) });
            0
        }
        Err(why) => {
            if opt.json {
                say(&report::unknown_json(why));
            } else {
                eprintln!("Unknown capacity ({}). Check local tools.", why.0);
            }
            UNKNOWN
        }
    }
}

fn default_slots() -> Result<i64> {
    let cores = host::cores().unwrap_or(4) as i64;
    let usual = if host::host_name()? == "mini" { (cores / 2).clamp(2, 6) } else { (cores / 4).clamp(1, 4) };
    match env::var("SISO_BURST_SLOTS") {
        Ok(n) if !n.is_empty() => n.trim().parse().map_err(|_| Fail("SISO_BURST_SLOTS must be a whole number")),
        _ => Ok(usual),
    }
}

extern "C" fn leave_it_to_the_child(_: libc::c_int) {}

fn burst(opt: &Options) -> i32 {
    let taken = host::home().and_then(|home| {
        let slots = if opt.slots > 0 { opt.slots } else { default_slots()? };
        Ok((slots, state::burst_slot(&host::room_state(&home), slots, opt.timeout)?))
    });
    let (id, _lock) = match taken {
        Ok((_, Some(slot))) => slot,
        Ok((slots, None)) => {
            eprintln!("siso-room burst: all {slots} compute slots busy after {:.0}s", opt.timeout);
            return WAIT;
        }
        Err(why) => {
            eprintln!("siso-room burst: no slot ({})", why.0);
            return 1;
        }
    };
    // Ctrl-C reaches the child too. We must outlive it, or the slot is free while it still winds down.
    let handler = leave_it_to_the_child as extern "C" fn(libc::c_int) as libc::sighandler_t;
    // SAFETY: the handler does nothing, and exec gives the child the default action back.
    unsafe {
        libc::signal(libc::SIGINT, handler);
        libc::signal(libc::SIGQUIT, handler);
    }
    // A nested gate reads the first variable and takes no second slot, which would wait for its own parent.
    let ran = Command::new(&opt.command[0])
        .args(&opt.command[1..])
        .env("SISO_IN_BURST_SLOT", "1")
        .env("SISO_BURST_SLOT", id.to_string())
        .status();
    match ran {
        // A negative signal number, as Python's returncode has it.
        Ok(status) => status.code().unwrap_or_else(|| -status.signal().unwrap_or(1)),
        Err(e) => {
            eprintln!("siso-room burst: could not start the command: {e}");
            1
        }
    }
}

fn main() {
    let opt = options();
    exit(match opt.mode.as_str() {
        "agents" => agents(&opt),
        "status" => status(&opt),
        _ => burst(&opt),
    })
}
