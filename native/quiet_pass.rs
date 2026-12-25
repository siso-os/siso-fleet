// quiet_pass.rs: Zero-dependency native Rust implementation of SISO `quiet-pass`.
//
// Compile:
//   rustc --edition=2021 -O -C strip=symbols -C panic=abort -C codegen-units=1 \
//     native/quiet_pass.rs -o ~/.siso/native/bin/quiet-pass
//
// Features (100% parity with bin/quiet-pass):
//   - Exact CLI flags (--label, --tail, --max, --timeout, --keep, --allow-empty, --format,
//     --version, --self-test, -h/--help) and output format (default & siso-run).
//   - Fail-closed EMPTY / SKIPPED-ALL (exit 5) across TAP/node, pytest, vitest, jest,
//     unittest, mocha, cargo, and go test runners.
//   - Bounded-RAM streaming failure analyzer & root-cause ranker (handles 50MB single-line
//     and 160k-line floods in <2 MiB RAM, strips ANSI/NUL/CR, handles invalid UTF-8).
//   - Fair FIFO queue with burst slots, nested-run bypass, fast-command bypass (<10s),
//     atomic durations.json tracking + pruning, and macOS turn awareness.
//   - Cross-OS child+grandchild death on runner SIGKILL via zero-exec pipe-EOF watchdog
//     (+ Linux PR_SET_PDEATHSIG + nice 19), Linux cgroup v2 OOM detection, pipefail guard,
//     and non-interactive pager hardening (GIT_PAGER=cat, PAGER=cat, LESS=-FRX).
//   - Fail-open on full disk (ENOSPC), unwritable state dirs, or corrupt durations.json.
//
// Safety: All parsing, SHA-256, JSON, streaming analysis, ranking, pruning, and formatting
// are 100% safe Rust. Minimal POSIX FFI (flock, kill, setsid, nice, prctl, pipe, fork,
// waitpid, signal/siginterrupt, statvfs, sysconf/sysctl, macOS F_GETLK) is isolated in
// `mod posix` with explicit SAFETY comments.

use std::collections::{BTreeMap, HashSet, VecDeque};
use std::env;
use std::ffi::OsString;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Seek, SeekFrom, Write};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, PermissionsExt};
use std::os::unix::io::{AsRawFd, RawFd};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{self, Command, Stdio};
use std::sync::atomic::{AtomicI32, AtomicU64, Ordering};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

const VERSION: &str = "1.0.0";
const MAX_LINE_BYTES: usize = 4096;
const MAX_STORED_CHARS: usize = 512;

static GOT_SIGNAL: AtomicI32 = AtomicI32::new(0);
static RNG_COUNTER: AtomicU64 = AtomicU64::new(1);

// ============================================================================
// Minimal, audited POSIX FFI layer (Linux & macOS, arm64 & x86_64)
// ============================================================================
mod posix {
    use std::ffi::{c_char, c_int, c_long, c_uint, c_ulong, c_void, CString};
    use std::io;
    use std::os::unix::ffi::OsStrExt;
    use std::os::unix::io::RawFd;
    use std::path::Path;
    use std::sync::atomic::Ordering;

    pub const LOCK_SH: c_int = 1;
    pub const LOCK_EX: c_int = 2;
    pub const LOCK_NB: c_int = 4;
    pub const LOCK_UN: c_int = 8;

    pub const SIGHUP: c_int = 1;
    pub const SIGINT: c_int = 2;
    pub const SIGQUIT: c_int = 3;
    pub const SIGILL: c_int = 4;
    pub const SIGTRAP: c_int = 5;
    pub const SIGABRT: c_int = 6;
    pub const SIGFPE: c_int = 8;
    pub const SIGKILL: c_int = 9;
    pub const SIGSEGV: c_int = 11;
    pub const SIGPIPE: c_int = 13;
    pub const SIGALRM: c_int = 14;
    pub const SIGTERM: c_int = 15;

    #[cfg(target_os = "linux")]
    pub const SIGBUS: c_int = 7;
    #[cfg(target_os = "macos")]
    pub const SIGBUS: c_int = 10;

    #[cfg(target_os = "linux")]
    pub const SIGUSR1: c_int = 10;
    #[cfg(target_os = "macos")]
    pub const SIGUSR1: c_int = 30;

    #[cfg(target_os = "linux")]
    pub const SIGUSR2: c_int = 12;
    #[cfg(target_os = "macos")]
    pub const SIGUSR2: c_int = 31;

    pub const WNOHANG: c_int = 1;
    pub const F_SETFD: c_int = 2;
    pub const FD_CLOEXEC: c_int = 1;

    pub const EINTR: c_int = 4;
    pub const EPERM: c_int = 1;
    pub const ENOENT: c_int = 2;
    pub const EACCES: c_int = 13;
    pub const EISDIR: c_int = 21;

    #[cfg(target_os = "linux")]
    pub const EWOULDBLOCK: c_int = 11;
    #[cfg(target_os = "macos")]
    pub const EWOULDBLOCK: c_int = 35;

    #[cfg(all(target_os = "linux", any(target_arch = "aarch64", target_arch = "arm")))]
    pub const O_NOFOLLOW: c_int = 0o100000;
    #[cfg(all(
        target_os = "linux",
        not(any(target_arch = "aarch64", target_arch = "arm"))
    ))]
    pub const O_NOFOLLOW: c_int = 0o400000;
    #[cfg(target_os = "macos")]
    pub const O_NOFOLLOW: c_int = 0x0100;

    #[cfg(target_os = "linux")]
    pub const O_NONBLOCK: c_int = 0o4000;
    #[cfg(target_os = "macos")]
    pub const O_NONBLOCK: c_int = 0x0004;

    #[cfg(target_os = "linux")]
    const _SC_PAGE_SIZE: c_int = 30;
    #[cfg(target_os = "linux")]
    const _SC_PHYS_PAGES: c_int = 85;
    #[cfg(target_os = "linux")]
    const PR_SET_PDEATHSIG: c_int = 1;

    #[cfg(target_os = "macos")]
    const F_GETLK: c_int = 7;
    #[cfg(target_os = "macos")]
    const F_WRLCK: i16 = 3;
    #[cfg(target_os = "macos")]
    const F_UNLCK: i16 = 2;
    #[cfg(target_os = "macos")]
    const SEEK_SET: i16 = 0;

    #[repr(C)]
    struct Timespec {
        tv_sec: c_long,
        tv_nsec: c_long,
    }

    #[cfg(target_os = "linux")]
    #[repr(C)]
    struct Statvfs {
        f_bsize: c_ulong,
        f_frsize: c_ulong,
        f_blocks: u64,
        f_bfree: u64,
        f_bavail: u64,
        f_files: u64,
        f_ffree: u64,
        f_favail: u64,
        f_fsid: c_ulong,
        f_flag: c_ulong,
        f_namemax: c_ulong,
        f_type: c_uint,
        __f_spare: [c_int; 5],
        _pad: [u64; 8],
    }

    #[cfg(target_os = "macos")]
    #[repr(C)]
    struct Statvfs {
        f_bsize: c_ulong,
        f_frsize: c_ulong,
        f_blocks: u32,
        f_bfree: u32,
        f_bavail: u32,
        f_files: u32,
        f_ffree: u32,
        f_favail: u32,
        f_fsid: c_ulong,
        f_flag: c_ulong,
        f_namemax: c_ulong,
        _pad: [u64; 8],
    }

    #[cfg(target_os = "macos")]
    #[repr(C)]
    struct MacFlock {
        l_start: i64,
        l_len: i64,
        l_pid: i32,
        l_type: i16,
        l_whence: i16,
    }

    extern "C" {
        fn flock(fd: c_int, operation: c_int) -> c_int;
        fn getuid() -> c_uint;
        fn kill(pid: c_int, sig: c_int) -> c_int;
        fn setsid() -> c_int;
        fn nice(inc: c_int) -> c_int;
        fn pipe(fds: *mut c_int) -> c_int;
        fn fork() -> c_int;
        fn read(fd: c_int, buf: *mut c_void, count: usize) -> isize;
        fn write(fd: c_int, buf: *const c_void, count: usize) -> isize;
        fn close(fd: c_int) -> c_int;
        fn dup2(oldfd: c_int, newfd: c_int) -> c_int;
        fn open(path: *const c_char, oflag: c_int, ...) -> c_int;
        fn fcntl(fd: c_int, cmd: c_int, ...) -> c_int;
        fn waitpid(pid: c_int, status: *mut c_int, options: c_int) -> c_int;
        fn nanosleep(req: *const Timespec, rem: *mut Timespec) -> c_int;
        fn _exit(status: c_int) -> !;
        fn signal(sig: c_int, handler: usize) -> usize;
        fn siginterrupt(sig: c_int, flag: c_int) -> c_int;
        fn statvfs(path: *const c_char, buf: *mut Statvfs) -> c_int;
        #[cfg(target_os = "linux")]
        fn sysconf(name: c_int) -> c_long;
        #[cfg(target_os = "linux")]
        fn prctl(option: c_int, ...) -> c_int;
        #[cfg(target_os = "macos")]
        fn sysctlbyname(
            name: *const c_char,
            oldp: *mut c_void,
            oldlenp: *mut usize,
            newp: *const c_void,
            newlen: usize,
        ) -> c_int;
    }

    extern "C" fn handle_signal(sig: c_int) {
        super::GOT_SIGNAL.store(sig, Ordering::SeqCst);
    }

    pub fn install_signal_handlers() {
        // SAFETY: `handle_signal` only performs an atomic store (async-signal-safe).
        // `siginterrupt(..., 1)` disables SA_RESTART so blocking `waitpid` wakes with EINTR.
        unsafe {
            let h = handle_signal as *const () as usize;
            signal(SIGTERM, h);
            siginterrupt(SIGTERM, 1);
            signal(SIGINT, h);
            siginterrupt(SIGINT, 1);
        }
    }

    pub fn restore_default_signals() {
        // SAFETY: SIG_DFL is 0 on both Linux and macOS.
        unsafe {
            signal(SIGTERM, 0);
            signal(SIGINT, 0);
        }
    }

    pub fn uid() -> u32 {
        // SAFETY: `getuid` has no preconditions and never fails.
        unsafe { getuid() }
    }

    pub fn flock_fd(fd: RawFd, op: c_int) -> io::Result<()> {
        // SAFETY: Caller passes a valid open file descriptor.
        let rc = unsafe { flock(fd, op) };
        if rc == 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    }

    pub fn is_would_block(err: &io::Error) -> bool {
        err.kind() == io::ErrorKind::WouldBlock || err.raw_os_error() == Some(EWOULDBLOCK)
    }

    pub fn send_signal(pid: i32, sig: c_int) -> io::Result<()> {
        // SAFETY: POSIX `kill(pid, sig)`.
        let rc = unsafe { kill(pid, sig) };
        if rc == 0 {
            Ok(())
        } else {
            Err(io::Error::last_os_error())
        }
    }

    pub fn pid_alive(pid: i32) -> bool {
        if pid <= 0 {
            return false;
        }
        // SAFETY: `kill(pid, 0)` probes process existence without sending a signal.
        let rc = unsafe { kill(pid, 0) };
        if rc == 0 {
            true
        } else {
            io::Error::last_os_error().raw_os_error() == Some(EPERM)
        }
    }

    pub fn preexec_setup(low_priority: bool) {
        // SAFETY: Called inside `CommandExt::pre_exec` right after fork, before exec.
        // `setsid`, `nice`, and `prctl` are safe in single-threaded post-fork child.
        unsafe {
            setsid();
            if low_priority {
                let cur = nice(0);
                if cur < 19 {
                    nice(19 - cur);
                }
            }
            #[cfg(target_os = "linux")]
            {
                prctl(PR_SET_PDEATHSIG, SIGKILL as c_long, 0 as c_long, 0 as c_long, 0 as c_long);
            }
        }
    }

    pub fn pipe_cloexec() -> io::Result<(RawFd, RawFd)> {
        let mut fds = [-1 as c_int; 2];
        // SAFETY: `fds` points to 2 valid c_ints. Setting FD_CLOEXEC prevents child inheritance.
        unsafe {
            if pipe(fds.as_mut_ptr()) != 0 {
                return Err(io::Error::last_os_error());
            }
            fcntl(fds[0], F_SETFD, FD_CLOEXEC);
            fcntl(fds[1], F_SETFD, FD_CLOEXEC);
        }
        Ok((fds[0], fds[1]))
    }

    pub fn close_fd(fd: RawFd) {
        if fd >= 0 {
            // SAFETY: Best-effort close of owned fd.
            unsafe {
                close(fd);
            }
        }
    }

    pub fn write_all_best_effort(fd: RawFd, data: &[u8]) {
        if fd < 0 {
            return;
        }
        // SAFETY: `data` is a valid byte slice of length `data.len()`.
        unsafe {
            let _ = write(fd, data.as_ptr() as *const c_void, data.len());
        }
    }

    /// Fork a zero-exec pipe-EOF process-group watchdog.
    /// Must only be called while the parent process is single-threaded.
    pub fn spawn_watchdog(
        r_fd: RawFd,
        w_fd: RawFd,
        child_pid: i32,
        log_fd: Option<RawFd>,
        slot_fd: Option<RawFd>,
    ) -> Option<i32> {
        // SAFETY: Process is single-threaded (no Rust threads spawned). The forked child only
        // invokes async-signal-safe POSIX syscalls and exits via `_exit(0)`.
        let pid = unsafe { fork() };
        if pid < 0 {
            return None;
        }
        if pid == 0 {
            unsafe {
                setsid();
                close(w_fd);
                if let Some(fd) = log_fd {
                    close(fd);
                }
                if let Some(fd) = slot_fd {
                    close(fd);
                }
                // Detach stdio so parent's pipes (e.g. test harnesses) never stay open.
                let devnull = open(b"/dev/null\0".as_ptr() as *const c_char, 2); // O_RDWR
                if devnull >= 0 {
                    dup2(devnull, 0);
                    dup2(devnull, 1);
                    dup2(devnull, 2);
                    if devnull > 2 {
                        close(devnull);
                    }
                }
                let mut buf = [0u8; 4];
                let mut total = 0usize;
                loop {
                    let n = read(
                        r_fd,
                        buf.as_mut_ptr().add(total) as *mut c_void,
                        buf.len() - total,
                    );
                    if n < 0 {
                        if io::Error::last_os_error().raw_os_error() == Some(EINTR) {
                            continue;
                        }
                        break;
                    }
                    if n == 0 {
                        break;
                    }
                    total += n as usize;
                    if total >= 3 {
                        break;
                    }
                }
                close(r_fd);
                if !(total >= 2 && buf[0] == b'O' && buf[1] == b'K') {
                    kill(-child_pid, SIGTERM);
                    let ts = Timespec {
                        tv_sec: 0,
                        tv_nsec: 100_000_000,
                    };
                    nanosleep(&ts, std::ptr::null_mut());
                    kill(-child_pid, SIGKILL);
                }
                _exit(0);
            }
        }
        Some(pid)
    }

    pub enum WaitResult {
        Exited(i32),
        Running,
        Interrupted,
        Error,
    }

    pub fn waitpid_status(pid: i32, nohang: bool) -> WaitResult {
        let mut status: c_int = 0;
        let flags = if nohang { WNOHANG } else { 0 };
        // SAFETY: `status` is a valid out pointer.
        let r = unsafe { waitpid(pid, &mut status, flags) };
        if r == pid {
            WaitResult::Exited(status)
        } else if r == 0 {
            WaitResult::Running
        } else if io::Error::last_os_error().raw_os_error() == Some(EINTR) {
            WaitResult::Interrupted
        } else {
            WaitResult::Error
        }
    }

    pub fn decode_wait_status(status: i32) -> i32 {
        let sig = status & 0x7f;
        if sig == 0 {
            (status >> 8) & 0xff
        } else if sig != 0x7f {
            -sig
        } else {
            1
        }
    }

    pub fn avail_bytes(path: &Path) -> Option<u64> {
        let cpath = CString::new(path.as_os_str().as_bytes()).ok()?;
        let mut buf: Statvfs = unsafe { std::mem::zeroed() };
        // SAFETY: `cpath` is NUL-terminated and `buf` is zeroed Statvfs with trailing pad.
        let rc = unsafe { statvfs(cpath.as_ptr(), &mut buf) };
        if rc != 0 {
            return None;
        }
        Some((buf.f_bavail as u64).saturating_mul(buf.f_frsize as u64))
    }

    pub fn total_ram_gb() -> u64 {
        #[cfg(target_os = "linux")]
        {
            // SAFETY: Standard POSIX sysconf query.
            let pages = unsafe { sysconf(_SC_PHYS_PAGES) };
            let page_sz = unsafe { sysconf(_SC_PAGE_SIZE) };
            if pages > 0 && page_sz > 0 {
                return ((pages as u128 * page_sz as u128) >> 30) as u64;
            }
            16
        }
        #[cfg(target_os = "macos")]
        {
            let mut mem: u64 = 0;
            let mut len = std::mem::size_of::<u64>();
            // SAFETY: Valid NUL-terminated sysctl name and output buffer.
            let rc = unsafe {
                sysctlbyname(
                    b"hw.memsize\0".as_ptr() as *const c_char,
                    (&mut mem as *mut u64) as *mut c_void,
                    &mut len,
                    std::ptr::null(),
                    0,
                )
            };
            if rc == 0 && mem > 0 {
                return mem >> 30;
            }
            16
        }
        #[cfg(not(any(target_os = "linux", target_os = "macos")))]
        {
            16
        }
    }

    #[cfg(target_os = "macos")]
    pub fn turn_file_locked(turn_path: &Path) -> bool {
        let Ok(cpath) = CString::new(turn_path.as_os_str().as_bytes()) else {
            return false;
        };
        // SAFETY: Read-only probe via F_GETLK never acquires the lock.
        let fd = unsafe { open(cpath.as_ptr(), O_NOFOLLOW | O_NONBLOCK) };
        if fd < 0 {
            return false;
        }
        let mut fl = MacFlock {
            l_start: 0,
            l_len: 0,
            l_pid: 0,
            l_type: F_WRLCK,
            l_whence: SEEK_SET,
        };
        let rc = unsafe { fcntl(fd, F_GETLK, &mut fl) };
        unsafe {
            close(fd);
        }
        rc == 0 && fl.l_type != F_UNLCK
    }

    #[cfg(not(target_os = "macos"))]
    pub fn turn_file_locked(_turn_path: &Path) -> bool {
        false
    }

    pub fn signal_name(sig: i32) -> String {
        match sig {
            SIGHUP => "SIGHUP".to_string(),
            SIGINT => "SIGINT".to_string(),
            SIGQUIT => "SIGQUIT".to_string(),
            SIGILL => "SIGILL".to_string(),
            SIGTRAP => "SIGTRAP".to_string(),
            SIGABRT => "SIGABRT".to_string(),
            SIGBUS => "SIGBUS".to_string(),
            SIGFPE => "SIGFPE".to_string(),
            SIGKILL => "SIGKILL".to_string(),
            SIGUSR1 => "SIGUSR1".to_string(),
            SIGSEGV => "SIGSEGV".to_string(),
            SIGUSR2 => "SIGUSR2".to_string(),
            SIGPIPE => "SIGPIPE".to_string(),
            SIGALRM => "SIGALRM".to_string(),
            SIGTERM => "SIGTERM".to_string(),
            _ => format!("SIG{sig}"),
        }
    }
}

