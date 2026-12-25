//! The `status`, `agents` and `burst` commands of `bin/siso-room`, without Python and without child processes.
//!
//! `bin/siso-room` and siso-disk's `capacity.py`, `claims.py` and `pressure.py` are the specification. Both programs
//! share the same state files and kernel locks, so either can run beside the other.
pub mod decision;
pub mod disk;
pub mod host;
pub mod linux;
#[cfg(target_os = "macos")]
pub mod macos;
pub mod process;
pub mod report;
pub mod state;

use std::io;

pub const MIB: i128 = 1 << 20;
pub const GIB: i128 = 1 << 30;

/// A stable reason code, as `diagnose` in `bin/siso-room` prints it. Never a path or a command line.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Fail(pub &'static str);

pub const PROBE_ERROR: Fail = Fail("probe-error");
pub const CLAIMS_UNREADABLE: Fail = Fail("claims-unreadable");
pub const STATE_UNSAFE: Fail = Fail("state-unsafe");
pub const INCOMPLETE: Fail = Fail("telemetry-incomplete");
/// What `diagnose` answers for any JSON that does not parse, whoever wrote it.
pub const BAD_JSON: Fail = Fail("disk-probe-unavailable");

impl From<io::Error> for Fail {
    fn from(e: io::Error) -> Self {
        if e.kind() == io::ErrorKind::NotFound {
            Fail("probe-missing")
        } else {
            PROBE_ERROR
        }
    }
}

pub type Result<T> = std::result::Result<T, Fail>;
