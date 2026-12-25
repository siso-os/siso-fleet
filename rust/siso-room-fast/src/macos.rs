//! macOS readings from the kernel. `ps` runs only when another account's memory decides the answer.
use crate::disk::Memory;
use crate::process::{is_provider, owners, parse_ps, short_name, Proc};
use crate::{Result, PROBE_ERROR};
use std::ffi::{c_int, c_void, CStr};
use std::mem::{size_of, zeroed};
use std::process::Command;
use std::ptr::null_mut;

const SHORT_INFO: c_int = 13; // PROC_PIDT_SHORTBSDINFO: any account's process, without its memory
const ZOMBIE: u32 = 5;
const ARG_MAX: usize = 1 << 20;
/// Reading some 800 processes is most of the work. More threads than this gained nothing on the M4.
const READERS: usize = 4;
/// Root helpers that agents run all the time. They hold a few MiB, which we cannot read and count as zero.
const SMALL_ROOT_HELPERS: [&str; 5] = ["ps", "sudo", "su", "login", "top"];

#[repr(C)]
struct ShortInfo {
    pid: u32,
    ppid: u32,
    pgid: u32,
    status: u32,
    comm: [u8; 16],
    flags: u32,
    uid: u32,
    rest: [u32; 6],
}

fn sysctl(name: &CStr) -> Option<i128> {
    let (mut value, mut size) = ([0u8; 8], 8usize);
    // SAFETY: the buffer is `size` bytes, and the kernel writes no more than that.
    let failed = unsafe { libc::sysctlbyname(name.as_ptr(), value.as_mut_ptr().cast(), &mut size, null_mut(), 0) } != 0;
    match (failed, size) {
        (false, 4) => Some(i32::from_ne_bytes(value[..4].try_into().unwrap()).into()),
        (false, 8) => Some(i64::from_ne_bytes(value).into()),
        _ => None,
    }
}

/// The same estimate as siso-disk's C probe, the one that answers on our Macs: free and inactive pages. The kernel's free
/// count has the read-ahead pages in it, which vm_stat takes out. Without them the Mini has some 200 MiB less: a whole agent.
fn available() -> Option<i128> {
    // SAFETY: the structure is plain data and `count` is its size in 32-bit words, as host_statistics64 requires.
    let vm = unsafe {
        let mut vm: libc::vm_statistics64 = zeroed();
        let mut count = (size_of::<libc::vm_statistics64>() / size_of::<libc::integer_t>()) as u32;
        #[allow(deprecated)] // libc points to a bigger crate for this one call.
        let host = libc::mach_host_self();
        if libc::host_statistics64(host, libc::HOST_VM_INFO64, (&mut vm as *mut libc::vm_statistics64).cast(), &mut count) != 0 {
            return None;
        }
        vm
    };
    Some((i128::from(vm.free_count) + i128::from(vm.inactive_count)) * sysctl(c"hw.pagesize")?)
}

pub fn memory() -> Memory {
    let total = sysctl(c"hw.memsize").filter(|t| *t > 0);
    Memory {
        total,
        avail: available().filter(|a| total.is_some_and(|t| *a <= t)),
        level: sysctl(c"kern.memorystatus_level").filter(|v| (0..=100).contains(v)),
        pressure_level: sysctl(c"kern.memorystatus_vm_pressure_level").filter(|v| matches!(v, 1 | 2 | 4)),
        ..Memory::default()
    }
}

fn pids() -> Result<Vec<i32>> {
    // SAFETY: the first call only asks for the count. The second gets the buffer's true size in bytes.
    unsafe {
        let room = libc::proc_listallpids(null_mut(), 0).max(0) as usize + 512;
        let mut out = vec![0i32; room];
        let n = libc::proc_listallpids(out.as_mut_ptr().cast(), (room * size_of::<i32>()) as c_int);
        if n <= 0 {
            return Err(PROBE_ERROR);
        }
        out.truncate(n as usize);
        out.retain(|pid| *pid != 0); // ps leaves out the kernel itself
        Ok(out)
    }
}

/// `T` must be the plain C structure that the kernel fills for `flavor`.
unsafe fn pid_info<T>(pid: i32, flavor: c_int, arg: u64) -> Option<T> {
    let mut info: T = zeroed();
    let size = size_of::<T>() as c_int;
    (libc::proc_pidinfo(pid, flavor, arg, (&mut info as *mut T).cast(), size) == size).then_some(info)
}

fn c_text(raw: &[u8]) -> String {
    String::from_utf8_lossy(raw.split(|b| *b == 0).next().unwrap_or_default()).into_owned()
}

/// argv[0], which is what ps calls the command. A worker often runs under another file name.
fn argv0(pid: i32, buffer: &mut [u8]) -> Option<String> {
    let mut mib = [libc::CTL_KERN, libc::KERN_PROCARGS2, pid];
    let mut size = buffer.len();
    // SAFETY: `mib` has three entries, and the kernel writes at most `size` bytes.
    if unsafe { libc::sysctl(mib.as_mut_ptr(), 3, buffer.as_mut_ptr().cast::<c_void>(), &mut size, null_mut(), 0) } != 0 {
        return None;
    }
    // A count, the program's path, zero padding, then the arguments.
    let raw = buffer.get(4..size)?;
    let path_end = raw.iter().position(|b| *b == 0)?;
    let start = path_end + raw[path_end..].iter().position(|b| *b != 0)?;
    Some(c_text(&raw[start..]))
}

fn program_path(pid: i32) -> String {
    let mut raw = [0u8; libc::PROC_PIDPATHINFO_MAXSIZE as usize];
    // SAFETY: the buffer size is the one the call requires.
    unsafe { libc::proc_pidpath(pid, raw.as_mut_ptr().cast(), raw.len() as u32) };
    c_text(&raw)
}