// ============================================================================
// Pure-Rust SHA-256 (FIPS 180-4) for exact duration key parity
// ============================================================================
fn sha256_hex_16(input: &[u8]) -> String {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4,
        0xab1c5ed5, 0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe,
        0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f,
        0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7,
        0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc,
        0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b,
        0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116,
        0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
        0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab,
        0x5be0cd19,
    ];
    let bit_len = (input.len() as u64).wrapping_mul(8);
    let mut msg = Vec::with_capacity(input.len() + 72);
    msg.extend_from_slice(input);
    msg.push(0x80);
    while (msg.len() % 64) != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bit_len.to_be_bytes());

    for chunk in msg.chunks_exact(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([
                chunk[i * 4],
                chunk[i * 4 + 1],
                chunk[i * 4 + 2],
                chunk[i * 4 + 3],
            ]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16]
                .wrapping_add(s0)
                .wrapping_add(w[i - 7])
                .wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ ((!e) & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        h[0] = h[0].wrapping_add(a);
        h[1] = h[1].wrapping_add(b);
        h[2] = h[2].wrapping_add(c);
        h[3] = h[3].wrapping_add(d);
        h[4] = h[4].wrapping_add(e);
        h[5] = h[5].wrapping_add(f);
        h[6] = h[6].wrapping_add(g);
        h[7] = h[7].wrapping_add(hh);
    }
    format!("{:08x}{:08x}", h[0], h[1])
}

// ============================================================================
// Minimal zero-dep JSON serializer & tolerant parser (durations.json & meta)
// ============================================================================
fn json_escape_into(out: &mut String, s: &str) {
    out.push('"');
    for ch in s.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => {
                out.push_str(&format!("\\u{:04x}", c as u32));
            }
            c if c.is_ascii() => out.push(c),
            c => {
                let code = c as u32;
                if code <= 0xFFFF {
                    out.push_str(&format!("\\u{:04x}", code));
                } else {
                    let cp = code - 0x10000;
                    let hi = 0xD800 + (cp >> 10);
                    let lo = 0xDC00 + (cp & 0x3FF);
                    out.push_str(&format!("\\u{:04x}\\u{:04x}", hi, lo));
                }
            }
        }
    }
    out.push('"');
}

#[derive(Clone, Debug, PartialEq)]
enum JVal {
    Null,
    Bool(bool),
    Num(f64),
    Str(String),
    Arr(Vec<JVal>),
    Obj(Vec<(String, JVal)>),
}

struct JsonParser<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> JsonParser<'a> {
    fn new(s: &'a str) -> Self {
        Self {
            bytes: s.as_bytes(),
            pos: 0,
        }
    }

    fn skip_ws(&mut self) {
        while self.pos < self.bytes.len() {
            match self.bytes[self.pos] {
                b' ' | b'\t' | b'\n' | b'\r' => self.pos += 1,
                _ => break,
            }
        }
    }

    fn peek(&self) -> Option<u8> {
        self.bytes.get(self.pos).copied()
    }

    fn parse_val(&mut self, depth: usize) -> Option<JVal> {
        if depth > 32 {
            return None;
        }
        self.skip_ws();
        match self.peek()? {
            b'"' => self.parse_str().map(JVal::Str),
            b'{' => self.parse_obj(depth + 1),
            b'[' => self.parse_arr(depth + 1),
            b't' if self.bytes[self.pos..].starts_with(b"true") => {
                self.pos += 4;
                Some(JVal::Bool(true))
            }
            b'f' if self.bytes[self.pos..].starts_with(b"false") => {
                self.pos += 5;
                Some(JVal::Bool(false))
            }
            b'n' if self.bytes[self.pos..].starts_with(b"null") => {
                self.pos += 4;
                Some(JVal::Null)
            }
            b'-' | b'0'..=b'9' => self.parse_num(),
            _ => None,
        }
    }

    fn parse_str(&mut self) -> Option<String> {
        if self.peek()? != b'"' {
            return None;
        }
        self.pos += 1;
        let mut out = String::new();
        while self.pos < self.bytes.len() {
            let b = self.bytes[self.pos];
            if b == b'"' {
                self.pos += 1;
                return Some(out);
            }
            if b == b'\\' {
                self.pos += 1;
                let esc = *self.bytes.get(self.pos)?;
                self.pos += 1;
                match esc {
                    b'"' => out.push('"'),
                    b'\\' => out.push('\\'),
                    b'/' => out.push('/'),
                    b'b' => out.push('\x08'),
                    b'f' => out.push('\x0c'),
                    b'n' => out.push('\n'),
                    b'r' => out.push('\r'),
                    b't' => out.push('\t'),
                    b'u' => {
                        if self.pos + 4 > self.bytes.len() {
                            return None;
                        }
                        let hex = std::str::from_utf8(&self.bytes[self.pos..self.pos + 4]).ok()?;
                        let code = u16::from_str_radix(hex, 16).ok()?;
                        self.pos += 4;
                        if (0xD800..=0xDBFF).contains(&code)
                            && self.pos + 6 <= self.bytes.len()
                            && &self.bytes[self.pos..self.pos + 2] == b"\\u"
                        {
                            let hex2 =
                                std::str::from_utf8(&self.bytes[self.pos + 2..self.pos + 6])
                                    .ok()?;
                            let lo = u16::from_str_radix(hex2, 16).ok()?;
                            if (0xDC00..=0xDFFF).contains(&lo) {
                                self.pos += 6;
                                let cp = 0x10000
                                    + (((code as u32 - 0xD800) << 10) | (lo as u32 - 0xDC00));
                                out.push(char::from_u32(cp).unwrap_or('\u{FFFD}'));
                                continue;
                            }
                        }
                        out.push(char::from_u32(code as u32).unwrap_or('\u{FFFD}'));
                    }
                    _ => return None,
                }
            } else {
                let start = self.pos;
                while self.pos < self.bytes.len()
                    && self.bytes[self.pos] != b'"'
                    && self.bytes[self.pos] != b'\\'
                {
                    self.pos += 1;
                }
                let seg = std::str::from_utf8(&self.bytes[start..self.pos]).ok()?;
                out.push_str(seg);
            }
        }
        None
    }

    fn parse_num(&mut self) -> Option<JVal> {
        let start = self.pos;
        if self.peek() == Some(b'-') {
            self.pos += 1;
        }
        let dstart = self.pos;
        while matches!(self.peek(), Some(b'0'..=b'9')) {
            self.pos += 1;
        }
        if self.pos == dstart {
            return None;
        }
        if self.peek() == Some(b'.') {
            self.pos += 1;
            let fstart = self.pos;
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
            if self.pos == fstart {
                return None;
            }
        }
        if matches!(self.peek(), Some(b'e' | b'E')) {
            self.pos += 1;
            if matches!(self.peek(), Some(b'+' | b'-')) {
                self.pos += 1;
            }
            let estart = self.pos;
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
            if self.pos == estart {
                return None;
            }
        }
        let s = std::str::from_utf8(&self.bytes[start..self.pos]).ok()?;
        let n = s.parse::<f64>().ok()?;
        Some(JVal::Num(n))
    }

    fn parse_arr(&mut self, depth: usize) -> Option<JVal> {
        self.pos += 1; // '['
        let mut items = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b']') {
            self.pos += 1;
            return Some(JVal::Arr(items));
        }
        loop {
            items.push(self.parse_val(depth)?);
            self.skip_ws();
            match self.peek()? {
                b',' => self.pos += 1,
                b']' => {
                    self.pos += 1;
                    return Some(JVal::Arr(items));
                }
                _ => return None,
            }
        }
    }

    fn parse_obj(&mut self, depth: usize) -> Option<JVal> {
        self.pos += 1; // '{'
        let mut pairs = Vec::new();
        self.skip_ws();
        if self.peek() == Some(b'}') {
            self.pos += 1;
            return Some(JVal::Obj(pairs));
        }
        loop {
            self.skip_ws();
            let key = self.parse_str()?;
            self.skip_ws();
            if self.peek()? != b':' {
                return None;
            }
            self.pos += 1;
            let val = self.parse_val(depth)?;
            pairs.push((key, val));
            self.skip_ws();
            match self.peek()? {
                b',' => self.pos += 1,
                b'}' => {
                    self.pos += 1;
                    return Some(JVal::Obj(pairs));
                }
                _ => return None,
            }
        }
    }
}

fn parse_json(s: &str) -> Option<JVal> {
    let mut p = JsonParser::new(s);
    let v = p.parse_val(0)?;
    p.skip_ws();
    if p.pos == p.bytes.len() {
        Some(v)
    } else {
        None
    }
}

// ============================================================================
// Formatting & string helpers
// ============================================================================
fn trunc_chars(s: &str, max_chars: usize) -> &str {
    match s.char_indices().nth(max_chars) {
        Some((idx, _)) => &s[..idx],
        None => s,
    }
}

fn collapse_ws(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for part in s.split_whitespace() {
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(part);
    }
    out
}

fn py_basename(path: &str) -> &str {
    match path.rsplit_once('/') {
        Some((_, tail)) => tail,
        None => path,
    }
}

fn fmt_g(v: f64) -> String {
    // Matches Python `{v:g}` for normal timeouts / waits (e.g. 180.0 -> "180", 0.35 -> "0.35").
    if !v.is_finite() {
        return format!("{v}");
    }
    if v == 0.0 {
        return "0".to_string();
    }
    let abs = v.abs();
    if (1e-4..1e6).contains(&abs) {
        let s = format!("{v:.6}");
        let trimmed = s.trim_end_matches('0').trim_end_matches('.');
        trimmed.to_string()
    } else {
        format!("{v:e}")
    }
}

#[cfg(target_os = "linux")]
fn fmt_g3(v: f64) -> String {
    // Matches Python `{v:.3g}` for cgroup memory limit GB display (e.g. 3.0 -> "3", 1.5 -> "1.5").
    if !v.is_finite() || v == 0.0 {
        return "0".to_string();
    }
    let abs = v.abs();
    let exp = abs.log10().floor() as i32;
    let dec = (2 - exp).max(0) as usize;
    let s = format!("{v:.dec$}");
    if s.contains('.') {
        s.trim_end_matches('0').trim_end_matches('.').to_string()
    } else {
        s
    }
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

fn now_nanos() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0)
}

fn rand_hex(nbytes: usize) -> String {
    let mut seed = now_nanos() as u64
        ^ ((process::id() as u64).wrapping_mul(0x9e3779b97f4a7c15))
        ^ RNG_COUNTER
            .fetch_add(1, Ordering::Relaxed)
            .wrapping_mul(0xbf58476d1ce4e5b9);
    let mut out = String::with_capacity(nbytes * 2);
    for _ in 0..nbytes {
        seed ^= seed << 13;
        seed ^= seed >> 7;
        seed ^= seed << 17;
        out.push_str(&format!("{:02x}", (seed & 0xff) as u8));
    }
    out
}

fn env_nonempty(key: &str) -> Option<String> {
    env::var(key).ok().filter(|v| !v.is_empty())
}

fn env_f64(key: &str, default: f64) -> f64 {
    env::var(key)
        .ok()
        .and_then(|v| v.parse::<f64>().ok())
        .filter(|v| v.is_finite())
        .map(|v| v.max(0.0))
        .unwrap_or(default)
}

fn env_usize(key: &str, default: usize) -> usize {
    env::var(key)
        .ok()
        .and_then(|v| v.parse::<isize>().ok())
        .map(|v| v.max(0) as usize)
        .unwrap_or(default)
}

fn home_dir() -> PathBuf {
    if let Some(h) = env_nonempty("HOME") {
        return PathBuf::from(h);
    }
    PathBuf::from("/")
}

// ============================================================================
// Pipefail guard
// ============================================================================
fn guard_pipefail(cmd: Vec<String>) -> Vec<String> {
    if cmd.len() < 3 {
        return cmd;
    }
    let head = py_basename(&cmd[0]);
    if head != "bash" && head != "zsh" {
        return cmd;
    }
    let Some(c_idx) = cmd[1..].iter().position(|a| a == "-c").map(|i| i + 1) else {
        return cmd;
    };
    if c_idx + 1 >= cmd.len() {
        return cmd;
    }
    let script = &cmd[c_idx + 1];
    let pre = cmd[1..c_idx].join(" ");
    if !script.contains('|') || script.contains("pipefail") || pre.contains("-o pipefail") {
        return cmd;
    }
    let mut out = Vec::with_capacity(cmd.len() + 2);
    out.extend_from_slice(&cmd[..c_idx]);
    out.push("-o".to_string());
    out.push("pipefail".to_string());
    out.extend_from_slice(&cmd[c_idx..]);
    out
}