struct Seen {
    proc: Proc,
    /// Another account's process: we can name it, but not weigh it.
    foreign: bool,
    hidden_provider: bool,
}

fn look(pid: i32, buffer: &mut [u8]) -> Option<Seen> {
    // SAFETY: proc_taskallinfo is the structure for PROC_PIDTASKALLINFO.
    if let Some(all) = unsafe { pid_info::<libc::proc_taskallinfo>(pid, libc::PROC_PIDTASKALLINFO, 0) } {
        let name = argv0(pid, buffer).unwrap_or_else(|| {
            // SAFETY: c_char and u8 have the same layout.
            format!("({})", c_text(unsafe { &*(&all.pbsd.pbi_comm as *const [libc::c_char; 16] as *const [u8; 16]) }))
        });
        let rss_kib = all.ptinfo.pti_resident_size / 1024;
        let proc = Proc { pid, parent: all.pbsd.pbi_ppid as i32, rss_kib, name: short_name(&name) };
        return Some(Seen { proc, foreign: false, hidden_provider: false });
    }
    // SAFETY: ShortInfo mirrors proc_bsdshortinfo. Argument 1 includes finished children, which ps lists too.
    let short = unsafe { pid_info::<ShortInfo>(pid, SHORT_INFO, 1) }?;
    let zombie = short.status == ZOMBIE;
    let comm = c_text(&short.comm);
    let path = if zombie { String::new() } else { program_path(pid) };
    let name = if zombie { "<defunct>" } else if path.is_empty() { &comm } else { &path };
    Some(Seen {
        proc: Proc { pid, parent: short.ppid as i32, rss_kib: 0, name: short_name(name) },
        foreign: !zombie,
        hidden_provider: !zombie
            && (is_provider(&comm.to_lowercase()) || path.split('/').any(|part| is_provider(&part.to_lowercase()))),
    })
}

fn needs_ps(seen: &[Seen], procs: &[Proc]) -> bool {
    seen.iter().any(|s| s.hidden_provider)
        || seen.iter().zip(owners(procs)).any(|(s, owner)| {
            s.foreign && owner.is_some() && !SMALL_ROOT_HELPERS.contains(&s.proc.name.as_str())
        })
}

pub fn ps() -> Result<Vec<Proc>> {
    let out = Command::new("/bin/ps").args(["-A", "-o", "pid=,ppid=,rss=,comm="]).output()?;
    if !out.status.success() {
        return Err(PROBE_ERROR);
    }
    parse_ps(&String::from_utf8_lossy(&out.stdout))
}

pub fn processes() -> Result<Vec<Proc>> {
    let pids = pids()?;
    let seen: Vec<Seen> = std::thread::scope(|scope| {
        let readers: Vec<_> = pids
            .chunks(pids.len().div_ceil(READERS).max(1))
            .map(|part| {
                scope.spawn(move || {
                    let mut buffer = vec![0u8; ARG_MAX];
                    part.iter().filter_map(|pid| look(*pid, &mut buffer)).collect::<Vec<_>>()
                })
            })
            .collect();
        readers.into_iter().map(|r| r.join().map_err(|_| PROBE_ERROR)).collect::<Result<Vec<_>>>()
    })?
    .into_iter()
    .flatten()
    .collect();
    let procs: Vec<Proc> = seen.iter().map(|s| s.proc.clone()).collect();
    if needs_ps(&seen, &procs) {
        return ps();
    }
    Ok(procs)
}

pub fn cores() -> Option<i128> {
    sysctl(c"hw.ncpu").filter(|n| *n > 0)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn seen(pid: i32, parent: i32, name: &str, foreign: bool) -> Seen {
        Seen { proc: Proc { pid, parent, rss_kib: 0, name: name.into() }, foreign, hidden_provider: false }
    }

    #[test]
    fn another_accounts_memory_is_asked_of_ps_only_when_it_counts() {
        let ask = |rows: &[Seen]| needs_ps(rows, &rows.iter().map(|s| s.proc.clone()).collect::<Vec<_>>());
        assert!(!ask(&[seen(1, 0, "launchd", true), seen(2, 1, "claude", false), seen(3, 2, "sudo", true)]));
        assert!(ask(&[seen(2, 1, "claude", false), seen(3, 2, "sudo", true), seen(4, 3, "postgres", true)]));
        let mut other = seen(5, 1, "2.1.90", true);
        other.hidden_provider = true;
        assert!(ask(&[other]));
    }

    #[test]
    fn the_kernel_and_ps_agree_on_this_machine() {
        let child = Command::new("/bin/sleep").arg("30").spawn();
        let mut child = child.unwrap();
        let (native, listed) = (processes().unwrap(), ps().unwrap());
        child.kill().unwrap();
        child.wait().unwrap();
        let find = |rows: &[Proc], pid: u32| rows.iter().find(|p| p.pid == pid as i32).cloned().unwrap();
        for pid in [1, std::process::id(), child.id()] {
            let (a, b) = (find(&native, pid), find(&listed, pid));
            assert_eq!((a.parent, &a.name), (b.parent, &b.name));
        }
        assert!(find(&native, std::process::id()).rss_kib > 0);
        // Processes come and go between the two readings; names of those in both may not differ.
        let by_pid: std::collections::HashMap<i32, &Proc> = listed.iter().map(|p| (p.pid, p)).collect();
        let both: Vec<_> = native.iter().filter_map(|p| Some((p, *by_pid.get(&p.pid)?))).collect();
        let same = both.iter().filter(|(a, b)| a.parent == b.parent && a.name.trim_end() == b.name.trim_end()).count();
        assert!(same * 100 >= both.len() * 95, "{same} of {} rows agree", both.len());
    }
}