// ============================================================================
// Bounded line reader & cleaner (exact parity with _iter_bounded_lines/_clean_line)
// ============================================================================
fn strip_ansi(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == 0x1b && i + 1 < bytes.len() {
            let next = bytes[i + 1];
            if next == b'[' {
                // CSI: \x1b\[[0-9;?]*[ -/]*[@-~]
                let mut j = i + 2;
                while j < bytes.len() && (bytes[j].is_ascii_digit() || bytes[j] == b';' || bytes[j] == b'?') {
                    j += 1;
                }
                while j < bytes.len() && (0x20..=0x2f).contains(&bytes[j]) {
                    j += 1;
                }
                if j < bytes.len() && (0x40..=0x7e).contains(&bytes[j]) {
                    i = j + 1;
                    continue;
                }
            } else if next == b']' {
                // OSC: \x1b\][^\x07\x1b]*(?:\x07|\x1b\\)
                let mut j = i + 2;
                while j < bytes.len() && bytes[j] != 0x07 && bytes[j] != 0x1b {
                    j += 1;
                }
                if j < bytes.len() && bytes[j] == 0x07 {
                    i = j + 1;
                    continue;
                }
                if j + 1 < bytes.len() && bytes[j] == 0x1b && bytes[j + 1] == b'\\' {
                    i = j + 2;
                    continue;
                }
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn clean_line(mut raw: &[u8]) -> String {
    if raw.contains(&b'\r') {
        raw = raw
            .split(|&b| b == b'\r')
            .filter(|p| !p.is_empty())
            .last()
            .unwrap_or(b"");
    }
    let cleaned_owned: Vec<u8>;
    let slice = if raw.contains(&0u8) {
        cleaned_owned = raw.iter().copied().filter(|&b| b != 0).collect();
        cleaned_owned.as_slice()
    } else {
        raw
    };
    let text = String::from_utf8_lossy(slice);
    if text.contains('\x1b') {
        strip_ansi(&text)
    } else {
        text.into_owned()
    }
}

struct BoundedLineReader<R: BufRead> {
    reader: R,
    max_line_bytes: usize,
    buf: Vec<u8>,
}

impl<R: BufRead> BoundedLineReader<R> {
    fn new(reader: R, max_line_bytes: usize) -> Self {
        Self {
            reader,
            max_line_bytes,
            buf: Vec::with_capacity(max_line_bytes + 1),
        }
    }

    /// Reads next bounded line into `self.buf` (raw bytes without trailing `\n`, capped to `max_line_bytes`).
    /// Returns `Ok(false)` at EOF. Never allocates more than `max_line_bytes + 1` bytes.
    fn next_raw_line(&mut self) -> io::Result<bool> {
        self.buf.clear();
        let limit = self.max_line_bytes + 1;
        let mut saw_newline = false;
        while self.buf.len() < limit {
            let avail = self.reader.fill_buf()?;
            if avail.is_empty() {
                break;
            }
            let need = limit - self.buf.len();
            let take = avail.len().min(need);
            if let Some(nl) = avail[..take].iter().position(|&b| b == b'\n') {
                self.buf.extend_from_slice(&avail[..=nl]);
                self.reader.consume(nl + 1);
                saw_newline = true;
                break;
            } else {
                self.buf.extend_from_slice(&avail[..take]);
                self.reader.consume(take);
            }
        }
        if self.buf.is_empty() {
            return Ok(false);
        }
        if self.buf.len() > self.max_line_bytes && !saw_newline {
            // Drain remainder of overlong line until '\n' or EOF without allocating.
            loop {
                let avail = self.reader.fill_buf()?;
                if avail.is_empty() {
                    break;
                }
                if let Some(nl) = avail.iter().position(|&b| b == b'\n') {
                    self.reader.consume(nl + 1);
                    break;
                }
                let n = avail.len();
                self.reader.consume(n);
            }
        }
        if self.buf.len() > self.max_line_bytes {
            self.buf.truncate(self.max_line_bytes);
        }
        if self.buf.last() == Some(&b'\n') {
            self.buf.pop();
        }
        Ok(true)
    }
}

// ============================================================================
// Pattern matchers (100% safe, zero-regex-crate, exact parity with bin/quiet-pass)
// ============================================================================
#[inline]
fn is_word_byte(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
}

#[inline]
fn is_word_boundary_left(s: &[u8], idx: usize) -> bool {
    idx == 0 || !is_word_byte(s[idx - 1])
}

#[inline]
fn is_word_boundary_right(s: &[u8], end: usize) -> bool {
    end >= s.len() || !is_word_byte(s[end])
}

fn find_word_ci(hay: &str, needle_lower: &str) -> Option<usize> {
    let hb = hay.as_bytes();
    let nb = needle_lower.as_bytes();
    if nb.is_empty() || hb.len() < nb.len() {
        return None;
    }
    for i in 0..=hb.len() - nb.len() {
        if hb[i..i + nb.len()]
            .iter()
            .zip(nb.iter())
            .all(|(&a, &b)| a.to_ascii_lowercase() == b)
            && is_word_boundary_left(hb, i)
            && is_word_boundary_right(hb, i + nb.len())
        {
            return Some(i);
        }
    }
    None
}

fn contains_ci(hay: &str, needle_lower: &str) -> bool {
    let hb = hay.as_bytes();
    let nb = needle_lower.as_bytes();
    if nb.is_empty() || hb.len() < nb.len() {
        return false;
    }
    (0..=hb.len() - nb.len()).any(|i| {
        hb[i..i + nb.len()]
            .iter()
            .zip(nb.iter())
            .all(|(&a, &b)| a.to_ascii_lowercase() == b)
    })
}

fn starts_with_ci(hay: &str, prefix_lower: &str) -> bool {
    let hb = hay.as_bytes();
    let pb = prefix_lower.as_bytes();
    hb.len() >= pb.len()
        && hb[..pb.len()]
            .iter()
            .zip(pb.iter())
            .all(|(&a, &b)| a.to_ascii_lowercase() == b)
}

fn skip_ws(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && b[i].is_ascii_whitespace() {
        i += 1;
    }
    i
}

fn parse_uint_at(b: &[u8], i: usize) -> Option<(usize, usize)> {
    let mut j = i;
    while j < b.len() && b[j].is_ascii_digit() {
        j += 1;
    }
    if j == i {
        return None;
    }
    let s = std::str::from_utf8(&b[i..j]).ok()?;
    let val = s.parse::<usize>().ok()?;
    Some((val, j))
}

/// Finds `\b(\d+)\s+<word>\b` (case-sensitive word) in `s`.
fn find_num_before_word(s: &str, words: &[&str]) -> Option<usize> {
    let b = s.as_bytes();
    let mut i = 0;
    while i < b.len() {
        if b[i].is_ascii_digit() && is_word_boundary_left(b, i) {
            if let Some((val, after_num)) = parse_uint_at(b, i) {
                let ws_end = skip_ws(b, after_num);
                if ws_end > after_num {
                    for &w in words {
                        let wb = w.as_bytes();
                        if b[ws_end..].starts_with(wb) && is_word_boundary_right(b, ws_end + wb.len())
                        {
                            return Some(val);
                        }
                    }
                }
                i = after_num;
                continue;
            }
        }
        i += 1;
    }
    None
}

fn match_tap_prefix(s: &str) -> Option<&str> {
    if let Some(rest) = s.strip_prefix('#') {
        Some(rest.trim_start())
    } else if let Some(rest) = s.strip_prefix('ℹ') {
        Some(rest.trim_start())
    } else {
        None
    }
}

fn match_tap_metric(s: &str, keywords: &[&str]) -> Option<usize> {
    let rest = match_tap_prefix(s)?;
    let b = rest.as_bytes();
    for &kw in keywords {
        let kb = kw.as_bytes();
        if b.starts_with(kb) {
            let after = skip_ws(b, kb.len());
            if after > kb.len() {
                if let Some((val, end)) = parse_uint_at(b, after) {
                    if is_word_boundary_right(b, end) {
                        return Some(val);
                    }
                }
            }
        }
    }
    None
}

fn match_tap_plan_zero(s: &str) -> bool {
    if let Some(rest) = s.strip_prefix("1..0") {
        rest.as_bytes().first().map_or(true, |&c| !is_word_byte(c))
    } else {
        false
    }
}

fn match_ran_n_tests(s: &str) -> Option<usize> {
    let b = s.as_bytes();
    let mut i = 0;
    while i + 3 < b.len() {
        if &b[i..i + 3] == b"Ran" && is_word_boundary_left(b, i) {
            let ws1 = skip_ws(b, i + 3);
            if ws1 > i + 3 {
                if let Some((n, after_n)) = parse_uint_at(b, ws1) {
                    let ws2 = skip_ws(b, after_n);
                    if ws2 > after_n {
                        if b[ws2..].starts_with(b"tests") && is_word_boundary_right(b, ws2 + 5) {
                            return Some(n);
                        }
                        if b[ws2..].starts_with(b"test") && is_word_boundary_right(b, ws2 + 4) {
                            return Some(n);
                        }
                    }
                }
            }
        }
        i += 1;
    }
    None
}

fn match_unittest_ok_skip(s: &str) -> Option<usize> {
    let rest = s.strip_prefix("OK")?.trim_start();
    if !rest.starts_with('(') || !rest.ends_with(')') {
        return None;
    }
    let inner = &rest[1..rest.len() - 1];
    if inner.contains(')') {
        return None;
    }
    let b = inner.as_bytes();
    let needle = b"skipped=";
    for i in 0..b.len() {
        if b[i..].starts_with(needle) && is_word_boundary_left(b, i) {
            if let Some((n, _)) = parse_uint_at(b, i + needle.len()) {
                return Some(n);
            }
        }
    }
    None
}

fn match_pytest_zero(s: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    let b = lower.as_bytes();
    // 1. \bno\s+tests\s+ran\b
    for i in 0..b.len() {
        if b[i..].starts_with(b"no") && is_word_boundary_left(b, i) {
            let w1 = skip_ws(b, i + 2);
            if w1 > i + 2 && b[w1..].starts_with(b"tests") {
                let w2 = skip_ws(b, w1 + 5);
                if w2 > w1 + 5 && b[w2..].starts_with(b"ran") && is_word_boundary_right(b, w2 + 3) {
                    return true;
                }
            }
        }
        // 2. \bcollected\s+0\s+items?\b
        // 3. \bcollected\s+\d+\s+items?\s*/\s*\d+\s+deselected\s*/\s*0\s+selected\b
        if b[i..].starts_with(b"collected") && is_word_boundary_left(b, i) {
            let w1 = skip_ws(b, i + 9);
            if w1 > i + 9 {
                if let Some((num, after_num)) = parse_uint_at(b, w1) {
                    let w2 = skip_ws(b, after_num);
                    if w2 > after_num && b[w2..].starts_with(b"item") {
                        let item_end = if b[w2..].starts_with(b"items") {
                            w2 + 5
                        } else {
                            w2 + 4
                        };
                        if is_word_boundary_right(b, item_end) {
                            if num == 0 {
                                return true;
                            }
                            let p = skip_ws(b, item_end);
                            if p < b.len() && b[p] == b'/' {
                                let p = skip_ws(b, p + 1);
                                if let Some((_, a2)) = parse_uint_at(b, p) {
                                    let p = skip_ws(b, a2);
                                    if p > a2 && b[p..].starts_with(b"deselected") {
                                        let p = skip_ws(b, p + 10);
                                        if p < b.len() && b[p] == b'/' {
                                            let p = skip_ws(b, p + 1);
                                            if b[p..].starts_with(b"0") {
                                                let p2 = skip_ws(b, p + 1);
                                                if p2 > p + 1
                                                    && b[p2..].starts_with(b"selected")
                                                    && is_word_boundary_right(b, p2 + 8)
                                                {
                                                    return true;
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
    false
}

fn match_pytest_summary(s: &str) -> bool {
    if s.len() >= 2 && s.starts_with('=') && s.ends_with('=') {
        return true;
    }
    // \bin\s+\d+(?:\.\d+)?s\b
    let b = s.as_bytes();
    for i in 0..b.len() {
        if b[i..].starts_with(b"in") && is_word_boundary_left(b, i) {
            let w1 = skip_ws(b, i + 2);
            if w1 > i + 2 {
                if let Some((_, mut p)) = parse_uint_at(b, w1) {
                    if p < b.len() && b[p] == b'.' {
                        if let Some((_, p2)) = parse_uint_at(b, p + 1) {
                            p = p2;
                        } else {
                            continue;
                        }
                    }
                    if p < b.len() && b[p] == b's' && is_word_boundary_right(b, p + 1) {
                        return true;
                    }
                }
            }
        }
    }
    false
}

fn match_vitest_no_files(s: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    find_word_ci(&lower, "no test files found").is_some()
}

fn match_jest_no_tests(s: &str) -> bool {
    let lower = s.to_ascii_lowercase();
    find_word_ci(&lower, "no tests found").is_some()
}

fn match_prefixed_body<'a>(line: &'a str, prefix: &str) -> Option<&'a str> {
    let t = line.trim_start();
    let rest = t.strip_prefix(prefix)?;
    let b = rest.as_bytes();
    let ws = skip_ws(b, 0);
    if ws == 0 || ws >= b.len() {
        return None;
    }
    Some(&rest[ws..])
}

fn match_jest_suites_zero(line: &str) -> bool {
    let Some(body) = match_prefixed_body(line, "Test Suites:") else {
        return false;
    };
    let b = body.as_bytes();
    if !b.starts_with(b"0") {
        return false;
    }
    let ws = skip_ws(b, 1);
    ws > 1 && b[ws..].starts_with(b"total") && is_word_boundary_right(b, ws + 5)
}

fn match_cargo_result(s: &str) -> Option<(usize, usize)> {
    // ^test result:\s+ok\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;\s+(\d+)\s+ignored\b
    let rest = s.strip_prefix("test result:")?;
    let b = rest.as_bytes();
    let p = skip_ws(b, 0);
    if p == 0 || !b[p..].starts_with(b"ok.") {
        return None;
    }
    let p = skip_ws(b, p + 3);
    let (c_pass, a1) = parse_uint_at(b, p)?;
    let p = skip_ws(b, a1);
    if p == a1 || !b[p..].starts_with(b"passed;") {
        return None;
    }
    let p = skip_ws(b, p + 7);
    let (_, a2) = parse_uint_at(b, p)?;
    let p = skip_ws(b, a2);
    if p == a2 || !b[p..].starts_with(b"failed;") {
        return None;
    }
    let p = skip_ws(b, p + 7);
    let (c_ign, a3) = parse_uint_at(b, p)?;
    let p = skip_ws(b, a3);
    if p == a3 || !b[p..].starts_with(b"ignored") || !is_word_boundary_right(b, p + 7) {
        return None;
    }
    Some((c_pass, c_ign))
}

fn match_go_no_tests(s: &str) -> bool {
    // ^\?\s+\S+\s+\[no test files\]$
    if let Some(rest) = s.strip_prefix('?') {
        let mut parts = rest.split_whitespace();
        let first = parts.next();
        if first.is_some() && rest.ends_with("[no test files]") {
            let b = rest.as_bytes();
            let p = skip_ws(b, 0);
            if p > 0 {
                let mut q = p;
                while q < b.len() && !b[q].is_ascii_whitespace() {
                    q += 1;
                }
                let r = skip_ws(b, q);
                if r > q && &rest[r..] == "[no test files]" {
                    return true;
                }
            }
        }
    }
    // ^testing:\s+warning:\s+no tests to run$
    if let Some(rest) = s.strip_prefix("testing:") {
        let b = rest.as_bytes();
        let p = skip_ws(b, 0);
        if p > 0 && b[p..].starts_with(b"warning:") {
            let q = skip_ws(b, p + 8);
            if q > p + 8 && &rest[q..] == "no tests to run" {
                return true;
            }
        }
    }
    false
}

fn match_go_pass(s: &str) -> bool {
    // ^---\s+PASS:  OR  ^ok\s+\S+\s+(?:[\d.]+s|\(cached\))
    if let Some(rest) = s.strip_prefix("---") {
        let b = rest.as_bytes();
        let p = skip_ws(b, 0);
        if p > 0 && b[p..].starts_with(b"PASS:") {
            return true;
        }
    }
    if let Some(rest) = s.strip_prefix("ok") {
        let b = rest.as_bytes();
        let p = skip_ws(b, 0);
        if p > 0 {
            let mut q = p;
            while q < b.len() && !b[q].is_ascii_whitespace() {
                q += 1;
            }
            let r = skip_ws(b, q);
            if r > q {
                if b[r..].starts_with(b"(cached)") {
                    return true;
                }
                let mut d = r;
                while d < b.len() && (b[d].is_ascii_digit() || b[d] == b'.') {
                    d += 1;
                }
                if d > r && d < b.len() && b[d] == b's' {
                    return true;
                }
            }
        }
    }
    false
}

#[derive(Default)]
struct EmptyDetector {
    zero_signals: bool,
    passed_total: usize,
    skipped_total: usize,
    pending_ut_ran: Option<usize>,
    ut_saw_ok: bool,
}

impl EmptyDetector {
    fn feed(&mut self, line: &str, s: &str) {
        if match_tap_plan_zero(s) || match_tap_metric(s, &["tests"]) == Some(0) {
            self.zero_signals = true;
        }
        if let Some(v) = match_tap_metric(s, &["pass"]) {
            self.passed_total += v;
        }
        if let Some(v) = match_tap_metric(s, &["skipped", "todo", "cancelled"]) {
            self.skipped_total += v;
        }

        if let Some(n_ran) = match_ran_n_tests(s) {
            if n_ran == 0 {
                self.zero_signals = true;
                self.pending_ut_ran = Some(0);
            } else {
                if let Some(prev) = self.pending_ut_ran {
                    if !self.ut_saw_ok {
                        self.passed_total += prev;
                    }
                }
                self.pending_ut_ran = Some(n_ran);
                self.ut_saw_ok = false;
            }
        }
        if let Some(n_skip) = match_unittest_ok_skip(s) {
            self.skipped_total += n_skip;
            if let Some(prev) = self.pending_ut_ran {
                self.passed_total += prev.saturating_sub(n_skip);
                self.ut_saw_ok = true;
            }
        } else if s == "OK" {
            if let Some(prev) = self.pending_ut_ran {
                if !self.ut_saw_ok {
                    self.passed_total += prev;
                    self.ut_saw_ok = true;
                }
            }
        }

        if match_pytest_zero(s) {
            self.zero_signals = true;
        }
        if match_pytest_summary(s) {
            let mp = find_num_before_word(s, &["passed"]);
            let ms = find_num_before_word(s, &["skipped"]);
            let md = find_num_before_word(s, &["deselected"]);
            if let Some(v) = mp {
                self.passed_total += v;
            }
            if let Some(v) = ms {
                self.skipped_total += v;
            }
            if let Some(d) = md {
                if mp.is_none() && d > 0 {
                    self.zero_signals = true;
                }
            }
        }

        if match_vitest_no_files(s) {
            self.zero_signals = true;
        }
        if let Some(body) = match_prefixed_body(line, "Tests") {
            if let Some(val) = find_num_before_word(body, &["passed"]) {
                if val == 0 {
                    self.zero_signals = true;
                }
                self.passed_total += val;
            }
            if let Some(val) = find_num_before_word(body, &["skipped", "todo"]) {
                self.skipped_total += val;
            }
        }
        if let Some(body) = match_prefixed_body(line, "Test Files") {
            if find_num_before_word(body, &["passed"]) == Some(0) {
                self.zero_signals = true;
            }
        }

        if match_jest_no_tests(s) || match_jest_suites_zero(line) {
            self.zero_signals = true;
        }
        if let Some(body) = match_prefixed_body(line, "Tests:") {
            if let Some(val) = find_num_before_word(body, &["passed"]) {
                self.passed_total += val;
            }
            if let Some(val) = find_num_before_word(body, &["skipped", "todo", "pending"]) {
                self.skipped_total += val;
            }
            if find_num_before_word(body, &["total"]) == Some(0) {
                self.zero_signals = true;
            }
        }

        if let Some(val) = find_num_before_word(s, &["passing"]) {
            if val == 0 {
                self.zero_signals = true;
            }
            self.passed_total += val;
        }

        if let Some((c_pass, c_ign)) = match_cargo_result(s) {
            self.passed_total += c_pass;
            self.skipped_total += c_ign;
            if c_pass == 0 && c_ign == 0 {
                self.zero_signals = true;
            }
        }

        if match_go_no_tests(s) {
            self.zero_signals = true;
        } else if match_go_pass(s) {
            self.passed_total += 1;
        }
    }

    fn state_tuple(&self) -> (bool, usize, usize, Option<usize>, bool) {
        (
            self.zero_signals,
            self.passed_total,
            self.skipped_total,
            self.pending_ut_ran,
            self.ut_saw_ok,
        )
    }

    fn finish(mut self) -> (bool, bool) {
        if let Some(prev) = self.pending_ut_ran {
            if prev > 0 && !self.ut_saw_ok {
                self.passed_total += prev;
            }
        }
        let zero_tests = self.passed_total == 0 && self.zero_signals;
        let all_skipped = self.passed_total == 0 && !zero_tests && self.skipped_total > 0;
        (zero_tests, all_skipped)
    }
}

// ---- Failure classification matchers ----
fn is_boilerplate(s: &str) -> bool {
    let b = s.as_bytes();
    if starts_with_ci(s, "npm") {
        let p = skip_ws(b, 3);
        if p > 3 {
            let rest = &s[p..];
            if starts_with_ci(rest, "err!")
                || (starts_with_ci(rest, "error") && is_word_boundary_right(rest.as_bytes(), 5))
            {
                return true;
            }
        }
    }
    if starts_with_ci(s, "yarn") {
        let p = skip_ws(b, 4);
        if p > 4 {
            let rest = &s[p..];
            if starts_with_ci(rest, "error") && is_word_boundary_right(rest.as_bytes(), 5) {
                return true;
            }
        }
    }
    if starts_with_ci(s, "pnpm") {
        let p = skip_ws(b, 4);
        if p > 4 && starts_with_ci(&s[p..], "err_pnpm") {
            return true;
        }
    }
    if starts_with_ci(s, "make") {
        let mut p = 4;
        if p < b.len() && b[p] == b'[' {
            if let Some((_, after)) = parse_uint_at(b, p + 1) {
                if after < b.len() && b[after] == b']' {
                    p = after + 1;
                }
            }
        }
        if p < b.len() && b[p] == b':' {
            let q = skip_ws(b, p + 1);
            if b[q..].starts_with(b"***") {
                return true;
            }
        }
    }
    starts_with_ci(s, "command failed with exit code")
        || (starts_with_ci(s, "elifecycle") && is_word_boundary_right(b, 10))
        || starts_with_ci(s, "error command failed")
        || (starts_with_ci(s, "exited with code") && is_word_boundary_right(b, 16))
}

fn is_pass_noise(s: &str) -> bool {
    let b = s.as_bytes();
    if s.starts_with("PASS") && is_word_boundary_right(b, 4) {
        return true;
    }
    if s.starts_with('✓') || s.starts_with('✔') {
        return true;
    }
    if match_go_pass(s) {
        return true;
    }
    if let Some(rest) = s.strip_prefix("ok") {
        let rb = rest.as_bytes();
        let p = skip_ws(rb, 0);
        if p > 0 {
            if let Some((_, end)) = parse_uint_at(rb, p) {
                if is_word_boundary_right(rb, end) {
                    return true;
                }
            }
        }
    }
    false
}

fn is_py_tb(line: &str) -> bool {
    let t = line.trim_start();
    let Some(rest) = t.strip_prefix("File \"") else {
        return false;
    };
    let Some(q) = rest.find('"') else {
        return false;
    };
    if q == 0 {
        return false;
    }
    let Some(after) = rest[q + 1..].strip_prefix(", line ") else {
        return false;
    };
    after.as_bytes().first().map_or(false, |b| b.is_ascii_digit())
}

fn is_ts_rust_err(line: &str) -> bool {
    let b = line.as_bytes();
    for i in 0..b.len() {
        if b[i..].starts_with(b"error") && is_word_boundary_left(b, i) {
            let after = i + 5;
            // \berror\[E\d+\]:
            if b[after..].starts_with(b"[E") {
                if let Some((_, end)) = parse_uint_at(b, after + 2) {
                    if b[end..].starts_with(b"]:") {
                        return true;
                    }
                }
            }
            // \berror\s+TS\d+:
            let ws = skip_ws(b, after);
            if ws > after && b[ws..].starts_with(b"TS") {
                if let Some((_, end)) = parse_uint_at(b, ws + 2) {
                    if end < b.len() && b[end] == b':' {
                        return true;
                    }
                }
            }
        }
    }
    false
}

fn is_assert_diff(line: &str) -> bool {
    let t = line.trim_start();
    let tb = t.as_bytes();
    // ^\s*E\s+\S (case-insensitive)
    if tb.len() >= 3 && (tb[0] == b'E' || tb[0] == b'e') && tb[1].is_ascii_whitespace() {
        let p = skip_ws(tb, 1);
        if p < tb.len() {
            return true;
        }
    }
    // ^\s*(?:expected|received|actual|left|right|operator)\s*:
    for kw in ["expected", "received", "actual", "left", "right", "operator"] {
        if starts_with_ci(t, kw) {
            let p = skip_ws(tb, kw.len());
            if p < tb.len() && tb[p] == b':' {
                return true;
            }
        }
    }
    // ^\s*[+-]\s+(?:expected|received)\b
    if tb.len() >= 2 && (tb[0] == b'+' || tb[0] == b'-') && tb[1].is_ascii_whitespace() {
        let p = skip_ws(tb, 1);
        let rest = &t[p..];
        if (starts_with_ci(rest, "expected") && is_word_boundary_right(rest.as_bytes(), 8))
            || (starts_with_ci(rest, "received") && is_word_boundary_right(rest.as_bytes(), 8))
        {
            return true;
        }
    }
    if contains_ci(line, "err_assertion") {
        return true;
    }
    // AssertionError\b (case-insensitive, note no leading \b in Python regex)
    let lower = line.to_ascii_lowercase();
    let lb = lower.as_bytes();
    for i in 0..lb.len() {
        if lb[i..].starts_with(b"assertionerror") && is_word_boundary_right(lb, i + 14) {
            return true;
        }
    }
    // assertion\s+`[^`]+`\s+failed
    for i in 0..lb.len() {
        if lb[i..].starts_with(b"assertion") {
            let p = skip_ws(lb, i + 9);
            if p > i + 9 && p < lb.len() && lb[p] == b'`' {
                if let Some(rel) = lb[p + 1..].iter().position(|&c| c == b'`') {
                    if rel > 0 {
                        let q = skip_ws(lb, p + 1 + rel + 1);
                        if q > p + 1 + rel + 1 && lb[q..].starts_with(b"failed") {
                            return true;
                        }
                    }
                }
            }
        }
    }
    // \bexpected\b.+\b(?:got|to be|to equal|found)\b
    if let Some(eidx) = find_word_ci(&lower, "expected") {
        let after = eidx + 8;
        if let Some(ch) = lower[after..].chars().next() {
            let tail = &lower[after + ch.len_utf8()..];
            if find_word_ci(tail, "got").is_some()
                || find_word_ci(tail, "to be").is_some()
                || find_word_ci(tail, "to equal").is_some()
                || find_word_ci(tail, "found").is_some()
            {
                return true;
            }
        }
    }
    false
}

fn is_high_err(s: &str) -> bool {
    let b = s.as_bytes();
    // ^(?:ERROR|FAIL|FAILED|FATAL|PANIC|CRITICAL)\b[:\s]
    for kw in ["ERROR", "FAIL", "FAILED", "FATAL", "PANIC", "CRITICAL"] {
        if let Some(rest) = s.strip_prefix(kw) {
            if let Some(ch) = rest.chars().next() {
                if ch == ':' || ch.is_whitespace() {
                    return true;
                }
            }
        }
    }
    // ^(?:FAIL\s+\S|---\s+FAIL:|●\s+\S|✖\s+|✗\s+|×\s+|not ok\b)
    if let Some(rest) = s.strip_prefix("---") {
        let rb = rest.as_bytes();
        let p = skip_ws(rb, 0);
        if p > 0 && rb[p..].starts_with(b"FAIL:") {
            return true;
        }
    }
    for sym in ["●", "✖", "✗", "×"] {
        if let Some(rest) = s.strip_prefix(sym) {
            if rest.chars().next().map_or(false, |c| c.is_whitespace()) {
                if sym == "●" {
                    if !rest.trim_start().is_empty() {
                        return true;
                    }
                } else {
                    return true;
                }
            }
        }
    }
    if s.starts_with("not ok") && is_word_boundary_right(b, 6) {
        return true;
    }
    // Specific *Error\b classes
    const ERR_CLASSES: &[&str] = &[
        "AssertionError",
        "TypeError",
        "ReferenceError",
        "SyntaxError",
        "ValueError",
        "KeyError",
        "RuntimeError",
        "ImportError",
        "ModuleNotFoundError",
        "ZeroDivisionError",
        "AttributeError",
        "NameError",
        "IndexError",
        "OSError",
        "IOError",
        "TimeoutError",
        "PermissionError",
        "ConnectionError",
    ];
    for &ec in ERR_CLASSES {
        let mut start = 0;
        while let Some(pos) = s[start..].find(ec) {
            let end = start + pos + ec.len();
            if is_word_boundary_right(b, end) {
                return true;
            }
            start += pos + 1;
        }
    }
    // \bException\b | \bpanicked at\b | \bTraceback (most recent call last):
    for (needle, right_wb) in [
        ("Exception", true),
        ("panicked at", true),
        ("Traceback (most recent call last):", false),
        ("FATAL:", false),
    ] {
        let mut start = 0;
        while let Some(pos) = s[start..].find(needle) {
            let idx = start + pos;
            if is_word_boundary_left(b, idx)
                && (!right_wb || is_word_boundary_right(b, idx + needle.len()))
            {
                return true;
            }
            start = idx + 1;
        }
    }
    if is_ts_rust_err(s) {
        return true;
    }
    // \berror:\s+\S
    let mut start = 0;
    while let Some(pos) = s[start..].find("error:") {
        let idx = start + pos;
        if is_word_boundary_left(b, idx) {
            let after = idx + 6;
            let ws = skip_ws(b, after);
            if ws > after && ws < b.len() {
                return true;
            }
        }
        start = idx + 1;
    }
    false
}

fn is_err_kw(line: &str) -> bool {
    if line.contains('✖') || line.contains('✗') || line.contains('×') {
        return true;
    }
    let lower = line.to_ascii_lowercase();
    if lower.contains("traceback") {
        return true;
    }
    for kw in [
        "error",
        "fail",
        "failed",
        "failure",
        "exception",
        "assert",
        "assertionerror",
        "panic",
    ] {
        if find_word_ci(&lower, kw).is_some() {
            return true;
        }
    }
    false
}

fn is_warn_pat(line: &str) -> bool {
    let lower = line.to_ascii_lowercase();
    for sub in [
        "deprecationwarning",
        "resourcewarning",
        "userwarning",
        "pendingdeprecationwarning",
    ] {
        if lower.contains(sub) {
            return true;
        }
    }
    if find_word_ci(&lower, "warning").is_some() {
        return true;
    }
    let lb = lower.as_bytes();
    let mut start = 0;
    while let Some(pos) = lower[start..].find("warn:") {
        let idx = start + pos;
        if is_word_boundary_left(lb, idx) {
            return true;
        }
        start = idx + 1;
    }
    false
}

fn is_loc(line: &str) -> bool {
    // (?:^|[\s(\[\u2500])[\w@./+-]+\.[A-Za-z0-9]{1,6}(?::\d+(?::\d+)?|\(\d+,\d+\))(?=$|[\s)\],:;])
    let b = line.as_bytes();
    let is_path_char = |c: u8| {
        c.is_ascii_alphanumeric() || matches!(c, b'_' | b'@' | b'.' | b'/' | b'+' | b'-')
    };
    let is_right_delim = |c: u8| c.is_ascii_whitespace() || matches!(c, b')' | b']' | b',' | b':' | b';');
    let is_left_ok = |idx: usize| -> bool {
        if idx == 0 {
            return true;
        }
        let prev = b[idx - 1];
        if prev.is_ascii_whitespace() || prev == b'(' || prev == b'[' {
            return true;
        }
        // Check UTF-8 encoding of U+2500 ('─' = E2 94 80) or Unicode whitespace before idx.
        if idx >= 3 && &b[idx - 3..idx] == "\u{2500}".as_bytes() {
            return true;
        }
        line[..idx]
            .chars()
            .next_back()
            .map_or(false, |c| c.is_whitespace() || c == '\u{2500}')
    };

    for i in 0..b.len() {
        let sep = b[i];
        if sep != b':' && sep != b'(' {
            continue;
        }
        // Parse right side (:d+(:d+)? or (d+,d+))
        let end = if sep == b':' {
            let Some((_, e1)) = parse_uint_at(b, i + 1) else {
                continue;
            };
            if e1 < b.len() && b[e1] == b':' {
                parse_uint_at(b, e1 + 1).map_or(e1, |(_, e2)| e2)
            } else {
                e1
            }
        } else {
            let Some((_, e1)) = parse_uint_at(b, i + 1) else {
                continue;
            };
            if e1 >= b.len() || b[e1] != b',' {
                continue;
            }
            let Some((_, e2)) = parse_uint_at(b, e1 + 1) else {
                continue;
            };
            if e2 >= b.len() || b[e2] != b')' {
                continue;
            }
            e2 + 1
        };
        if end < b.len() && !is_right_delim(b[end]) {
            continue;
        }
        // Walk left over extension [A-Za-z0-9]{1,6}
        let mut dot = i;
        while dot > 0 && b[dot - 1].is_ascii_alphanumeric() && (i - (dot - 1)) <= 6 {
            dot -= 1;
        }
        let ext_len = i - dot;
        if ext_len == 0 || ext_len > 6 || dot == 0 || b[dot - 1] != b'.' {
            continue;
        }
        // Walk left over path [\w@./+-]+ before '.'
        let mut pstart = dot - 1;
        while pstart > 0 && is_path_char(b[pstart - 1]) {
            pstart -= 1;
        }
        if pstart == dot - 1 {
            continue;
        }
        if is_left_ok(pstart) {
            return true;
        }
    }
    false
}

fn is_tb_block_start(s: &str) -> bool {
    if s.starts_with("Traceback (most recent call last):") {
        return true;
    }
    let b = s.as_bytes();
    // ^={3,}\s*(?:FAIL|ERROR):
    if b.starts_with(b"===") {
        let mut p = 3;
        while p < b.len() && b[p] == b'=' {
            p += 1;
        }
        let q = skip_ws(b, p);
        if b[q..].starts_with(b"FAIL:") || b[q..].starts_with(b"ERROR:") {
            return true;
        }
    }
    // ^thread\s+'[^']+'\s+panicked at
    if let Some(rest) = s.strip_prefix("thread") {
        let rb = rest.as_bytes();
        let p = skip_ws(rb, 0);
        if p > 0 && p < rb.len() && rb[p] == b'\'' {
            if let Some(rel) = rb[p + 1..].iter().position(|&c| c == b'\'') {
                if rel > 0 {
                    let q = skip_ws(rb, p + 1 + rel + 1);
                    if q > p + 1 + rel + 1 && rb[q..].starts_with(b"panicked at") {
                        return true;
                    }
                }
            }
        }
    }
    // ^error\[E\d+\]:
    if let Some(rest) = s.strip_prefix("error[E") {
        let rb = rest.as_bytes();
        if let Some((_, end)) = parse_uint_at(rb, 0) {
            if rb[end..].starts_with(b"]:") {
                return true;
            }
        }
    }
    false
}

fn is_block_start(s: &str) -> bool {
    if is_tb_block_start(s) {
        return true;
    }
    let b = s.as_bytes();
    // ^={3,}\s*(?:FAIL|ERROR)\b  OR  ^={3,}\s*FAILURES\s*={3,}
    if b.starts_with(b"===") {
        let mut p = 3;
        while p < b.len() && b[p] == b'=' {
            p += 1;
        }
        let q = skip_ws(b, p);
        if (b[q..].starts_with(b"FAIL") && is_word_boundary_right(b, q + 4))
            || (b[q..].starts_with(b"ERROR") && is_word_boundary_right(b, q + 5))
        {
            return true;
        }
        if b[q..].starts_with(b"FAILURES") {
            let r = skip_ws(b, q + 8);
            if b[r..].starts_with(b"===") {
                return true;
            }
        }
    }
    // ^_{3,}\s+\S+.*_{3,}$
    if b.starts_with(b"___") && b.ends_with(b"___") {
        let mut p = 3;
        while p < b.len() && b[p] == b'_' {
            p += 1;
        }
        let q = skip_ws(b, p);
        if q > p && q < b.len() {
            return true;
        }
    }
    // ^(?:FAIL|ERROR|FATAL|PANIC):
    for kw in ["FAIL:", "ERROR:", "FATAL:", "PANIC:", "error:"] {
        if s.starts_with(kw) {
            return true;
        }
    }
    // ^FAIL\s+\S
    if let Some(rest) = s.strip_prefix("FAIL") {
        let rb = rest.as_bytes();
        let p = skip_ws(rb, 0);
        if p > 0 && p < rb.len() {
            return true;
        }
    }
    // ^---\s+FAIL:
    if let Some(rest) = s.strip_prefix("---") {
        let rb = rest.as_bytes();
        let p = skip_ws(rb, 0);
        if p > 0 && rb[p..].starts_with(b"FAIL:") {
            return true;
        }
    }
    // ^✖\s+\S  |  ^●\s+\S  |  ^×\s+\S
    for sym in ["✖", "●", "×"] {
        if let Some(rest) = s.strip_prefix(sym) {
            if rest.chars().next().map_or(false, |c| c.is_whitespace())
                && !rest.trim_start().is_empty()
            {
                return true;
            }
        }
    }
    // ^not ok\b
    s.starts_with("not ok") && is_word_boundary_right(b, 6)
}

fn is_block_stop(s: &str) -> bool {
    let b = s.as_bytes();
    // ^-{10,}$
    if b.len() >= 10 && b.iter().all(|&c| c == b'-') {
        return true;
    }
    // ^={3,}\s*(?:short test summary|warnings summary|\d+\s+failed)\b
    if b.starts_with(b"===") {
        let mut p = 3;
        while p < b.len() && b[p] == b'=' {
            p += 1;
        }
        let q = skip_ws(b, p);
        if (b[q..].starts_with(b"short test summary") && is_word_boundary_right(b, q + 18))
            || (b[q..].starts_with(b"warnings summary") && is_word_boundary_right(b, q + 16))
        {
            return true;
        }
        if let Some((_, a)) = parse_uint_at(b, q) {
            let r = skip_ws(b, a);
            if r > a && b[r..].starts_with(b"failed") && is_word_boundary_right(b, r + 6) {
                return true;
            }
        }
    }
    // ^Ran\s+\d+\s+tests?\b
    if let Some(rest) = s.strip_prefix("Ran") {
        let rb = rest.as_bytes();
        let p = skip_ws(rb, 0);
        if p > 0 {
            if let Some((_, a)) = parse_uint_at(rb, p) {
                let q = skip_ws(rb, a);
                if q > a
                    && ((rb[q..].starts_with(b"tests") && is_word_boundary_right(rb, q + 5))
                        || (rb[q..].starts_with(b"test") && is_word_boundary_right(rb, q + 4)))
                {
                    return true;
                }
            }
        }
    }
    // ^Test Files\s+ | ^Test Suites:\s+ | ^test result:\s+
    for pref in ["Test Files", "Test Suites:", "test result:"] {
        if let Some(rest) = s.strip_prefix(pref) {
            if rest.chars().next().map_or(false, |c| c.is_whitespace()) {
                return true;
            }
        }
    }
    false
}

// ============================================================================
// Streaming Log Analysis (Fast pass-only scanner + Full failure analyzer)
// ============================================================================
struct Analysis {
    total_lines: usize,
    tail: Vec<String>,
    last_tb_block: Vec<String>,
    last_block: Vec<String>,
    high_errors: Vec<String>,
    err_lines: Vec<String>,
    loc_lines: Vec<String>,
    warnings: Vec<String>,
    boilerplate: Vec<String>,
    zero_tests: bool,
    all_skipped: bool,
}

fn fast_count_lines(log_path: &Path) -> io::Result<usize> {
    let f = File::open(log_path)?;
    if f.metadata().map(|m| m.len() == 0).unwrap_or(false) {
        return Ok(0);
    }
    let mut r = BoundedLineReader::new(BufReader::with_capacity(65536, f), MAX_LINE_BYTES);
    let mut total = 0usize;
    while r.next_raw_line()? {
        total += 1;
    }
    Ok(total)
}

/// Fast streaming pass for rc == 0 (when allow_empty == false):
/// Counts lines and evaluates only empty/skipped detectors (zero failure-bucket allocations).
fn fast_pass_scan(log_path: &Path) -> io::Result<(usize, bool, bool)> {
    let f = File::open(log_path)?;
    if f.metadata().map(|m| m.len() == 0).unwrap_or(false) {
        return Ok((0, false, false));
    }
    let mut r = BoundedLineReader::new(BufReader::with_capacity(65536, f), MAX_LINE_BYTES);
    let mut det = EmptyDetector::default();
    let mut total = 0usize;
    let mut inert_line: Option<String> = None;

    while r.next_raw_line()? {
        total += 1;
        let cleaned = clean_line(&r.buf);
        let line = trunc_chars(&cleaned, MAX_STORED_CHARS);
        if inert_line.as_deref() == Some(line) {
            continue;
        }
        inert_line = None;
        let before = det.state_tuple();
        let s = line.trim();
        det.feed(line, s);
        if !s.is_empty() && det.state_tuple() == before {
            inert_line = Some(line.to_string());
        }
    }
    let (zero_tests, all_skipped) = det.finish();
    Ok((total, zero_tests, all_skipped))
}

fn dedup_bucket_add(
    first: &mut Vec<String>,
    recent: &mut VecDeque<String>,
    seen_first: &mut HashSet<String>,
    line: &str,
    first_cap: usize,
    recent_cap: usize,
) {
    if first.len() < first_cap {
        if !seen_first.contains(line) {
            let owned = line.to_string();
            seen_first.insert(owned.clone());
            first.push(owned);
        }
    } else if !seen_first.contains(line) && recent.back().map(String::as_str) != Some(line) {
        if recent.len() == recent_cap {
            recent.pop_front();
        }
        recent.push_back(line.to_string());
    }
}

fn stream_analyze(log_path: &Path, tail: usize, maxloc: usize) -> io::Result<Analysis> {
    let f = File::open(log_path)?;
    let mut r = BoundedLineReader::new(BufReader::with_capacity(65536, f), MAX_LINE_BYTES);
    let max_warn = 5usize;
    let mut total_lines = 0usize;
    let mut tail_buf: VecDeque<String> = VecDeque::with_capacity(tail);
    let first_high_cap = 6.max(maxloc / 2);
    let first_err_cap = 4.max(maxloc / 3);
    let recent_cap = maxloc.max(8);

    let mut high_first = Vec::new();
    let mut high_first_seen = HashSet::new();
    let mut high_recent: VecDeque<String> = VecDeque::with_capacity(recent_cap);

    let mut err_first = Vec::new();
    let mut err_first_seen = HashSet::new();
    let mut err_recent: VecDeque<String> = VecDeque::with_capacity(recent_cap);

    let mut loc_recent: VecDeque<String> = VecDeque::with_capacity(recent_cap);
    let mut warnings = Vec::new();
    let mut warnings_seen = HashSet::new();
    let mut boilerplate: VecDeque<String> = VecDeque::with_capacity(4);

    let block_cap = maxloc.max(16);
    let mut last_block: Vec<String> = Vec::new();
    let mut last_tb_block: Vec<String> = Vec::new();
    let mut cur_block: Vec<String> = Vec::new();
    let mut cur_is_tb = false;
    let mut in_block = false;
    let mut blank_run = 0usize;

    let mut det = EmptyDetector::default();
    let mut inert_line: Option<String> = None;

    let close_block = |in_block: &mut bool,
                       last_block: &mut Vec<String>,
                       last_tb_block: &mut Vec<String>,
                       cur_block: &mut Vec<String>,
                       cur_is_tb: &mut bool,
                       blank_run: &mut usize| {
        if !cur_block.is_empty() {
            *last_block = cur_block.clone();
            if *cur_is_tb {
                *last_tb_block = cur_block.clone();
            }
        }
        cur_block.clear();
        *cur_is_tb = false;
        *in_block = false;
        *blank_run = 0;
    };

    while r.next_raw_line()? {
        total_lines += 1;
        let cleaned = clean_line(&r.buf);
        let line = trunc_chars(&cleaned, MAX_STORED_CHARS);
        if tail > 0 {
            if tail_buf.len() == tail {
                tail_buf.pop_front();
            }
            tail_buf.push_back(line.to_string());
        }
        if inert_line.as_deref() == Some(line) {
            continue;
        }
        inert_line = None;
        let before = det.state_tuple();
        let s = line.trim();

        det.feed(line, s);

        let is_boiler = is_boilerplate(s);
        let is_pnoise = is_pass_noise(s);
        let py_tb = is_py_tb(line);
        let assert_d = is_assert_diff(line);
        let is_high = is_high_err(s) || assert_d || py_tb || is_ts_rust_err(line);
        let blk_start = is_block_start(s);
        let is_warn = is_warn_pat(line) && !py_tb && !blk_start && !is_high;

        if !is_boiler && !is_warn && blk_start {
            close_block(
                &mut in_block,
                &mut last_block,
                &mut last_tb_block,
                &mut cur_block,
                &mut cur_is_tb,
                &mut blank_run,
            );
            cur_block.push(line.to_string());
            cur_is_tb = is_tb_block_start(s);
            in_block = true;
            blank_run = 0;
        } else if in_block {
            if is_boiler || is_pnoise || is_block_stop(s) {
                close_block(
                    &mut in_block,
                    &mut last_block,
                    &mut last_tb_block,
                    &mut cur_block,
                    &mut cur_is_tb,
                    &mut blank_run,
                );
            } else if s.is_empty() {
                blank_run += 1;
                if blank_run >= 2 {
                    close_block(
                        &mut in_block,
                        &mut last_block,
                        &mut last_tb_block,
                        &mut cur_block,
                        &mut cur_is_tb,
                        &mut blank_run,
                    );
                }
            } else {
                blank_run = 0;
                if cur_block.len() < block_cap {
                    cur_block.push(line.to_string());
                    if py_tb || assert_d {
                        cur_is_tb = true;
                    }
                } else {
                    close_block(
                        &mut in_block,
                        &mut last_block,
                        &mut last_tb_block,
                        &mut cur_block,
                        &mut cur_is_tb,
                        &mut blank_run,
                    );
                }
            }
        }

        if s.is_empty() {
            continue;
        }
        if is_boiler {
            if boilerplate.back().map(String::as_str) != Some(line) {
                if boilerplate.len() == 4 {
                    boilerplate.pop_front();
                }
                boilerplate.push_back(line.to_string());
            }
        } else if is_warn {
            if warnings.len() < max_warn && !warnings_seen.contains(line) {
                let owned = line.to_string();
                warnings_seen.insert(owned.clone());
                warnings.push(owned);
            }
        } else if is_high {
            dedup_bucket_add(
                &mut high_first,
                &mut high_recent,
                &mut high_first_seen,
                line,
                first_high_cap,
                recent_cap,
            );
        } else if !is_pnoise && is_err_kw(line) {
            dedup_bucket_add(
                &mut err_first,
                &mut err_recent,
                &mut err_first_seen,
                line,
                first_err_cap,
                recent_cap,
            );
        } else if !is_pnoise && is_loc(line) {
            if loc_recent.back().map(String::as_str) != Some(line) {
                if loc_recent.len() == recent_cap {
                    loc_recent.pop_front();
                }
                loc_recent.push_back(line.to_string());
            }
        } else if !in_block && before == det.state_tuple() {
            inert_line = Some(line.to_string());
        }
    }

    close_block(
        &mut in_block,
        &mut last_block,
        &mut last_tb_block,
        &mut cur_block,
        &mut cur_is_tb,
        &mut blank_run,
    );
    let (zero_tests, all_skipped) = det.finish();
    high_first.extend(high_recent);
    err_first.extend(err_recent);
    Ok(Analysis {
        total_lines,
        tail: tail_buf.into_iter().collect(),
        last_tb_block,
        last_block,
        high_errors: high_first,
        err_lines: err_first,
        loc_lines: loc_recent.into_iter().collect(),
        warnings,
        boilerplate: boilerplate.into_iter().collect(),
        zero_tests,
        all_skipped,
    })
}

fn select_failure_lines(info: &Analysis, maxloc: usize) -> Vec<String> {
    fn add_lines(
        selected: &mut Vec<String>,
        seen: &mut HashSet<String>,
        lines: &[String],
        cap: Option<usize>,
    ) {
        let mut added = 0usize;
        for ln in lines {
            if let Some(c) = cap {
                if added >= c {
                    break;
                }
            }
            if seen.insert(ln.clone()) {
                selected.push(ln.clone());
                added += 1;
            }
        }
    }

    let mut selected = Vec::new();
    let mut seen = HashSet::new();

    add_lines(&mut selected, &mut seen, &info.last_tb_block, Some(maxloc));
    for bucket in [
        &info.last_block,
        &info.high_errors,
        &info.err_lines,
        &info.loc_lines,
    ] {
        let rem = maxloc.saturating_sub(selected.len());
        add_lines(&mut selected, &mut seen, bucket, Some(rem));
    }
    add_lines(&mut selected, &mut seen, &info.warnings, Some(5));
    add_lines(&mut selected, &mut seen, &info.tail, None);
    if selected.is_empty() {
        add_lines(&mut selected, &mut seen, &info.boilerplate, Some(4));
    }
    selected
}

// ============================================================================
// Queue, Duration Tracking, Pruning, Mac Turn
// ============================================================================
fn state_root() -> PathBuf {
    if let Some(ov) = env_nonempty("SISO_RUN_STATE_DIR").or_else(|| env_nonempty("SISO_RUN_CACHE_DIR"))
    {
        return PathBuf::from(ov);
    }
    home_dir().join(".local/state/siso/run-v2")
}

fn slots_dir() -> PathBuf {
    if let Some(ov) = env_nonempty("SISO_RUN_STATE_DIR").or_else(|| env_nonempty("SISO_RUN_CACHE_DIR"))
    {
        return PathBuf::from(ov).join("slots");
    }
    home_dir().join(".local/state/siso/room-v1/burst-slots")
}

fn default_slots() -> usize {
    if let Some(raw) = env_nonempty("SISO_RUN_SLOTS") {
        if let Ok(n) = raw.parse::<isize>() {
            return n.max(1) as usize;
        }
    }
    let ram_gb = posix::total_ram_gb();
    if ram_gb <= 20 {
        2
    } else {
        ((ram_gb / 8) as usize).clamp(2, 4)
    }
}

fn burst_wait() -> f64 {
    let raw = env_nonempty("SISO_QUIET_PASS_BURST_WAIT")
        .or_else(|| env_nonempty("SISO_RUN_MAX_WAIT"))
        .unwrap_or_else(|| "180".to_string());
    raw.parse::<f64>()
        .ok()
        .filter(|v| v.is_finite())
        .map(|v| v.max(0.0))
        .unwrap_or(180.0)
}

fn repo_root(cwd: &Path) -> PathBuf {
    let real = fs::canonicalize(cwd).unwrap_or_else(|_| cwd.to_path_buf());
    for p in real.ancestors() {
        if p.join(".git").exists() {
            return p.to_path_buf();
        }
    }
    real
}

fn dur_key(cmd: &[String], cwd: &Path) -> String {
    let root = repo_root(cwd);
    let mut sig = String::with_capacity(128);
    sig.push('[');
    json_escape_into(&mut sig, &root.to_string_lossy());
    sig.push_str(",[");
    for (idx, arg) in cmd.iter().take(6).enumerate() {
        if idx > 0 {
            sig.push(',');
        }
        json_escape_into(&mut sig, arg);
    }
    sig.push_str("]]");
    sha256_hex_16(sig.as_bytes())
}

#[derive(Clone, Debug, PartialEq)]
struct DurEntry {
    durs: Vec<f64>,
    ts: f64,
}

fn load_durations_unlocked(path: &Path) -> BTreeMap<String, DurEntry> {
    let Ok(text) = fs::read_to_string(path) else {
        return BTreeMap::new();
    };
    let Some(JVal::Obj(entries)) = parse_json(&text) else {
        return BTreeMap::new();
    };
    let mut out = BTreeMap::new();
    for (k, v) in entries {
        let JVal::Obj(fields) = v else { continue };
        let mut ts = None;
        let mut durs = None;
        for (fk, fv) in fields {
            if fk == "ts" {
                if let JVal::Num(n) = fv {
                    if n.is_finite() {
                        ts = Some(n);
                    }
                }
            } else if fk == "durs" {
                if let JVal::Arr(arr) = fv {
                    let mut ds = Vec::new();
                    for item in arr {
                        if let JVal::Num(n) = item {
                            if n.is_finite() && n >= 0.0 {
                                ds.push(n);
                            }
                        }
                    }
                    durs = Some(ds);
                }
            }
        }
        if let (Some(ts), Some(durs)) = (ts, durs) {
            out.insert(k, DurEntry { durs, ts });
        }
    }
    out
}

fn serialize_durations(data: &BTreeMap<String, DurEntry>) -> String {
    let mut out = String::with_capacity(data.len() * 48 + 2);
    out.push('{');
    for (idx, (k, v)) in data.iter().enumerate() {
        if idx > 0 {
            out.push(',');
        }
        json_escape_into(&mut out, k);
        out.push_str(":{\"durs\":[");
        for (di, d) in v.durs.iter().enumerate() {
            if di > 0 {
                out.push(',');
            }
            out.push_str(&format!("{d}"));
        }
        out.push_str("],\"ts\":");
        out.push_str(&format!("{}", v.ts));
        out.push('}');
    }
    out.push('}');
    out
}

fn prune_durations_map(
    data: BTreeMap<String, DurEntry>,
    now: f64,
) -> BTreeMap<String, DurEntry> {
    let max_age = env_f64("SISO_RUN_DUR_MAX_AGE_SEC", 14.0 * 86400.0);
    let max_entries = env_usize("SISO_RUN_DUR_MAX_ENTRIES", 500).max(1);
    let max_bytes = env_usize("SISO_RUN_DUR_MAX_BYTES", 256 * 1024).max(128);

    let mut fresh: Vec<(String, DurEntry)> = data
        .into_iter()
        .filter_map(|(k, mut v)| {
            if !v.ts.is_finite() || (now - v.ts) > max_age {
                return None;
            }
            v.durs.retain(|x| x.is_finite() && *x >= 0.0);
            if v.durs.len() > 5 {
                let start = v.durs.len() - 5;
                v.durs.drain(0..start);
            }
            if v.durs.is_empty() {
                None
            } else {
                Some((k, v))
            }
        })
        .collect();

    fresh.sort_by(|a, b| b.1.ts.total_cmp(&a.1.ts));
    fresh.truncate(max_entries);

    let mut out: BTreeMap<String, DurEntry> = fresh.into_iter().collect();
    while out.len() > 1 && serialize_durations(&out).len() > max_bytes {
        if let Some(oldest_k) = out
            .iter()
            .min_by(|a, b| a.1.ts.total_cmp(&b.1.ts))
            .map(|(k, _)| k.clone())
        {
            out.remove(&oldest_k);
        } else {
            break;
        }
    }
    out
}

fn expected_duration(state_dir: &Path, dkey: &str) -> Option<f64> {
    let data = load_durations_unlocked(&state_dir.join("durations.json"));
    let rec = data.get(dkey)?;
    let mut durs: Vec<f64> = rec
        .durs
        .iter()
        .copied()
        .filter(|x| x.is_finite() && *x >= 0.0)
        .collect();
    if durs.is_empty() {
        return None;
    }
    durs.sort_by(|a, b| a.total_cmp(b));
    let mid = durs.len() / 2;
    if durs.len() % 2 == 1 {
        Some(durs[mid])
    } else {
        Some((durs[mid - 1] + durs[mid]) / 2.0)
    }
}

fn update_durations<F>(state_dir: &Path, mutator: F)
where
    F: FnOnce(BTreeMap<String, DurEntry>, f64) -> Option<BTreeMap<String, DurEntry>>,
{
    if fs::create_dir_all(state_dir).is_err() {
        return;
    }
    let Ok(lock_f) = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .mode(0o600)
        .open(state_dir.join("durations.lock"))
    else {
        return;
    };
    if posix::flock_fd(lock_f.as_raw_fd(), posix::LOCK_EX).is_err() {
        return;
    }
    let dur_p = state_dir.join("durations.json");
    let data = load_durations_unlocked(&dur_p);
    if let Some(updated) = mutator(data, now_secs()) {
        let tmp = state_dir.join(format!(".durations.{}.{}.tmp", process::id(), rand_hex(3)));
        let json = serialize_durations(&updated);
        if fs::write(&tmp, json.as_bytes()).is_ok() {
            if fs::rename(&tmp, &dur_p).is_err() {
                let _ = fs::remove_file(&tmp);
            }
        } else {
            let _ = fs::remove_file(&tmp);
        }
    }
    let _ = posix::flock_fd(lock_f.as_raw_fd(), posix::LOCK_UN);
}

fn record_duration(state_dir: &Path, dkey: &str, secs: f64) {
    let key = dkey.to_string();
    update_durations(state_dir, |mut data, now| {
        let mut durs = data
            .get(&key)
            .map(|e| {
                let mut v: Vec<f64> = e
                    .durs
                    .iter()
                    .copied()
                    .filter(|x| x.is_finite() && *x >= 0.0)
                    .collect();
                if v.len() > 4 {
                    let s = v.len() - 4;
                    v.drain(0..s);
                }
                v
            })
            .unwrap_or_default();
        let rounded_secs = (secs.max(0.0) * 1000.0).round() / 1000.0;
        let rounded_now = (now * 10.0).round() / 10.0;
        durs.push(rounded_secs);
        data.insert(
            key,
            DurEntry {
                durs,
                ts: rounded_now,
            },
        );
        Some(prune_durations_map(data, now))
    });
}

fn needs_burst_slot(cmd: &[String]) -> bool {
    let Some(first) = cmd.first() else {
        return false;
    };
    let head = py_basename(first);
    let rest = &cmd[1..];
    if matches!(
        head,
        "pytest"
            | "py.test"
            | "vitest"
            | "jest"
            | "tsc"
            | "tsgo"
            | "oxlint"
            | "eslint"
            | "cargo"
            | "go"
            | "playwright"
            | "turbo"
            | "next"
            | "vite"
    ) {
        return true;
    }
    if matches!(head, "node" | "tsx" | "bun") && rest.iter().any(|a| a == "--test") {
        return true;
    }
    if head.starts_with("python") && rest.iter().any(|a| a == "unittest" || a == "pytest") {
        return true;
    }
    if matches!(head, "npm" | "pnpm" | "yarn" | "bun") {
        return rest.iter().any(|r| {
            matches!(
                r.as_str(),
                "test" | "build" | "typecheck" | "verify" | "check" | "lint"
            ) || r.starts_with("check:")
                || r.starts_with("verify:")
                || r.starts_with("test:")
                || r.starts_with("lint:")
        });
    }
    false
}

/// Whether the job that started us holds this Mac's turn, which `<REPO>_MAC_TURN` names.
fn in_mac_turn() -> bool {
    env::vars_os().any(|(name, holder)| {
        name.as_encoded_bytes().ends_with(b"_MAC_TURN") && holder.to_str().is_some_and(turn_holder_alive)
    })
}

fn turn_holder_alive(holder: &str) -> bool {
    if holder == "1" {
        return true;
    }
    if holder.is_empty()
        || holder.len() > 10
        || !holder.bytes().all(|b| b.is_ascii_digit())
        || holder.starts_with('0')
    {
        return false;
    }
    let Ok(pid) = holder.parse::<i32>() else {
        return false;
    };
    posix::pid_alive(pid)
}

fn should_queue(cmd: &[String], state_dir: &Path, dkey: &str) -> bool {
    let mode = env::var("SISO_QUIET_PASS_BURST")
        .unwrap_or_else(|_| "auto".to_string())
        .to_ascii_lowercase();
    if matches!(mode.as_str(), "0" | "false" | "no" | "off") {
        return false;
    }
    if env::var("SISO_IN_BURST_SLOT").as_deref() == Ok("1")
        || env::var("SISO_IN_QUEUE_SLOT").as_deref() == Ok("1")
    {
        return false;
    }
    if in_mac_turn() {
        return false;
    }
    if matches!(mode.as_str(), "1" | "true" | "yes" | "force")
        || env::var("SISO_RUN_QUEUE_ALL").as_deref() == Ok("1")
    {
        return true;
    }
    match expected_duration(state_dir, dkey) {
        Some(est) => est >= env_f64("SISO_RUN_FAST_SEC", 10.0),
        None => needs_burst_slot(cmd),
    }
}

fn open_safe_slot_lock(path: &Path) -> Option<File> {
    let f = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .mode(0o600)
        .custom_flags(posix::O_NOFOLLOW | posix::O_NONBLOCK)
        .open(path)
        .ok()?;
    let meta = f.metadata().ok()?;
    if !meta.is_file() || meta.uid() != posix::uid() || meta.nlink() != 1 || meta.len() != 0 {
        return None;
    }
    if (meta.mode() & 0o077) != 0 {
        let _ = f.set_permissions(fs::Permissions::from_mode(0o600));
    }
    Some(f)
}

/// True while another repo's proof or show holds this Mac: somebody has a lock on its ~/.local/state/<repo>-mac.turn.
fn mac_turn_held() -> bool {
    if !cfg!(target_os = "macos") {
        return false;
    }
    let Ok(entries) = fs::read_dir(home_dir().join(".local/state")) else {
        return false;
    };
    entries.flatten().any(|entry| {
        entry.file_name().as_encoded_bytes().ends_with(b"-mac.turn")
            && posix::turn_file_locked(&entry.path())
    })
}

fn other_slot_busy(sdir: &Path, slots: usize, mine: usize) -> bool {
    for idx in 0..slots {
        if idx == mine {
            continue;
        }
        let Some(f) = open_safe_slot_lock(&sdir.join(format!("slot-{idx}.lock"))) else {
            continue;
        };
        if let Err(e) = posix::flock_fd(f.as_raw_fd(), posix::LOCK_SH | posix::LOCK_NB) {
            if posix::is_would_block(&e) {
                return true;
            }
        }
    }
    false
}

fn describe_busy_slots(meta_dir: &Path, slots: usize) -> String {
    let now = now_secs();
    let mut parts = Vec::new();
    if mac_turn_held() {
        parts.push("a proof or show has a turn".to_string());
    }
    for idx in 0..slots {
        let Ok(text) = fs::read_to_string(meta_dir.join(format!("slot-{idx}.meta"))) else {
            continue;
        };
        let Some(JVal::Obj(fields)) = parse_json(&text) else {
            continue;
        };
        let mut started = now;
        let mut cmd_str = "?".to_string();
        let mut pid_str = "?".to_string();
        for (k, v) in fields {
            match (k.as_str(), v) {
                ("started", JVal::Num(n)) if n.is_finite() => started = n,
                ("cmd", JVal::Str(s)) => cmd_str = trunc_chars(&s, 72).to_string(),
                ("pid", JVal::Num(n)) if n.is_finite() => pid_str = format!("{}", n as i64),
                ("pid", JVal::Str(s)) => pid_str = s,
                _ => {}
            }
        }
        let el = ((now - started).max(0.0)) as u64;
        parts.push(format!("slot-{idx}:{cmd_str} pid={pid_str} {el}s"));
    }
    if parts.is_empty() {
        format!("all {slots} slots busy")
    } else {
        parts.join(", ")
    }
}

fn has_live_ticket(qdir: &Path, before_name: Option<&str>) -> bool {
    let Ok(rd) = fs::read_dir(qdir) else {
        return false;
    };
    let mut entries: Vec<(String, PathBuf)> = rd
        .filter_map(|e| e.ok())
        .filter_map(|e| {
            let name = e.file_name().to_string_lossy().into_owned();
            if name.ends_with(".ticket") && before_name.map_or(true, |b| name.as_str() < b) {
                Some((name, e.path()))
            } else {
                None
            }
        })
        .collect();
    entries.sort_by(|a, b| a.0.cmp(&b.0));

    for (_, path) in entries {
        let Ok(f) = OpenOptions::new().read(true).write(true).open(&path) else {
            continue;
        };
        match posix::flock_fd(f.as_raw_fd(), posix::LOCK_EX | posix::LOCK_NB) {
            Ok(()) => {
                let _ = fs::remove_file(&path);
                let _ = posix::flock_fd(f.as_raw_fd(), posix::LOCK_UN);
            }
            Err(e) if posix::is_would_block(&e) => return true,
            Err(_) => continue,
        }
    }
    false
}

struct SlotGuard {
    file: File,
    meta_path: Option<PathBuf>,
}

impl Drop for SlotGuard {
    fn drop(&mut self) {
        if let Some(mp) = &self.meta_path {
            let _ = fs::remove_file(mp);
        }
        let _ = posix::flock_fd(self.file.as_raw_fd(), posix::LOCK_UN);
    }
}

fn acquire_queue_slot(cmd: &[String]) -> Option<SlotGuard> {
    let sdir = slots_dir();
    let stdir = state_root();
    let qdir = stdir.join("queue");
    let mdir = stdir.join("slot-meta");

    fs::DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(&sdir)
        .ok()?;
    if env_nonempty("SISO_RUN_STATE_DIR").is_none() && env_nonempty("SISO_RUN_CACHE_DIR").is_none() {
        let home_real = fs::canonicalize(home_dir()).unwrap_or_else(|_| home_dir());
        let want_real = home_real.join(".local/state/siso/room-v1/burst-slots");
        if fs::canonicalize(&sdir).ok().as_ref() != Some(&want_real) {
            return None;
        }
    }
    fs::create_dir_all(&qdir).ok()?;
    fs::create_dir_all(&mdir).ok()?;

    let slots = default_slots();
    let wait_limit = burst_wait();

    let try_any_slot = || -> (Option<SlotGuard>, bool) {
        let mut opened_any = false;
        for idx in 0..slots {
            let Some(f) = open_safe_slot_lock(&sdir.join(format!("slot-{idx}.lock"))) else {
                continue;
            };
            opened_any = true;
            match posix::flock_fd(f.as_raw_fd(), posix::LOCK_EX | posix::LOCK_NB) {
                Ok(()) => {
                    if mac_turn_held() && other_slot_busy(&sdir, slots, idx) {
                        drop(f);
                        break;
                    }
                    let mp = mdir.join(format!("slot-{idx}.meta"));
                    let tmp_m = mdir.join(format!(".slot-{idx}.{}.tmp", process::id()));
                    let short = if let Some(first) = cmd.first() {
                        let mut full = py_basename(first).to_string();
                        for a in &cmd[1..] {
                            full.push(' ');
                            full.push_str(a);
                        }
                        trunc_chars(&full, 80).to_string()
                    } else {
                        "?".to_string()
                    };
                    let mut meta_json = String::with_capacity(128);
                    meta_json.push_str(&format!("{{\"pid\":{},\"cmd\":", process::id()));
                    json_escape_into(&mut meta_json, &short);
                    meta_json.push_str(&format!(",\"started\":{}}}", now_secs()));
                    let meta_path = if fs::write(&tmp_m, meta_json.as_bytes()).is_ok()
                        && fs::rename(&tmp_m, &mp).is_ok()
                    {
                        Some(mp)
                    } else {
                        let _ = fs::remove_file(&tmp_m);
                        None
                    };
                    return (
                        Some(SlotGuard {
                            file: f,
                            meta_path,
                        }),
                        true,
                    );
                }
                Err(e) if posix::is_would_block(&e) => continue,
                Err(_) => continue,
            }
        }
        (None, opened_any)
    };

    if !has_live_ticket(&qdir, None) {
        let (slot, ok) = try_any_slot();
        if slot.is_some() || !ok {
            return slot;
        }
    }

    let tname = format!(
        "{:020}-{:08}-{}.ticket",
        now_nanos(),
        process::id(),
        rand_hex(3)
    );
    let tmp_t = qdir.join(format!(".{tname}.tmp"));
    let tfile = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .mode(0o600)
        .open(&tmp_t)
        .ok()?;
    if posix::flock_fd(tfile.as_raw_fd(), posix::LOCK_EX | posix::LOCK_NB).is_err() {
        let _ = fs::remove_file(&tmp_t);
        return None;
    }
    let tpath = qdir.join(&tname);
    if fs::rename(&tmp_t, &tpath).is_err() {
        let _ = fs::remove_file(&tmp_t);
        return None;
    }

    struct TicketCleanup {
        path: PathBuf,
        file: File,
    }
    impl Drop for TicketCleanup {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.path);
            let _ = posix::flock_fd(self.file.as_raw_fd(), posix::LOCK_UN);
        }
    }
    let _ticket_guard = TicketCleanup {
        path: tpath,
        file: tfile,
    };

    let mut announced = false;
    let deadline = Instant::now() + Duration::from_secs_f64(wait_limit);
    loop {
        if !has_live_ticket(&qdir, Some(&tname)) {
            let (slot, ok) = try_any_slot();
            if slot.is_some() || !ok {
                return slot;
            }
        }
        if !announced {
            announced = true;
            let _ = writeln!(
                io::stderr(),
                "quiet-pass: waiting for slot ({}; max-wait {}s)",
                describe_busy_slots(&mdir, slots),
                fmt_g(wait_limit)
            );
            let _ = io::stderr().flush();
        }
        if Instant::now() >= deadline {
            if announced {
                let _ = writeln!(
                    io::stderr(),
                    "quiet-pass: max-wait {}s reached, starting anyway",
                    fmt_g(wait_limit)
                );
                let _ = io::stderr().flush();
            }
            return None;
        }
        thread::sleep(Duration::from_millis(50));
    }
}

fn prune_state(state_dir: &Path) {
    let now = now_secs();
    let stamp = state_dir.join(".prune-stamp");
    if env::var("SISO_RUN_PRUNE_NOW").as_deref() != Ok("1") {
        if let Ok(meta) = fs::metadata(&stamp) {
            if let Ok(mtime) = meta.modified() {
                if let Ok(age) = SystemTime::now().duration_since(mtime) {
                    if age.as_secs_f64() < 60.0 {
                        return;
                    }
                }
            }
        }
    }
    if fs::create_dir_all(state_dir).is_err() {
        return;
    }
    let _ = fs::write(&stamp, format!("{}", now as u64));

    let ldir = state_dir.join("logs");
    if let Ok(rd) = fs::read_dir(&ldir) {
        let max_age = env_f64("SISO_RUN_LOG_MAX_AGE_SEC", 7.0 * 86400.0);
        let max_bytes = env_usize("SISO_RUN_LOG_MAX_BYTES", 50 * 1024 * 1024) as u64;
        let my_uid = posix::uid();
        let mut logs: Vec<(f64, u64, PathBuf)> = Vec::new();
        for entry in rd.flatten() {
            let name = entry.file_name();
            let ns = name.to_string_lossy();
            if !ns.starts_with("quiet-pass-") || !ns.ends_with(".log") {
                continue;
            }
            let p = entry.path();
            let Ok(st) = fs::metadata(&p) else { continue };
            if !st.is_file() || st.uid() != my_uid {
                continue;
            }
            let mt = st
                .modified()
                .ok()
                .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
                .map(|d| d.as_secs_f64())
                .unwrap_or(now);
            if (now - mt) > max_age {
                let _ = fs::remove_file(&p);
            } else {
                logs.push((mt, st.len(), p));
            }
        }
        logs.sort_by(|a, b| a.0.total_cmp(&b.0));
        let mut total: u64 = logs.iter().map(|(_, sz, _)| *sz).sum();
        for (_, sz, p) in logs {
            if total <= max_bytes {
                break;
            }
            if fs::remove_file(&p).is_ok() {
                total = total.saturating_sub(sz);
            }
        }
    }

    if state_dir.join("durations.json").is_file() {
        update_durations(state_dir, |data, ts| {
            let pruned = prune_durations_map(data.clone(), ts);
            if pruned != data {
                Some(pruned)
            } else {
                None
            }
        });
    }

    for sub in [
        state_dir.to_path_buf(),
        state_dir.join("queue"),
        state_dir.join("slot-meta"),
    ] {
        if let Ok(rd) = fs::read_dir(&sub) {
            for entry in rd.flatten() {
                let name = entry.file_name();
                if !name.to_string_lossy().ends_with(".tmp") {
                    continue;
                }
                let p = entry.path();
                if let Ok(st) = fs::metadata(&p) {
                    if let Ok(mt) = st.modified() {
                        if let Ok(age) = SystemTime::now().duration_since(mt) {
                            if age.as_secs_f64() > 300.0 {
                                let _ = fs::remove_file(&p);
                            }
                        }
                    }
                }
            }
        }
    }
}

// ============================================================================
// Temp log creation, cgroup OOM detection, child execution & watchdog
// ============================================================================
fn try_mkstemp(dir: &Path) -> Option<(PathBuf, File)> {
    fs::create_dir_all(dir).ok()?;
    if let Some(avail) = posix::avail_bytes(dir) {
        if avail < 65536 {
            return None;
        }
    }
    for _ in 0..32 {
        let p = dir.join(format!("quiet-pass-{}.log", rand_hex(4)));
        match OpenOptions::new()
            .create_new(true)
            .read(true)
            .write(true)
            .mode(0o600)
            .open(&p)
        {
            Ok(mut f) => {
                if f.write_all(b"\n").is_ok()
                    && f.set_len(0).is_ok()
                    && f.seek(SeekFrom::Start(0)).is_ok()
                {
                    return Some((p, f));
                }
                drop(f);
                let _ = fs::remove_file(&p);
                return None;
            }
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(_) => return None,
        }
    }
    None
}

fn make_log_file(state_dir: &Path, fmt: &str) -> Option<(PathBuf, File)> {
    if fmt == "siso-run" {
        if let Some(ldir) = env_nonempty("SISO_RUN_LOG_DIR") {
            if let Some(res) = try_mkstemp(Path::new(&ldir)) {
                return Some(res);
            }
        }
    }
    if let Some(res) = try_mkstemp(&state_dir.join("logs")) {
        return Some(res);
    }
    try_mkstemp(&env::temp_dir())
}

#[cfg(target_os = "linux")]
fn memory_kills() -> (u64, String) {
    let Ok(cg) = fs::read_to_string("/proc/self/cgroup") else {
        return (0, String::new());
    };
    let rel = cg.trim().strip_prefix("0::").unwrap_or(cg.trim());
    let group = PathBuf::from(format!("/sys/fs/cgroup{rel}"));
    let Some(name) = group.file_name().and_then(|n| n.to_str()) else {
        return (0, String::new());
    };
    if !name.starts_with("cmd-") {
        return (0, String::new());
    }
    let Ok(ev_text) = fs::read_to_string(group.join("memory.events")) else {
        return (0, String::new());
    };
    let mut oom_kills = None;
    for line in ev_text.lines() {
        let mut it = line.split_whitespace();
        if it.next() == Some("oom_kill") {
            if let Some(val) = it.next().and_then(|v| v.parse::<u64>().ok()) {
                oom_kills = Some(val);
            }
            break;
        }
    }
    let Some(kills) = oom_kills else {
        return (0, String::new());
    };
    let limit_note = fs::read_to_string(group.join("memory.max"))
        .ok()
        .and_then(|s| s.trim().parse::<u64>().ok())
        .map(|lim| {
            let gb = (lim as f64) / ((1u64 << 30) as f64);
            format!(" (one command may use {} GB here)", fmt_g3(gb))
        })
        .unwrap_or_default();
    (kills, limit_note)
}

#[cfg(not(target_os = "linux"))]
fn memory_kills() -> (u64, String) {
    (0, String::new())
}

fn terminate_group(pid: i32) {
    if posix::send_signal(-pid, posix::SIGTERM).is_err() {
        let _ = posix::send_signal(pid, posix::SIGTERM);
    }
    let deadline = Instant::now() + Duration::from_millis(500);
    while Instant::now() < deadline {
        match posix::waitpid_status(pid, true) {
            posix::WaitResult::Exited(_) | posix::WaitResult::Error => return,
            _ => thread::sleep(Duration::from_millis(5)),
        }
    }
    if posix::send_signal(-pid, posix::SIGKILL).is_err() {
        let _ = posix::send_signal(pid, posix::SIGKILL);
    }
    let kill_deadline = Instant::now() + Duration::from_secs(1);
    while Instant::now() < kill_deadline {
        match posix::waitpid_status(pid, true) {
            posix::WaitResult::Exited(_) | posix::WaitResult::Error => return,
            _ => thread::sleep(Duration::from_millis(5)),
        }
    }
}

fn note_to_log(log_f: &mut Option<File>, msg: &str) {
    if let Some(f) = log_f.as_mut() {
        if f.write_all(msg.as_bytes()).is_ok() {
            let _ = f.flush();
            return;
        }
    }
    let _ = writeln!(io::stderr(), "{}", msg.trim_end_matches('\n'));
}

struct ExecResult {
    rc: i32,
    timed_out: bool,
    secs: f64,
    terminated_by_parent_sigterm: bool,
}

fn exec_with_watchdog(
    cmd: &[String],
    mut log_f: Option<File>,
    in_slot: bool,
    timeout: Option<f64>,
    low_priority: bool,
    slot_fd: Option<RawFd>,
) -> ExecResult {
    let t0 = Instant::now();
    let kills_before = memory_kills().0;

    let mut command = Command::new(&cmd[0]);
    command.args(&cmd[1..]);
    command.stdin(Stdio::null());
    command.env("GIT_PAGER", "cat");
    command.env("PAGER", "cat");
    command.env("LESS", "-FRX");
    if in_slot {
        command.env("SISO_IN_BURST_SLOT", "1");
        command.env("SISO_IN_QUEUE_SLOT", "1");
    }

    if let Some(ref f) = log_f {
        if let (Ok(f1), Ok(f2)) = (f.try_clone(), f.try_clone()) {
            command.stdout(Stdio::from(f1));
            command.stderr(Stdio::from(f2));
        }
    }

    // SAFETY: `preexec_setup` only invokes async-signal-safe syscalls (`setsid`, `nice`, `prctl`).
    unsafe {
        command.pre_exec(move || {
            posix::preexec_setup(low_priority);
            Ok(())
        });
    }

    let child = match command.spawn() {
        Ok(c) => c,
        Err(e) => {
            let raw = e.raw_os_error();
            let (rc, msg) = if raw == Some(posix::ENOENT) || e.kind() == io::ErrorKind::NotFound {
                (127, format!("quiet-pass: command not found: {}\n", cmd[0]))
            } else if raw == Some(posix::EACCES)
                || raw == Some(posix::EISDIR)
                || e.kind() == io::ErrorKind::PermissionDenied
            {
                (126, format!("quiet-pass: not executable: {}\n", cmd[0]))
            } else {
                (127, format!("quiet-pass: failed to exec {}: {e}\n", cmd[0]))
            };
            note_to_log(&mut log_f, &msg);
            return ExecResult {
                rc,
                timed_out: false,
                secs: t0.elapsed().as_secs_f64(),
                terminated_by_parent_sigterm: false,
            };
        }
    };

    let child_pid = child.id() as i32;
    // Drop `Child` handle? Wait: `std::process::Child` does NOT kill on drop, we reap via `waitpid`.
    std::mem::forget(child);

    // Fast check: if child already finished before we fork watchdog, skip fork completely!
    let mut rc_opt: Option<i32> = None;
    let mut timed_out = false;
    let mut parent_sigterm = false;

    if let posix::WaitResult::Exited(st) = posix::waitpid_status(child_pid, true) {
        rc_opt = Some(posix::decode_wait_status(st));
    }

    let mut wd_pid: Option<i32> = None;
    let mut w_fd: RawFd = -1;

    if rc_opt.is_none() {
        if let Ok((r, w)) = posix::pipe_cloexec() {
            w_fd = w;
            wd_pid = posix::spawn_watchdog(
                r,
                w,
                child_pid,
                log_f.as_ref().map(|f| f.as_raw_fd()),
                slot_fd,
            );
            posix::close_fd(r);
        }

        GOT_SIGNAL.store(0, Ordering::SeqCst);
        posix::install_signal_handlers();

        match timeout {
            None => loop {
                match posix::waitpid_status(child_pid, false) {
                    posix::WaitResult::Exited(st) => {
                        rc_opt = Some(posix::decode_wait_status(st));
                        break;
                    }
                    posix::WaitResult::Interrupted => {
                        let sig = GOT_SIGNAL.load(Ordering::SeqCst);
                        if sig == posix::SIGTERM {
                            terminate_group(child_pid);
                            rc_opt = Some(143);
                            parent_sigterm = true;
                            break;
                        } else if sig == posix::SIGINT {
                            terminate_group(child_pid);
                            note_to_log(&mut log_f, "\nquiet-pass: interrupted\n");
                            rc_opt = Some(130);
                            break;
                        }
                    }
                    posix::WaitResult::Running => continue,
                    posix::WaitResult::Error => {
                        rc_opt = Some(1);
                        break;
                    }
                }
            },
            Some(limit_s) => {
                let deadline = Instant::now() + Duration::from_secs_f64(limit_s);
                let mut polls = 0u32;
                loop {
                    match posix::waitpid_status(child_pid, true) {
                        posix::WaitResult::Exited(st) => {
                            rc_opt = Some(posix::decode_wait_status(st));
                            break;
                        }
                        posix::WaitResult::Error => {
                            rc_opt = Some(1);
                            break;
                        }
                        posix::WaitResult::Interrupted | posix::WaitResult::Running => {}
                    }
                    let sig = GOT_SIGNAL.load(Ordering::SeqCst);
                    if sig == posix::SIGTERM {
                        terminate_group(child_pid);
                        rc_opt = Some(143);
                        parent_sigterm = true;
                        break;
                    } else if sig == posix::SIGINT {
                        terminate_group(child_pid);
                        note_to_log(&mut log_f, "\nquiet-pass: interrupted\n");
                        rc_opt = Some(130);
                        break;
                    }
                    let now = Instant::now();
                    if now >= deadline {
                        terminate_group(child_pid);
                        note_to_log(
                            &mut log_f,
                            &format!("\nquiet-pass: timed out after {}s\n", fmt_g(limit_s)),
                        );
                        rc_opt = Some(124);
                        timed_out = true;
                        break;
                    }
                    polls = polls.saturating_add(1);
                    let step = if polls <= 20 {
                        Duration::from_millis(1)
                    } else if polls <= 60 {
                        Duration::from_millis(5)
                    } else {
                        Duration::from_millis(10)
                    };
                    let rem = deadline.saturating_duration_since(now);
                    thread::sleep(step.min(rem));
                }
            }
        }

        posix::restore_default_signals();
    }

    // Signal watchdog OK and reap it cleanly.
    if w_fd >= 0 {
        posix::write_all_best_effort(w_fd, b"OK\n");
        posix::close_fd(w_fd);
    }
    if let Some(wp) = wd_pid {
        let wd_deadline = Instant::now() + Duration::from_secs(1);
        let mut reaped = false;
        let mut spins = 0u32;
        while Instant::now() < wd_deadline {
            match posix::waitpid_status(wp, true) {
                posix::WaitResult::Exited(_) | posix::WaitResult::Error => {
                    reaped = true;
                    break;
                }
                _ => {
                    spins = spins.saturating_add(1);
                    if spins <= 4 {
                        thread::yield_now();
                    } else if spins <= 24 {
                        thread::sleep(Duration::from_micros(50));
                    } else {
                        thread::sleep(Duration::from_millis(1));
                    }
                }
            }
        }
        if !reaped {
            let _ = posix::send_signal(wp, posix::SIGKILL);
            let _ = posix::waitpid_status(wp, false);
        }
    }

    let rc = rc_opt.unwrap_or(1);
    if !parent_sigterm && rc != 0 {
        let (kills, limit) = memory_kills();
        if kills > kills_before {
            note_to_log(
                &mut log_f,
                &format!(
                    "\nquiet-pass: ran out of memory{limit}; the kernel stopped {} process(es). \
                     Use fewer workers, or run it on the Mini or the worker: heavy -- <cmd>\n",
                    kills - kills_before
                ),
            );
        }
    }

    ExecResult {
        rc,
        timed_out,
        secs: t0.elapsed().as_secs_f64(),
        terminated_by_parent_sigterm: parent_sigterm,
    }
}

// ============================================================================
// Result emission
// ============================================================================
#[allow(clippy::too_many_arguments)]
fn emit_result(
    cmd: &[String],
    mut rc: i32,
    timed_out: bool,
    secs: f64,
    log: Option<&Path>,
    label: Option<&str>,
    tail: usize,
    maxloc: usize,
    keep: bool,
    allow_empty: bool,
    fmt: &str,
) -> i32 {
    let sig_detail = if rc < 0 {
        let sig_num = -rc;
        rc = 128 + sig_num;
        Some(format!("signal {}", posix::signal_name(sig_num)))
    } else if timed_out {
        Some("timeout".to_string())
    } else {
        None
    };

    let Some(log_path) = log else {
        return rc;
    };

    let shown_label = if let Some(lbl) = label.filter(|l| !l.is_empty()) {
        collapse_ws(lbl)
    } else if fmt == "siso-run" {
        let joined: String = cmd
            .iter()
            .take(4)
            .cloned()
            .collect::<Vec<_>>()
            .join(" ");
        let raw_lbl = collapse_ws(&joined);
        if raw_lbl.chars().count() > 120 {
            format!("{}...", trunc_chars(&raw_lbl, 120))
        } else if cmd.len() > 4 {
            format!("{raw_lbl} ...")
        } else {
            raw_lbl
        }
    } else {
        py_basename(&cmd[0]).to_string()
    };

    let log_str = log_path.to_string_lossy();
    let stdout = io::stdout();
    let mut out = io::BufWriter::new(stdout.lock());

    // Ultra-fast PASS path: avoid full failure-ranking allocations when rc == 0.
    if rc == 0 {
        if allow_empty {
            let Ok(nlines) = fast_count_lines(log_path) else {
                return 0;
            };
            if fmt == "siso-run" {
                let _ = writeln!(out, "PASS ({secs:.1}s, {nlines} lines) {shown_label} -> {log_str}");
            } else {
                let _ = writeln!(out, "PASS {shown_label} ({nlines} lines hidden, {secs:.1}s)");
                if keep {
                    let _ = writeln!(out, "log: {log_str}");
                }
            }
            if !keep {
                let _ = fs::remove_file(log_path);
            }
            return 0;
        }

        let Ok((nlines, zero_tests, all_skipped)) = fast_pass_scan(log_path) else {
            return 0;
        };
        if !zero_tests && !all_skipped {
            if fmt == "siso-run" {
                let _ = writeln!(out, "PASS ({secs:.1}s, {nlines} lines) {shown_label} -> {log_str}");
            } else {
                let _ = writeln!(out, "PASS {shown_label} ({nlines} lines hidden, {secs:.1}s)");
                if keep {
                    let _ = writeln!(out, "log: {log_str}");
                }
            }
            if !keep {
                let _ = fs::remove_file(log_path);
            }
            return 0;
        }

        // Fail-closed EMPTY / SKIPPED-ALL (exit 5): run full analyzer to surface lines.
        let Ok(info) = stream_analyze(log_path, tail, maxloc) else {
            return 5;
        };
        let (tag, why) = if info.zero_tests {
            ("EMPTY", "0 tests ran")
        } else if info.all_skipped {
            ("SKIPPED-ALL", "0 passed, all tests skipped")
        } else {
            ("EMPTY", "0 tests ran")
        };
        let _ = writeln!(out, "{tag} {shown_label} ({why}, exit 5, {secs:.1}s)");
        for ln in select_failure_lines(&info, maxloc).into_iter().take(maxloc) {
            let _ = writeln!(out, "{}", trunc_chars(ln.trim_end(), 240));
        }
        let _ = writeln!(out, "log: {log_str}");
        return 5;
    }

    // Failure path: full streaming root-cause analysis.
    let Ok(info) = stream_analyze(log_path, tail, maxloc) else {
        return rc;
    };
    let nlines = info.total_lines;
    let mut lines = select_failure_lines(&info, maxloc);
    if lines.is_empty() {
        if let Some(ref sd) = sig_detail {
            lines.push(format!("quiet-pass: process terminated ({sd}, exit {rc})"));
        }
    }
    let detail_str = sig_detail
        .as_deref()
        .map(|s| format!(", {s}"))
        .unwrap_or_default();

    if fmt == "siso-run" {
        let _ = writeln!(
            out,
            "FAIL exit={rc}{detail_str} ({secs:.1}s, {nlines} lines) {shown_label} -> {log_str}"
        );
        for ln in lines.into_iter().take(33) {
            let _ = writeln!(out, "  {}", trunc_chars(ln.trim_end(), 240));
        }
        return rc;
    }

    let _ = writeln!(out, "FAIL {shown_label} (exit {rc}{detail_str}, {secs:.1}s)");
    for ln in lines {
        let _ = writeln!(out, "{}", trunc_chars(ln.trim_end(), 240));
    }
    let _ = writeln!(out, "log: {log_str}");
    rc
}

// ============================================================================
// CLI Parsing & Self-Test
// ============================================================================
struct Cli {
    label: Option<String>,
    tail: usize,
    maxloc: usize,
    timeout: Option<f64>,
    keep: bool,
    allow_empty: bool,
    fmt: String,
    cmd: Vec<String>,
}

fn usage_str() -> &'static str {
    "Usage: quiet-pass [--label NAME] [--tail N] [--max N] [--timeout SEC] [--keep] [--allow-empty] [--format default|siso-run] -- <command...>"
}

fn parse_cli(args: &[OsString]) -> Result<Cli, (i32, String)> {
    let mut label = None;
    let mut tail: usize = 12;
    let mut maxloc: usize = 20;
    let mut timeout: Option<f64> = None;
    let mut keep = false;
    let mut allow_empty = false;
    let mut fmt = "default".to_string();
    let mut cmd: Vec<String> = Vec::new();

    let mut i = 0;
    while i < args.len() {
        let a = args[i].to_string_lossy();
        if a == "--" {
            cmd = args[i + 1..]
                .iter()
                .map(|x| x.to_string_lossy().into_owned())
                .collect();
            break;
        }
        if !a.starts_with('-') || a == "-" {
            cmd = args[i..]
                .iter()
                .map(|x| x.to_string_lossy().into_owned())
                .collect();
            break;
        }
        if a == "-h" || a == "--help" {
            return Err((0, format!("{}\n", usage_str())));
        }
        if a == "--version" {
            return Err((0, format!("quiet-pass {VERSION} (native)\n")));
        }
        if a == "--self-test" {
            return match run_self_test() {
                Ok(msg) => Err((0, msg)),
                Err(msg) => Err((1, msg)),
            };
        }
        if a == "--keep" {
            keep = true;
            i += 1;
            continue;
        }
        if a == "--allow-empty" {
            allow_empty = true;
            i += 1;
            continue;
        }
        let take_val = |flag: &str, inline: Option<&str>, idx: &mut usize| -> Result<String, (i32, String)> {
            if let Some(v) = inline {
                *idx += 1;
                Ok(v.to_string())
            } else if *idx + 1 < args.len() {
                let v = args[*idx + 1].to_string_lossy().into_owned();
                *idx += 2;
                Ok(v)
            } else {
                Err((2, format!("quiet-pass: error: argument {flag}: expected one argument\n")))
            }
        };

        let (flag, inline) = match a.split_once('=') {
            Some((f, v)) => (f, Some(v)),
            None => (a.as_ref(), None),
        };
        match flag {
            "--label" => {
                label = Some(take_val("--label", inline, &mut i)?);
            }
            "--tail" => {
                let raw = take_val("--tail", inline, &mut i)?;
                let n = raw.parse::<isize>().map_err(|_| {
                    (2, format!("quiet-pass: error: argument --tail: invalid int value: '{raw}'\n"))
                })?;
                tail = n.max(0) as usize;
            }
            "--max" => {
                let raw = take_val("--max", inline, &mut i)?;
                let n = raw.parse::<isize>().map_err(|_| {
                    (2, format!("quiet-pass: error: argument --max: invalid int value: '{raw}'\n"))
                })?;
                maxloc = n.max(0) as usize;
            }
            "--timeout" => {
                let raw = take_val("--timeout", inline, &mut i)?;
                let v = raw.parse::<f64>().map_err(|_| {
                    (2, format!("quiet-pass: error: argument --timeout: invalid float value: '{raw}'\n"))
                })?;
                timeout = Some(v);
            }
            "--format" => {
                let raw = take_val("--format", inline, &mut i)?;
                if raw != "default" && raw != "siso-run" {
                    return Err((
                        2,
                        format!(
                            "quiet-pass: error: argument --format: invalid choice: '{raw}' (choose from 'default', 'siso-run')\n"
                        ),
                    ));
                }
                fmt = raw;
            }
            other => {
                return Err((2, format!("quiet-pass: error: unrecognized arguments: {other}\n")));
            }
        }
    }

    if let Some(t) = timeout {
        if !t.is_finite() || t <= 0.0 {
            return Err((2, "quiet-pass: error: --timeout must be > 0\n".to_string()));
        }
    }
    if cmd.is_empty() {
        return Err((2, "quiet-pass: error: give a command after --\n".to_string()));
    }
    Ok(Cli {
        label,
        tail,
        maxloc,
        timeout,
        keep,
        allow_empty,
        fmt,
        cmd,
    })
}

fn run_self_test() -> Result<String, String> {
    // 1. SHA-256 FIPS 180-4 vectors
    if sha256_hex_16(b"") != "e3b0c44298fc1c14" {
        return Err("self-test failed: sha256('') mismatch\n".to_string());
    }
    if sha256_hex_16(b"abc") != "ba7816bf8f01cfea" {
        return Err("self-test failed: sha256('abc') mismatch\n".to_string());
    }
    // 2. Bounded line reader parity
    let raw = b"\nabc\nabcd\nabcde\nnext\nlast-long";
    let mut br = BoundedLineReader::new(io::Cursor::new(&raw[..]), 4);
    let mut got = Vec::new();
    while br.next_raw_line().map_err(|e| e.to_string())? {
        got.push(clean_line(&br.buf));
    }
    if got != vec!["", "abc", "abcd", "abcd", "next", "last"] {
        return Err(format!("self-test failed: bounded reader got {got:?}\n"));
    }
    // 3. Pipefail guard
    let guarded = guard_pipefail(vec!["bash".into(), "-c".into(), "false | cat".into()]);
    if guarded != vec!["bash", "-o", "pipefail", "-c", "false | cat"] {
        return Err(format!("self-test failed: pipefail guard got {guarded:?}\n"));
    }
    // 4. Empty & skipped-all detectors
    let mut d = EmptyDetector::default();
    d.feed("1..0", "1..0");
    if d.finish() != (true, false) {
        return Err("self-test failed: TAP 1..0 detection\n".to_string());
    }
    let mut d2 = EmptyDetector::default();
    d2.feed("=== 3 skipped in 0.01s ===", "=== 3 skipped in 0.01s ===");
    if d2.finish() != (false, true) {
        return Err("self-test failed: pytest skipped detection\n".to_string());
    }
    // 5. ANSI & CR & NUL cleaner
    let cleaned = clean_line(b"\xff\x00progress\r\x1b[31mERROR: boom\x1b[0m");
    if cleaned != "ERROR: boom" {
        return Err(format!("self-test failed: clean_line got {cleaned:?}\n"));
    }
    // 6. JSON round-trip
    let mut m = BTreeMap::new();
    m.insert(
        "k1".to_string(),
        DurEntry {
            durs: vec![0.123, 1.5],
            ts: 1700000000.5,
        },
    );
    let s = serialize_durations(&m);
    let parsed = parse_json(&s).ok_or_else(|| "self-test failed: json parse\n".to_string())?;
    if !matches!(parsed, JVal::Obj(_)) {
        return Err("self-test failed: json top-level not object\n".to_string());
    }
    Ok(format!("quiet-pass {VERSION} (native) self-test: OK\n"))
}

fn main() {
    let raw_args: Vec<OsString> = env::args_os().skip(1).collect();
    let cli = match parse_cli(&raw_args) {
        Ok(c) => c,
        Err((0, msg)) => {
            let _ = io::stdout().write_all(msg.as_bytes());
            process::exit(0);
        }
        Err((code, msg)) => {
            let _ = io::stderr().write_all(msg.as_bytes());
            process::exit(code);
        }
    };

    let cmd = guard_pipefail(cli.cmd);
    let mut allow_empty = cli.allow_empty;
    if !allow_empty {
        if let Ok(v) = env::var("QUIET_PASS_ALLOW_EMPTY") {
            if matches!(v.to_ascii_lowercase().as_str(), "1" | "true" | "yes") {
                allow_empty = true;
            }
        }
    }
    let mut timeout = cli.timeout;
    if timeout.is_none() {
        if let Some(raw) = env_nonempty("QUIET_PASS_TIMEOUT") {
            if let Ok(v) = raw.parse::<f64>() {
                if v.is_finite() && v > 0.0 {
                    timeout = Some(v);
                }
            }
        }
    }

    let state_dir = state_root();
    let log_pair = make_log_file(&state_dir, &cli.fmt);
    let (log_path, log_file) = match log_pair {
        Some((p, f)) => (Some(p), Some(f)),
        None => (None, None),
    };

    let cwd = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    let dkey = dur_key(&cmd, &cwd);
    let want_queue = should_queue(&cmd, &state_dir, &dkey);

    let exec_res = {
        let slot_guard = if want_queue {
            acquire_queue_slot(&cmd)
        } else {
            None
        };
        let in_slot = want_queue || slot_guard.is_some();
        let slot_fd = slot_guard.as_ref().map(|g| g.file.as_raw_fd());
        let low_prio =
            cfg!(target_os = "linux") && env::var("SISO_RUN_NO_NICE").as_deref() != Ok("1");

        let res = exec_with_watchdog(&cmd, log_file, in_slot, timeout, low_prio, slot_fd);
        if !res.terminated_by_parent_sigterm {
            record_duration(&state_dir, &dkey, res.secs);
        }
        res
    };

    if exec_res.terminated_by_parent_sigterm {
        process::exit(143);
    }

    prune_state(&state_dir);
    let code = emit_result(
        &cmd,
        exec_res.rc,
        exec_res.timed_out,
        exec_res.secs,
        log_path.as_deref(),
        cli.label.as_deref(),
        cli.tail,
        cli.maxloc,
        cli.keep,
        allow_empty,
        &cli.fmt,
    );
    process::exit(code);
}
