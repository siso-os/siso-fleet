/*
 * mini_storm_guard.c — Pure C11 native Mac Mini storm & deep Git recursion guard.
 *
 * Replaces 11,520 daily Python/Bash/ps/vm_stat/awk spawns (~25 CPU-min/day) with
 * direct kernel queries:
 *   - macOS: sysctl(CTL_KERN, KERN_PROC, KERN_PROC_UID), KERN_PROCARGS2,
 *            proc_pidpath(<libproc.h>), kern.memorystatus_level, and
 *            host_statistics64(HOST_VM_INFO64) + hw.memsize.
 *   - Linux: /proc/<pid>/{stat,cmdline} and /proc/meminfo.
 *
 * Modes:
 *   --mode git-recursion   Exact replacement for bin/mini-git-recursion-guard
 *   --mode storm           Exact replacement for bin/mini-storm-guard
 *   --mode both            Run storm tick followed by git-recursion tick
 *   --self-test            Run built-in deterministic C unit tests
 *   --version              Print version string and exit 0
 *
 * Options:
 *   --dry-run              Never send signals (audit/log only)
 *   --enforce              Live enforcement (git-recursion requires darwin + uid 501)
 *   --loop <seconds>       Persistent daemon loop using nanosleep()
 *   --max-ticks <N>        Optional tick cap for --loop (testing)
 *   --log <path>           Optional JSONL output file for git-recursion mode
 */

#ifdef __APPLE__
#define _DARWIN_C_SOURCE 1
#else
#define _POSIX_C_SOURCE 200809L
#endif

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>

#ifdef __APPLE__
#include <libproc.h>
#include <mach/mach.h>
#include <mach/mach_host.h>
#include <mach/vm_statistics.h>
#include <sys/proc.h>
#include <sys/sysctl.h>
#include <sys/time.h>
#elif defined(__linux__)
#include <dirent.h>
#endif

#define MSG_VERSION "mini-storm-guard 1.0.0 (native C11)"

#define NAME_MAX_LEN 256
#define START_STR_LEN 64
#define GIT_REC_MIN_DEPTH 61
#define GIT_REC_TAIL_CUT 12
#define STORM_MAX_HOPS 2000

static volatile sig_atomic_t g_stop_requested = 0;

static void handle_stop_signal(int sig) {
    (void)sig;
    g_stop_requested = 1;
}

/* -------------------------------------------------------------------------
 * Dynamic string buffer (for safe JSONL assembly)
 * ------------------------------------------------------------------------- */

typedef struct {
    char *data;
    size_t len;
    size_t cap;
    bool oom;
} StrBuf;

static void sb_init(StrBuf *sb) {
    sb->data = NULL;
    sb->len = 0;
    sb->cap = 0;
    sb->oom = false;
}

static void sb_free(StrBuf *sb) {
    free(sb->data);
    sb->data = NULL;
    sb->len = 0;
    sb->cap = 0;
    sb->oom = false;
}

static bool sb_reserve(StrBuf *sb, size_t extra) {
    if (sb->oom) {
        return false;
    }
    if (extra > SIZE_MAX - sb->len - 1) {
        sb->oom = true;
        return false;
    }
    size_t need = sb->len + extra + 1;
    if (need <= sb->cap) {
        return true;
    }
    size_t ncap = sb->cap ? sb->cap : 256;
    while (ncap < need) {
        if (ncap > SIZE_MAX / 2) {
            ncap = need;
            break;
        }
        ncap *= 2;
    }
    char *p = (char *)realloc(sb->data, ncap);
    if (!p) {
        sb->oom = true;
        return false;
    }
    sb->data = p;
    sb->cap = ncap;
    return true;
}

static void sb_append_mem(StrBuf *sb, const char *s, size_t n) {
    if (!sb_reserve(sb, n)) {
        return;
    }
    if (n > 0) {
        memcpy(sb->data + sb->len, s, n);
        sb->len += n;
    }
    sb->data[sb->len] = '\0';
}

static void sb_append_str(StrBuf *sb, const char *s) {
    sb_append_mem(sb, s, strlen(s));
}

static void sb_append_char(StrBuf *sb, char c) {
    if (!sb_reserve(sb, 1)) {
        return;
    }
    sb->data[sb->len++] = c;
    sb->data[sb->len] = '\0';
}

static void sb_append_i64(StrBuf *sb, int64_t v) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%" PRId64, v);
    if (n > 0) {
        sb_append_mem(sb, tmp, (size_t)n);
    }
}

static void sb_append_json_str(StrBuf *sb, const char *s) {
    sb_append_char(sb, '"');
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        unsigned char c = *p;
        switch (c) {
            case '"':  sb_append_str(sb, "\\\""); break;
            case '\\': sb_append_str(sb, "\\\\"); break;
            case '\b': sb_append_str(sb, "\\b");  break;
            case '\f': sb_append_str(sb, "\\f");  break;
            case '\n': sb_append_str(sb, "\\n");  break;
            case '\r': sb_append_str(sb, "\\r");  break;
            case '\t': sb_append_str(sb, "\\t");  break;
            default:
                if (c < 0x20) {
                    char esc[8];
                    int n = snprintf(esc, sizeof(esc), "\\u%04x", (unsigned)c);
                    if (n > 0) {
                        sb_append_mem(sb, esc, (size_t)n);
                    }
                } else {
                    sb_append_char(sb, (char)c);
                }
                break;
        }
    }
    sb_append_char(sb, '"');
}

/* -------------------------------------------------------------------------
 * Utility helpers (time, paths, I/O, sleep)
 * ------------------------------------------------------------------------- */

static void format_utc_iso_us(char *buf, size_t sz) {
    struct timespec ts;
    if (clock_gettime(CLOCK_REALTIME, &ts) != 0) {
        ts.tv_sec = time(NULL);
        ts.tv_nsec = 0;
    }
    struct tm tm_utc;
    if (!gmtime_r(&ts.tv_sec, &tm_utc)) {
        snprintf(buf, sz, "1970-01-01T00:00:00.000000+00:00");
        return;
    }
    long usec = ts.tv_nsec / 1000L;
    snprintf(buf, sz, "%04d-%02d-%02dT%02d:%02d:%02d.%06ld+00:00",
             tm_utc.tm_year + 1900, tm_utc.tm_mon + 1, tm_utc.tm_mday,
             tm_utc.tm_hour, tm_utc.tm_min, tm_utc.tm_sec, usec);
}

static void format_utc_iso_z(char *buf, size_t sz) {
    time_t now = time(NULL);
    struct tm tm_utc;
    if (!gmtime_r(&now, &tm_utc)) {
        snprintf(buf, sz, "1970-01-01T00:00:00Z");
        return;
    }
    snprintf(buf, sz, "%04d-%02d-%02dT%02d:%02d:%02dZ",
             tm_utc.tm_year + 1900, tm_utc.tm_mon + 1, tm_utc.tm_mday,
             tm_utc.tm_hour, tm_utc.tm_min, tm_utc.tm_sec);
}

static void copy_basename(char *dst, size_t dst_sz, const char *src) {
    if (dst_sz == 0) {
        return;
    }
    if (!src || !*src) {
        dst[0] = '\0';
        return;
    }
    const char *slash = strrchr(src, '/');
    const char *base = slash ? slash + 1 : src;
    size_t len = strlen(base);
    if (len >= dst_sz) {
        len = dst_sz - 1;
    }
    memcpy(dst, base, len);
    dst[len] = '\0';
}

static bool mkdir_p(const char *path) {
    if (!path || !*path) {
        return false;
    }
    char buf[PATH_MAX];
    size_t len = strlen(path);
    if (len >= sizeof(buf)) {
        return false;
    }
    memcpy(buf, path, len + 1);
    while (len > 1 && buf[len - 1] == '/') {
        buf[--len] = '\0';
    }
    for (char *p = buf + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            if (mkdir(buf, 0755) != 0 && errno != EEXIST) {
                return false;
            }
            *p = '/';
        }
    }
    if (mkdir(buf, 0755) != 0 && errno != EEXIST) {
        return false;
    }
    return true;
}

static bool append_file_line(const char *path, const char *data, size_t len) {
    int fd = open(path, O_WRONLY | O_CREAT | O_APPEND | O_CLOEXEC, 0644);
    if (fd < 0) {
        return false;
    }
    size_t written = 0;
    while (written < len) {
        ssize_t n = write(fd, data + written, len - written);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            close(fd);
            return false;
        }
        written += (size_t)n;
    }
    close(fd);
    return true;
}

static void sleep_ms(uint64_t ms, bool interruptible) {
    if (ms == 0) {
        return;
    }
    struct timespec req;
    req.tv_sec = (time_t)(ms / 1000ULL);
    req.tv_nsec = (long)((ms % 1000ULL) * 1000000ULL);
    struct timespec rem;
    while (nanosleep(&req, &rem) != 0) {
        if (errno != EINTR) {
            break;
        }
        if (interruptible && g_stop_requested) {
            break;
        }
        req = rem;
    }
}

static long env_long(const char *name, long defval) {
    const char *v = getenv(name);
    if (!v || !*v) {
        return defval;
    }
    char *end = NULL;
    errno = 0;
    long x = strtol(v, &end, 10);
    if (errno != 0 || end == v) {
        return defval;
    }
    while (*end && isspace((unsigned char)*end)) {
        end++;
    }
    if (*end != '\0') {
        return defval;
    }
    return x;
}

static bool env_int_optional(const char *name, int *out) {
    const char *v = getenv(name);
    if (!v || !*v) {
        return false;
    }
    char *end = NULL;
    errno = 0;
    long x = strtol(v, &end, 10);
    if (errno != 0 || end == v) {
        return false;
    }
    while (*end && isspace((unsigned char)*end)) {
        end++;
    }
    if (*end != '\0' || x < INT_MIN || x > INT_MAX) {
        return false;
    }
    *out = (int)x;
    return true;
}

static bool is_storm_allowlisted(const char *n) {
    static const char *const allow[] = {
        "launchd", "t3", "claude", "codex", "node", "postgres",
        "limactl", "sshd", "sshd-session", "WindowServer",
        "kernel_task", "loginwindow"
    };
    for (size_t i = 0; i < sizeof(allow) / sizeof(allow[0]); i++) {
        if (strcmp(n, allow[i]) == 0) {
            return true;
        }
    }
    return false;
}

/* -------------------------------------------------------------------------
 * Process table with O(1) pid -> index hash lookup
 * ------------------------------------------------------------------------- */

typedef struct {
    pid_t pid;
    pid_t ppid;
    uid_t uid;
    int64_t start_sec;
    int64_t start_usec;
    uint8_t has_start_str;
    char start_str[START_STR_LEN];
    char name[NAME_MAX_LEN];
} ProcEntry;

typedef struct {
    ProcEntry *items;
    size_t len;
    size_t cap;
    int32_t *ht_idx;
    size_t ht_mask;
} ProcTable;

static void pt_init(ProcTable *pt) {
    memset(pt, 0, sizeof(*pt));
}

static void pt_free(ProcTable *pt) {
    free(pt->items);
    free(pt->ht_idx);
    memset(pt, 0, sizeof(*pt));
}

static uint32_t hash_pid(pid_t pid) {
    uint32_t x = (uint32_t)pid;
    x ^= x >> 16;
    x *= 0x7feb352dU;
    x ^= x >> 15;
    x *= 0x846ca68bU;
    x ^= x >> 16;
    return x;
}

static bool pt_rebuild_index(ProcTable *pt) {
    free(pt->ht_idx);
    pt->ht_idx = NULL;
    pt->ht_mask = 0;
    if (pt->len == 0) {
        return true;
    }
    size_t sz = 64;
    while (sz < pt->len * 2) {
        if (sz > SIZE_MAX / 2) {
            return false;
        }
        sz *= 2;
    }
    pt->ht_idx = (int32_t *)malloc(sz * sizeof(int32_t));
    if (!pt->ht_idx) {
        return false;
    }
    for (size_t i = 0; i < sz; i++) {
        pt->ht_idx[i] = -1;
    }
    pt->ht_mask = sz - 1;
    for (size_t i = 0; i < pt->len; i++) {
        size_t slot = (size_t)hash_pid(pt->items[i].pid) & pt->ht_mask;
        while (pt->ht_idx[slot] != -1) {
            if (pt->items[pt->ht_idx[slot]].pid == pt->items[i].pid) {
                /* Overwrite duplicate pid (matches dict[pid] = row semantics) */
                pt->ht_idx[slot] = (int32_t)i;
                break;
            }
            slot = (slot + 1) & pt->ht_mask;
        }
        if (pt->ht_idx[slot] == -1) {
            pt->ht_idx[slot] = (int32_t)i;
        }
    }
    return true;
}

static int32_t pt_find(const ProcTable *pt, pid_t pid) {
    if (!pt->ht_idx || pt->len == 0) {
        return -1;
    }
    size_t slot = (size_t)hash_pid(pid) & pt->ht_mask;
    while (pt->ht_idx[slot] != -1) {
        int32_t idx = pt->ht_idx[slot];
        if (pt->items[idx].pid == pid) {
            return idx;
        }
        slot = (slot + 1) & pt->ht_mask;
    }
    return -1;
}

static bool pt_push(ProcTable *pt, const ProcEntry *e) {
    if (pt->len == pt->cap) {
        size_t ncap = pt->cap ? pt->cap * 2 : 256;
        ProcEntry *p = (ProcEntry *)realloc(pt->items, ncap * sizeof(ProcEntry));
        if (!p) {
            return false;
        }
        pt->items = p;
        pt->cap = ncap;
    }
    pt->items[pt->len++] = *e;
    return true;
}

static bool proc_entry_same_identity(const ProcEntry *a, const ProcEntry *b) {
    if (a->pid != b->pid || a->ppid != b->ppid) {
        return false;
    }
    if (strcmp(a->name, b->name) != 0) {
        return false;
    }
    if (a->has_start_str || b->has_start_str) {
        return a->has_start_str && b->has_start_str &&
               strcmp(a->start_str, b->start_str) == 0;
    }
    return a->start_sec == b->start_sec && a->start_usec == b->start_usec;
}

/* -------------------------------------------------------------------------
 * Classification helpers
 * ------------------------------------------------------------------------- */

static bool is_git_rec_git(const char *name) {
    return strcmp(name, "git") == 0 ||
           strcmp(name, "git-upload-pack") == 0 ||
           strcmp(name, "git-fetch") == 0 ||
           strcmp(name, "git-fetch-pack") == 0 ||
           strcmp(name, "git-pack-objects") == 0;
}

static bool is_bridge_shell(const char *name) {
    return strcmp(name, "sh") == 0 ||
           strcmp(name, "bash") == 0 ||
           strcmp(name, "zsh") == 0 ||
           strcmp(name, "dash") == 0;
}

static bool is_storm_git(const char *name) {
    return strcmp(name, "git") == 0 ||
           strcmp(name, "git-upload-pack") == 0 ||
           strcmp(name, "git-remote-https") == 0 ||
           strcmp(name, "git-fetch-pack") == 0 ||
           strcmp(name, "git-receive-pack") == 0;
}

/* Normalize name for storm generic self-recursion family (returns false if allowlisted/empty). */
static bool storm_family(const char *name, char *out, size_t out_sz) {
    if (!name || !*name || out_sz == 0) {
        return false;
    }
    /* Strip leading/trailing '(' and ')' matching awk gsub(/^[()]+|[()]+$/, "", n). */
    const char *s = name;
    while (*s == '(' || *s == ')') {
        s++;
    }
    size_t len = strlen(s);
    while (len > 0 && (s[len - 1] == '(' || s[len - 1] == ')')) {
        len--;
    }
    if (len == 0) {
        return false;
    }
    if (len >= out_sz) {
        len = out_sz - 1;
    }
    memcpy(out, s, len);
    out[len] = '\0';

    if (is_bridge_shell(out)) {
        snprintf(out, out_sz, "sh");
    }
    if (is_storm_allowlisted(out)) {
        return false;
    }
    return true;
}

/* -------------------------------------------------------------------------
 * Safety guard: never signal PID <= 1, self, parent, or any ancestor of self
 * ------------------------------------------------------------------------- */

static bool is_protected_pid(const ProcTable *pt, pid_t candidate,
                             pid_t self_pid, pid_t self_ppid) {
    if (candidate <= 1 || candidate == self_pid || candidate == self_ppid) {
        return true;
    }
    if (!pt || !pt->ht_idx) {
        return false;
    }
    pid_t cur = self_ppid;
    for (int hops = 0; hops < 64 && cur > 1; hops++) {
        if (cur == candidate) {
            return true;
        }
        int32_t idx = pt_find(pt, cur);
        if (idx < 0) {
            break;
        }
        pid_t next = pt->items[idx].ppid;
        if (next == cur) {
            break;
        }
        cur = next;
    }
    return false;
}

/* -------------------------------------------------------------------------
 * Platform-specific kernel probes (macOS & Linux)
 * ------------------------------------------------------------------------- */

#ifdef __APPLE__

static void macos_resolve_proc_name(pid_t pid, const char *fallback_comm,
                                    char **argbuf_ptr, size_t *argbuf_cap,
                                    size_t argmax_limit,
                                    char *out_name, size_t out_sz) {
    out_name[0] = '\0';

    if (argbuf_ptr && *argbuf_ptr && *argbuf_cap > sizeof(int)) {
        int mib[3] = { CTL_KERN, KERN_PROCARGS2, (int)pid };
        size_t len = *argbuf_cap;
        int rc = sysctl(mib, 3, *argbuf_ptr, &len, NULL, 0);
        if (rc != 0 && errno == ENOMEM && *argbuf_cap < argmax_limit) {
            char *grown = (char *)malloc(argmax_limit);
            if (grown) {
                /* Caller tracks heap ownership via separate pointer; grow once if needed. */
                free(*argbuf_ptr);
                *argbuf_ptr = grown;
                *argbuf_cap = argmax_limit;
                len = *argbuf_cap;
                rc = sysctl(mib, 3, *argbuf_ptr, &len, NULL, 0);
            }
        }
        if (rc == 0 && len > sizeof(int)) {
            const char *argbuf = *argbuf_ptr;
            int nargs = 0;
            memcpy(&nargs, argbuf, sizeof(int));
            const char *end = argbuf + len;
            const char *exec_path = argbuf + sizeof(int);
            const char *p = exec_path;
            while (p < end && *p != '\0') {
                p++;
            }
            char exec_base[NAME_MAX_LEN];
            exec_base[0] = '\0';
            if (p < end && p > exec_path) {
                copy_basename(exec_base, sizeof(exec_base), exec_path);
            }

            while (p < end && *p == '\0') {
                p++;
            }
            char argv0_base[NAME_MAX_LEN];
            argv0_base[0] = '\0';
            if (nargs > 0 && p < end) {
                const char *q = p;
                while (q < end && *q != '\0') {
                    q++;
                }
                if (q < end && q > p) {
                    const char *a0 = p;
                    if (a0[0] == '-' && strchr(a0, '/') == NULL && a0[1] != '\0') {
                        a0++;
                    }
                    copy_basename(argv0_base, sizeof(argv0_base), a0);
                }
            }

            if (argv0_base[0] != '\0') {
                if (exec_base[0] != '\0' && is_storm_allowlisted(exec_base) &&
                    (strchr(argv0_base, ':') != NULL || strchr(argv0_base, ' ') != NULL)) {
                    snprintf(out_name, out_sz, "%s", exec_base);
                } else {
                    snprintf(out_name, out_sz, "%s", argv0_base);
                }
                return;
            }
            if (exec_base[0] != '\0') {
                snprintf(out_name, out_sz, "%s", exec_base);
                return;
            }
        }
    }

    char pathbuf[PROC_PIDPATHINFO_MAXSIZE];
    if (proc_pidpath((int)pid, pathbuf, (uint32_t)sizeof(pathbuf)) > 0) {
        copy_basename(out_name, out_sz, pathbuf);
        if (out_name[0] != '\0') {
            return;
        }
    }

    if (fallback_comm && *fallback_comm) {
        copy_basename(out_name, out_sz, fallback_comm);
    }
}

static bool os_read_procs(ProcTable *out, uid_t uid, bool git_bridge_only,
                          const char **err_reason) {
    int mib[4] = { CTL_KERN, KERN_PROC, KERN_PROC_UID, (int)uid };
    struct kinfo_proc *procs = NULL;
    size_t len = 0;
    bool ok = false;

    for (int attempt = 0; attempt < 4; attempt++) {
        size_t needed = 0;
        if (sysctl(mib, 4, NULL, &needed, NULL, 0) != 0) {
            if (err_reason) {
                *err_reason = "sysctl-size";
            }
            return false;
        }
        if (needed == 0) {
            ok = true;
            len = 0;
            break;
        }
        size_t alloc_sz = needed + (needed / 4) + 16 * sizeof(struct kinfo_proc);
        struct kinfo_proc *buf = (struct kinfo_proc *)malloc(alloc_sz);
        if (!buf) {
            if (err_reason) {
                *err_reason = "oom";
            }
            return false;
        }
        len = alloc_sz;
        if (sysctl(mib, 4, buf, &len, NULL, 0) == 0) {
            procs = buf;
            ok = true;
            break;
        }
        int saved_errno = errno;
        free(buf);
        if (saved_errno != ENOMEM) {
            if (err_reason) {
                *err_reason = "sysctl-read";
            }
            return false;
        }
    }
    if (!ok) {
        if (err_reason) {
            *err_reason = "sysctl-enomem";
        }
        return false;
    }

    size_t argmax_limit = 262144U;
    {
        int amib[2] = { CTL_KERN, KERN_ARGMAX };
        int argmax = 0;
        size_t alen = sizeof(argmax);
        if (sysctl(amib, 2, &argmax, &alen, NULL, 0) == 0 && argmax > 16384) {
            argmax_limit = (size_t)argmax;
            if (argmax_limit > 1048576U) {
                argmax_limit = 1048576U;
            }
        }
    }
    /* Start small (16 KiB) to keep RSS <1.5 MiB; grow lazily only if ENOMEM occurs. */
    size_t argbuf_cap = 16384U;
    char *argbuf = (char *)malloc(argbuf_cap);

    size_t count = len / sizeof(struct kinfo_proc);
    for (size_t i = 0; i < count; i++) {
        const struct kinfo_proc *kp = &procs[i];
        pid_t pid = kp->kp_proc.p_pid;
        pid_t ppid = kp->kp_eproc.e_ppid;
        uid_t euid = kp->kp_eproc.e_ucred.cr_uid;
        uid_t ruid = kp->kp_eproc.e_pcred.p_ruid;

        if (pid <= 1 || ppid <= 1) {
            continue;
        }
        if (euid != uid && ruid != uid) {
            continue;
        }

        if (git_bridge_only) {
            const char *pc = kp->kp_proc.p_comm;
            const char *pc_trim = (pc[0] == '-' && pc[1] != '\0') ? pc + 1 : pc;
            if (strncmp(pc_trim, "git", 3) != 0 && !is_bridge_shell(pc_trim)) {
                continue;
            }
        }

        ProcEntry e;
        memset(&e, 0, sizeof(e));
        e.pid = pid;
        e.ppid = ppid;
        e.uid = uid;
        e.start_sec = (int64_t)kp->kp_proc.p_starttime.tv_sec;
        e.start_usec = (int64_t)kp->kp_proc.p_starttime.tv_usec;

        macos_resolve_proc_name(pid, kp->kp_proc.p_comm, &argbuf, &argbuf_cap,
                                argmax_limit, e.name, sizeof(e.name));
        if (e.name[0] == '\0') {
            continue;
        }
        if (git_bridge_only && !is_git_rec_git(e.name) && !is_bridge_shell(e.name)) {
            continue;
        }
        if (!pt_push(out, &e)) {
            free(argbuf);
            free(procs);
            if (err_reason) {
                *err_reason = "oom";
            }
            return false;
        }
    }

    free(argbuf);
    free(procs);
    if (!pt_rebuild_index(out)) {
        if (err_reason) {
            *err_reason = "oom";
        }
        return false;
    }
    return true;
}

static bool os_verify_proc_alive(pid_t pid, uid_t uid,
                                 int64_t start_sec, int64_t start_usec) {
    if (pid <= 1) {
        return false;
    }
    int mib[4] = { CTL_KERN, KERN_PROC, KERN_PROC_PID, (int)pid };
    struct kinfo_proc kp;
    size_t len = sizeof(kp);
    if (sysctl(mib, 4, &kp, &len, NULL, 0) != 0 || len < sizeof(kp)) {
        return false;
    }
    if (kp.kp_proc.p_pid != pid) {
        return false;
    }
    if (kp.kp_eproc.e_ucred.cr_uid != uid && kp.kp_eproc.e_pcred.p_ruid != uid) {
        return false;
    }
    return (int64_t)kp.kp_proc.p_starttime.tv_sec == start_sec &&
           (int64_t)kp.kp_proc.p_starttime.tv_usec == start_usec;
}

static int os_read_free_pct(void) {
    /* Primary: kern.memorystatus_level matches macOS memory_pressure free percentage exactly. */
    int level = -1;
    size_t llen = sizeof(level);
    if (sysctlbyname("kern.memorystatus_level", &level, &llen, NULL, 0) == 0 &&
        llen == sizeof(level) && level >= 0 && level <= 100) {
        return level;
    }

    /* Fallback: host_statistics64(HOST_VM_INFO64) + hw.memsize. */
    mach_port_t host = mach_host_self();
    vm_size_t page_size = 0;
    if (host_page_size(host, &page_size) != KERN_SUCCESS || page_size == 0) {
        mach_port_deallocate(mach_task_self(), host);
        return -1;
    }
    uint64_t memsize = 0;
    size_t mlen = sizeof(memsize);
    if (sysctlbyname("hw.memsize", &memsize, &mlen, NULL, 0) != 0 || memsize == 0) {
        mach_port_deallocate(mach_task_self(), host);
        return -1;
    }
    vm_statistics64_data_t vm;
    mach_msg_type_number_t count = HOST_VM_INFO64_COUNT;
    if (host_statistics64(host, HOST_VM_INFO64, (host_info64_t)&vm, &count) != KERN_SUCCESS) {
        mach_port_deallocate(mach_task_self(), host);
        return -1;
    }
    mach_port_deallocate(mach_task_self(), host);

    uint64_t total_pages = memsize / (uint64_t)page_size;
    if (total_pages == 0) {
        return -1;
    }
    uint64_t internal = (uint64_t)vm.internal_page_count;
    uint64_t purgeable = (uint64_t)vm.purgeable_count;
    uint64_t app_pages = internal > purgeable ? (internal - purgeable) : 0ULL;
    uint64_t used_pages = (uint64_t)vm.wire_count +
                          (uint64_t)vm.compressor_page_count +
                          app_pages;
    uint64_t avail_pages = total_pages > used_pages ? (total_pages - used_pages) : 0ULL;
    int pct = (int)((avail_pages * 100ULL) / total_pages);
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return pct;
}

#elif defined(__linux__)

static ssize_t read_small_file(const char *path, char *buf, size_t cap) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return -1;
    }
    size_t total = 0;
    while (total + 1 < cap) {
        ssize_t n = read(fd, buf + total, cap - 1 - total);
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            close(fd);
            return -1;
        }
        if (n == 0) {
            break;
        }
        total += (size_t)n;
    }
    close(fd);
    buf[total] = '\0';
    return (ssize_t)total;
}

static bool linux_read_one_proc(pid_t pid, uid_t target_uid, ProcEntry *out) {
    char pdir[64];
    snprintf(pdir, sizeof(pdir), "/proc/%ld", (long)pid);
    struct stat st;
    if (stat(pdir, &st) != 0) {
        return false;
    }
    if (st.st_uid != target_uid) {
        return false;
    }

    char spath[80];
    snprintf(spath, sizeof(spath), "/proc/%ld/stat", (long)pid);
    char sbuf[4096];
    ssize_t sn = read_small_file(spath, sbuf, sizeof(sbuf));
    if (sn <= 0) {
        return false;
    }

    const char *lpar = strchr(sbuf, '(');
    const char *rpar = strrchr(sbuf, ')');
    if (!lpar || !rpar || rpar <= lpar) {
        return false;
    }

    char stat_comm[NAME_MAX_LEN];
    size_t clen = (size_t)(rpar - lpar - 1);
    if (clen >= sizeof(stat_comm)) {
        clen = sizeof(stat_comm) - 1;
    }
    memcpy(stat_comm, lpar + 1, clen);
    stat_comm[clen] = '\0';

    /* Parse fields after ')': token 0 = state (f3), token 1 = ppid (f4), token 19 = starttime (f22). */
    const char *p = rpar + 1;
    pid_t ppid = 0;
    uint64_t starttime = 0;
    int tok = 0;
    bool got_ppid = false;
    bool got_start = false;
    while (*p) {
        while (*p && isspace((unsigned char)*p)) {
            p++;
        }
        if (!*p) {
            break;
        }
        const char *start = p;
        while (*p && !isspace((unsigned char)*p)) {
            p++;
        }
        if (tok == 1) {
            ppid = (pid_t)strtoll(start, NULL, 10);
            got_ppid = true;
        } else if (tok == 19) {
            starttime = strtoull(start, NULL, 10);
            got_start = true;
            break;
        }
        tok++;
    }
    if (!got_ppid || !got_start) {
        return false;
    }

    /* Read untruncated argv[0] from /proc/<pid>/cmdline; fall back to stat_comm. */
    char cpath[80];
    snprintf(cpath, sizeof(cpath), "/proc/%ld/cmdline", (long)pid);
    char cbuf[1024];
    ssize_t cn = read_small_file(cpath, cbuf, sizeof(cbuf));

    memset(out, 0, sizeof(*out));
    out->pid = pid;
    out->ppid = ppid;
    out->uid = st.st_uid;
    out->start_sec = (int64_t)starttime;
    out->start_usec = 0;

    if (cn > 0 && cbuf[0] != '\0') {
        const char *a0 = cbuf;
        if (a0[0] == '-' && strchr(a0, '/') == NULL && a0[1] != '\0') {
            a0++;
        }
        char argv0_base[NAME_MAX_LEN];
        copy_basename(argv0_base, sizeof(argv0_base), a0);
        if (argv0_base[0] != '\0') {
            if (is_storm_allowlisted(stat_comm) &&
                (strchr(argv0_base, ':') != NULL || strchr(argv0_base, ' ') != NULL)) {
                snprintf(out->name, sizeof(out->name), "%s", stat_comm);
            } else {
                snprintf(out->name, sizeof(out->name), "%s", argv0_base);
            }
        }
    }
    if (out->name[0] == '\0') {
        copy_basename(out->name, sizeof(out->name), stat_comm);
    }
    return out->name[0] != '\0';
}

static bool os_read_procs(ProcTable *out, uid_t uid, bool git_bridge_only,
                          const char **err_reason) {
    DIR *dir = opendir("/proc");
    if (!dir) {
        if (err_reason) {
            *err_reason = "proc-open";
        }
        return false;
    }
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (!isdigit((unsigned char)ent->d_name[0])) {
            continue;
        }
        char *end = NULL;
        long pid_l = strtol(ent->d_name, &end, 10);
        if (!end || *end != '\0' || pid_l <= 1) {
            continue;
        }
        ProcEntry e;
        if (!linux_read_one_proc((pid_t)pid_l, uid, &e)) {
            continue;
        }
        if (e.ppid <= 1) {
            continue;
        }
        if (git_bridge_only && !is_git_rec_git(e.name) && !is_bridge_shell(e.name)) {
            continue;
        }
        if (!pt_push(out, &e)) {
            closedir(dir);
            if (err_reason) {
                *err_reason = "oom";
            }
            return false;
        }
    }
    closedir(dir);
    if (!pt_rebuild_index(out)) {
        if (err_reason) {
            *err_reason = "oom";
        }
        return false;
    }
    return true;
}

static bool os_verify_proc_alive(pid_t pid, uid_t uid,
                                 int64_t start_sec, int64_t start_usec) {
    if (pid <= 1) {
        return false;
    }
    ProcEntry e;
    if (!linux_read_one_proc(pid, uid, &e)) {
        return false;
    }
    return e.pid == pid && e.uid == uid &&
           e.start_sec == start_sec && e.start_usec == start_usec;
}

static int os_read_free_pct(void) {
    char buf[8192];
    ssize_t n = read_small_file("/proc/meminfo", buf, sizeof(buf));
    if (n <= 0) {
        return -1;
    }
    uint64_t mem_total = 0;
    uint64_t mem_avail = 0;
    uint64_t mem_free = 0;
    uint64_t buffers = 0;
    uint64_t cached = 0;
    bool has_avail = false;

    const char *p = buf;
    while (*p) {
        const char *eol = strchr(p, '\n');
        size_t llen = eol ? (size_t)(eol - p) : strlen(p);
        if (llen > 9 && strncmp(p, "MemTotal:", 9) == 0) {
            mem_total = strtoull(p + 9, NULL, 10);
        } else if (llen > 13 && strncmp(p, "MemAvailable:", 13) == 0) {
            mem_avail = strtoull(p + 13, NULL, 10);
            has_avail = true;
        } else if (llen > 8 && strncmp(p, "MemFree:", 8) == 0) {
            mem_free = strtoull(p + 8, NULL, 10);
        } else if (llen > 8 && strncmp(p, "Buffers:", 8) == 0) {
            buffers = strtoull(p + 8, NULL, 10);
        } else if (llen > 7 && strncmp(p, "Cached:", 7) == 0) {
            cached = strtoull(p + 7, NULL, 10);
        }
        if (!eol) {
            break;
        }
        p = eol + 1;
    }
    if (mem_total == 0) {
        return -1;
    }
    uint64_t avail = has_avail ? mem_avail : (mem_free + buffers + cached);
    if (avail > mem_total) {
        avail = mem_total;
    }
    int pct = (int)((avail * 100ULL) / mem_total);
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    return pct;
}

#else
#error "Unsupported platform: requires macOS (__APPLE__) or Linux (__linux__)"
#endif

/* -------------------------------------------------------------------------
 * Fixture parsers (STORM_PS & MINI_GIT_RECURSION_PS)
 * ------------------------------------------------------------------------- */

static bool parse_strict_u64_token(const char **pp, uint64_t *out) {
    const char *p = *pp;
    while (*p == ' ' || *p == '\t') {
        p++;
    }
    if (!isdigit((unsigned char)*p)) {
        return false;
    }
    uint64_t val = 0;
    while (isdigit((unsigned char)*p)) {
        uint64_t d = (uint64_t)(*p - '0');
        if (val > (UINT64_MAX - d) / 10ULL) {
            return false;
        }
        val = val * 10ULL + d;
        p++;
    }
    if (*p != ' ' && *p != '\t' && *p != '\0' && *p != '\r' && *p != '\n') {
        return false;
    }
    *pp = p;
    *out = val;
    return true;
}

/* Parse STORM_PS file: "<pid> <ppid> <comm...>" matching bin/mini-storm-guard awk. */
static bool load_storm_ps_fixture(const char *path, uid_t uid, ProcTable *out) {
    FILE *fp = fopen(path, "r");
    if (!fp) {
        return false;
    }
    char line[4096];
    while (fgets(line, sizeof(line), fp) != NULL) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
            line[--len] = '\0';
        }
        const char *p = line;
        uint64_t pid_u = 0;
        uint64_t ppid_u = 0;
        if (!parse_strict_u64_token(&p, &pid_u)) {
            continue;
        }
        if (!parse_strict_u64_token(&p, &ppid_u)) {
            continue;
        }
        while (*p == ' ' || *p == '\t') {
            p++;
        }
        if (*p == '\0') {
            continue;
        }
        if (pid_u <= 1 || ppid_u == 1 || pid_u > (uint64_t)INT32_MAX || ppid_u > (uint64_t)INT32_MAX) {
            continue;
        }
        ProcEntry e;
        memset(&e, 0, sizeof(e));
        e.pid = (pid_t)pid_u;
        e.ppid = (pid_t)ppid_u;
        e.uid = uid;
        copy_basename(e.name, sizeof(e.name), p);
        if (e.name[0] == '\0') {
            continue;
        }
        if (!pt_push(out, &e)) {
            fclose(fp);
            return false;
        }
    }
    fclose(fp);
    return pt_rebuild_index(out);
}

/* Parse ps format for git-recursion fixture: "uid pid ppid <5 lstart tokens> <comm...>" */
static bool load_git_rec_ps_fixture(const char *path, uid_t target_uid, ProcTable *out) {
    FILE *fp = fopen(path, "r");
    if (!fp) {
        return false;
    }
    char line[4096];
    while (fgets(line, sizeof(line), fp) != NULL) {
        size_t len = strlen(line);
        while (len > 0 && (line[len - 1] == '\n' || line[len - 1] == '\r')) {
            line[--len] = '\0';
        }
        const char *p = line;
        uint64_t uid_u = 0, pid_u = 0, ppid_u = 0;
        if (!parse_strict_u64_token(&p, &uid_u) ||
            !parse_strict_u64_token(&p, &pid_u) ||
            !parse_strict_u64_token(&p, &ppid_u)) {
            continue;
        }
        if ((uid_t)uid_u != target_uid) {
            continue;
        }
        if (pid_u <= 1 || ppid_u <= 1 || pid_u > (uint64_t)INT32_MAX || ppid_u > (uint64_t)INT32_MAX) {
            continue;
        }
        /* Next 5 whitespace tokens form lstart (joined by single space). */
        char lstart[START_STR_LEN];
        size_t ls_len = 0;
        bool ok = true;
        for (int t = 0; t < 5; t++) {
            while (*p == ' ' || *p == '\t') {
                p++;
            }
            if (!*p) {
                ok = false;
                break;
            }
            const char *ts = p;
            while (*p && *p != ' ' && *p != '\t') {
                p++;
            }
            size_t tlen = (size_t)(p - ts);
            if (t > 0 && ls_len + 1 < sizeof(lstart)) {
                lstart[ls_len++] = ' ';
            }
            if (ls_len + tlen >= sizeof(lstart)) {
                tlen = sizeof(lstart) - 1 - ls_len;
            }
            memcpy(lstart + ls_len, ts, tlen);
            ls_len += tlen;
        }
        if (!ok) {
            continue;
        }
        lstart[ls_len] = '\0';

        while (*p == ' ' || *p == '\t') {
            p++;
        }
        /* Trim trailing whitespace from comm */
        const char *end = p + strlen(p);
        while (end > p && isspace((unsigned char)end[-1])) {
            end--;
        }
        if (end <= p) {
            continue;
        }
        char comm_buf[512];
        size_t clen = (size_t)(end - p);
        if (clen >= sizeof(comm_buf)) {
            clen = sizeof(comm_buf) - 1;
        }
        memcpy(comm_buf, p, clen);
        comm_buf[clen] = '\0';

        ProcEntry e;
        memset(&e, 0, sizeof(e));
        e.pid = (pid_t)pid_u;
        e.ppid = (pid_t)ppid_u;
        e.uid = (uid_t)uid_u;
        e.has_start_str = 1;
        snprintf(e.start_str, sizeof(e.start_str), "%s", lstart);
        copy_basename(e.name, sizeof(e.name), comm_buf);

        if (!is_git_rec_git(e.name) && !is_bridge_shell(e.name)) {
            continue;
        }
        if (!pt_push(out, &e)) {
            fclose(fp);
            return false;
        }
    }
    fclose(fp);
    return pt_rebuild_index(out);
}

/* -------------------------------------------------------------------------
 * Mode 1: git-recursion (exact parity with bin/mini-git-recursion-guard)
 * ------------------------------------------------------------------------- */

typedef struct {
    int git_count;
    int storm_depth;
    int targets;
} GitRecResult;

typedef struct {
    int32_t *indices;
    size_t len;
    size_t cap;
} IdxVec;

static void iv_free(IdxVec *v) {
    free(v->indices);
    v->indices = NULL;
    v->len = 0;
    v->cap = 0;
}

static bool iv_push(IdxVec *v, int32_t idx) {
    if (v->len == v->cap) {
        size_t ncap = v->cap ? v->cap * 2 : 64;
        int32_t *p = (int32_t *)realloc(v->indices, ncap * sizeof(int32_t));
        if (!p) {
            return false;
        }
        v->indices = p;
        v->cap = ncap;
    }
    v->indices[v->len++] = idx;
    return true;
}

/*
 * Walk leaves of `pt` exactly like bin/mini-git-recursion-guard::paths(rows):
 *   - Mark every pid that appears as any row's ppid (within rows).
 *   - For each leaf (not in parents), walk up via ppid with cycle guard:
 *       * if row.name in GIT: append row to chain
 *       * else (row.name in BRIDGE): continue ONLY if parent exists in rows AND parent.name in GIT; else break
 *   - Qualifying chain has len >= GIT_REC_MIN_DEPTH (61).
 *
 * Sets `out_max_depth` and populates `out_mark[idx] = 1` for:
 *   - tail_limit > 0: first `tail_limit` entries of each qualifying chain (candidates)
 *   - tail_limit == 0: ALL entries of each qualifying chain (fresh verification set)
 */
static bool git_rec_analyze(const ProcTable *pt, size_t tail_limit,
                            int *out_max_depth, uint8_t **out_mark) {
    *out_max_depth = 0;
    *out_mark = NULL;
    if (pt->len == 0) {
        return true;
    }

    uint8_t *is_parent = (uint8_t *)calloc(pt->len, 1);
    uint8_t *mark = (uint8_t *)calloc(pt->len, 1);
    uint32_t *seen_gen = (uint32_t *)calloc(pt->len, sizeof(uint32_t));
    if (!is_parent || !mark || !seen_gen) {
        free(is_parent);
        free(mark);
        free(seen_gen);
        return false;
    }

    for (size_t i = 0; i < pt->len; i++) {
        int32_t pidx = pt_find(pt, pt->items[i].ppid);
        if (pidx >= 0) {
            is_parent[pidx] = 1;
        }
    }

    IdxVec path = {0};
    uint32_t gen = 0;

    for (size_t i = 0; i < pt->len; i++) {
        if (is_parent[i]) {
            continue; /* Only start from leaves */
        }
        gen++;
        if (gen == 0) {
            memset(seen_gen, 0, pt->len * sizeof(uint32_t));
            gen = 1;
        }
        path.len = 0;

        int32_t cur = (int32_t)i;
        while (cur >= 0 && seen_gen[cur] != gen) {
            seen_gen[cur] = gen;
            const ProcEntry *row = &pt->items[cur];
            int32_t next = pt_find(pt, row->ppid);
            if (is_git_rec_git(row->name)) {
                if (!iv_push(&path, cur)) {
                    iv_free(&path);
                    free(is_parent);
                    free(mark);
                    free(seen_gen);
                    return false;
                }
            } else {
                /* row is BRIDGE: allow only if parent exists in rows AND parent.name is GIT */
                if (next < 0 || !is_git_rec_git(pt->items[next].name)) {
                    break;
                }
            }
            cur = next;
        }

        if (path.len >= GIT_REC_MIN_DEPTH) {
            if ((int)path.len > *out_max_depth) {
                *out_max_depth = (int)path.len;
            }
            size_t take = (tail_limit > 0 && tail_limit < path.len) ? tail_limit : path.len;
            for (size_t k = 0; k < take; k++) {
                mark[path.indices[k]] = 1;
            }
        }
    }

    iv_free(&path);
    free(is_parent);
    free(seen_gen);
    *out_mark = mark;
    return true;
}

typedef int (*SignalSenderFn)(pid_t pid, int sig, void *ctx);

static int real_signal_sender(pid_t pid, int sig, void *ctx) {
    (void)ctx;
    if (kill(pid, sig) == 0) {
        return 1; /* sent */
    }
    return 0; /* ESRCH / EPERM ignored without crashing */
}

static int dryrun_signal_sender(pid_t pid, int sig, void *ctx) {
    (void)pid;
    (void)sig;
    (void)ctx;
    return 1; /* Matches Python dry-run lambda: increments target count, sends nothing */
}

static bool git_rec_evaluate_pair(const ProcTable *first, const ProcTable *second,
                                  bool enforce_live, bool fixture_mode,
                                  uid_t my_uid, pid_t self_pid, pid_t self_ppid,
                                  SignalSenderFn sender, void *sender_ctx,
                                  GitRecResult *res) {
    memset(res, 0, sizeof(*res));
    for (size_t i = 0; i < first->len; i++) {
        if (is_git_rec_git(first->items[i].name)) {
            res->git_count++;
        }
    }

    int depth1 = 0;
    uint8_t *cand_mark = NULL;
    if (!git_rec_analyze(first, GIT_REC_TAIL_CUT, &depth1, &cand_mark)) {
        return false;
    }
    res->storm_depth = depth1;
    if (depth1 == 0 || !second) {
        free(cand_mark);
        return true;
    }

    int depth2 = 0;
    uint8_t *fresh_mark = NULL;
    if (!git_rec_analyze(second, 0, &depth2, &fresh_mark)) {
        free(cand_mark);
        return false;
    }

    for (size_t i = 0; i < first->len; i++) {
        if (!cand_mark[i]) {
            continue;
        }
        const ProcEntry *old_row = &first->items[i];
        int32_t fidx = pt_find(second, old_row->pid);
        if (fidx < 0 || !fresh_mark[fidx]) {
            continue;
        }
        const ProcEntry *new_row = &second->items[fidx];
        if (!proc_entry_same_identity(old_row, new_row)) {
            continue;
        }
        /* Strict safety invariants */
        if (old_row->pid <= 1 || old_row->uid != my_uid) {
            continue;
        }
        if (enforce_live && !fixture_mode) {
            if (is_protected_pid(second, old_row->pid, self_pid, self_ppid)) {
                continue;
            }
            if (!os_verify_proc_alive(old_row->pid, my_uid,
                                      old_row->start_sec, old_row->start_usec)) {
                continue;
            }
        }
        if (sender(old_row->pid, SIGTERM, sender_ctx)) {
            res->targets++;
        }
    }

    free(cand_mark);
    free(fresh_mark);
    return true;
}

static int run_git_recursion_tick(bool enforce, const char *log_path) {
    uid_t real_uid = getuid();
    const char *fix1 = getenv("MINI_GIT_RECURSION_PS");
    const char *fix2 = getenv("MINI_GIT_RECURSION_PS2");
    bool fixture_mode = (fix1 != NULL && fix1[0] != '\0');

    uid_t target_uid = real_uid;
    if (fixture_mode) {
        int override_uid = 0;
        if (env_int_optional("MINI_GIT_RECURSION_UID", &override_uid) && override_uid > 0) {
            target_uid = (uid_t)override_uid;
        }
    }

    if (target_uid == 0) {
        fprintf(stderr, "mini-git-recursion-guard: user agent only\n");
        return 1;
    }

    /* Exact Mini safety gate from bin/mini-git-recursion-guard */
#ifdef __APPLE__
    bool live = enforce && (real_uid == 501) && !fixture_mode;
#else
    bool live = false;
#endif
    if (enforce && !live) {
        fprintf(stderr, "mini-git-recursion-guard: error: enforcement is for the Mini user agent\n");
        return 2;
    }

    ProcTable snap1;
    ProcTable snap2;
    pt_init(&snap1);
    pt_init(&snap2);

    const char *err_reason = NULL;
    bool ok1 = fixture_mode
        ? load_git_rec_ps_fixture(fix1, target_uid, &snap1)
        : os_read_procs(&snap1, target_uid, true, &err_reason);

    if (!ok1) {
        pt_free(&snap1);
        char ts[64];
        format_utc_iso_us(ts, sizeof(ts));
        StrBuf sb;
        sb_init(&sb);
        sb_append_str(&sb, "{\"probe\": ");
        sb_append_json_str(&sb, err_reason ? err_reason : "probe-failed");
        sb_append_str(&sb, ", \"targets\": 0, \"at\": ");
        sb_append_json_str(&sb, ts);
        sb_append_str(&sb, ", \"action\": \"skipped\"}\n");
        if (!sb.oom) {
            if (log_path && *log_path) {
                append_file_line(log_path, sb.data, sb.len);
            } else {
                fwrite(sb.data, 1, sb.len, stdout);
                fflush(stdout);
            }
        }
        sb_free(&sb);
        return 0;
    }

    /* Check depth on snap1 first — avoid snap2 unless a storm is actually detected. */
    int depth1 = 0;
    uint8_t *probe_mark = NULL;
    if (!git_rec_analyze(&snap1, GIT_REC_TAIL_CUT, &depth1, &probe_mark)) {
        pt_free(&snap1);
        return 1;
    }
    free(probe_mark);

    bool have_snap2 = false;
    if (depth1 > 0) {
        const char *p2 = (fix2 && fix2[0]) ? fix2 : fix1;
        bool ok2 = fixture_mode
            ? load_git_rec_ps_fixture(p2, target_uid, &snap2)
            : os_read_procs(&snap2, target_uid, true, &err_reason);
        if (!ok2) {
            /* Never signal on a partial or failed second snapshot! */
            pt_free(&snap1);
            pt_free(&snap2);
            char ts[64];
            format_utc_iso_us(ts, sizeof(ts));
            StrBuf sb;
            sb_init(&sb);
            sb_append_str(&sb, "{\"probe\": ");
            sb_append_json_str(&sb, err_reason ? err_reason : "probe-failed");
            sb_append_str(&sb, ", \"targets\": 0, \"at\": ");
            sb_append_json_str(&sb, ts);
            sb_append_str(&sb, ", \"action\": \"skipped\"}\n");
            if (!sb.oom) {
                if (log_path && *log_path) {
                    append_file_line(log_path, sb.data, sb.len);
                } else {
                    fwrite(sb.data, 1, sb.len, stdout);
                    fflush(stdout);
                }
            }
            sb_free(&sb);
            return 0;
        }
        have_snap2 = true;
    }

    GitRecResult res;
    bool eval_ok = git_rec_evaluate_pair(
        &snap1, have_snap2 ? &snap2 : NULL,
        live, fixture_mode, target_uid, getpid(), getppid(),
        live ? real_signal_sender : dryrun_signal_sender, NULL,
        &res);

    pt_free(&snap1);
    pt_free(&snap2);
    if (!eval_ok) {
        return 1;
    }

    if (!live || res.storm_depth > 0) {
        char ts[64];
        format_utc_iso_us(ts, sizeof(ts));
        StrBuf sb;
        sb_init(&sb);
        sb_append_str(&sb, "{\"git\": ");
        sb_append_i64(&sb, res.git_count);
        sb_append_str(&sb, ", \"storm_depth\": ");
        sb_append_i64(&sb, res.storm_depth);
        sb_append_str(&sb, ", \"targets\": ");
        sb_append_i64(&sb, res.targets);
        sb_append_str(&sb, ", \"at\": ");
        sb_append_json_str(&sb, ts);
        sb_append_str(&sb, ", \"action\": ");
        sb_append_json_str(&sb, live ? "term" : "dry-run");
        sb_append_str(&sb, "}\n");
        if (!sb.oom) {
            if (log_path && *log_path) {
                append_file_line(log_path, sb.data, sb.len);
            } else {
                fwrite(sb.data, 1, sb.len, stdout);
                fflush(stdout);
            }
        }
        sb_free(&sb);
    }
    return 0;
}

/* -------------------------------------------------------------------------
 * Mode 2: storm (exact parity with bin/mini-storm-guard)
 * ------------------------------------------------------------------------- */

typedef enum {
    STORM_NONE = 0,
    STORM_GIT = 1,
    STORM_GEN = 2,
    STORM_BURST = 3
} StormKind;

typedef struct {
    StormKind kind;
    int depth;
    int count;
    char label[NAME_MAX_LEN]; /* family name for GEN, command name for BURST */
    IdxVec target_indices;    /* indices into ProcTable */
} StormVerdict;

static void sv_free(StormVerdict *v) {
    iv_free(&v->target_indices);
    memset(v, 0, sizeof(*v));
}

static uint64_t fnv1a_str(const char *s) {
    uint64_t h = 14695981039346656037ULL;
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        h ^= (uint64_t)(*p);
        h *= 1099511628211ULL;
    }
    return h;
}

static bool storm_evaluate(const ProcTable *pt,
                           int git_chain_min, int rec_chain_min, int storm_min,
                           bool check_burst, StormVerdict *out) {
    memset(out, 0, sizeof(*out));
    if (pt->len == 0) {
        return true;
    }

    uint8_t *is_git = (uint8_t *)calloc(pt->len, 1);
    uint8_t *has_fam = (uint8_t *)calloc(pt->len, 1);
    char (*fams)[NAME_MAX_LEN] = (char (*)[NAME_MAX_LEN])calloc(pt->len, NAME_MAX_LEN);
    if (!is_git || !has_fam || !fams) {
        free(is_git);
        free(has_fam);
        free(fams);
        return false;
    }

    for (size_t i = 0; i < pt->len; i++) {
        if (is_storm_git(pt->items[i].name)) {
            is_git[i] = 1;
        }
        if (storm_family(pt->items[i].name, fams[i], NAME_MAX_LEN)) {
            has_fam[i] = 1;
        }
    }

    /* (1) Deep Git recursion guard: independent of free memory, acts on read 1. */
    int maxd = 0;
    int32_t deepest = -1;
    for (size_t i = 0; i < pt->len; i++) {
        if (!is_git[i]) {
            continue;
        }
        int d = 0;
        int32_t cur = (int32_t)i;
        int hops = 0;
        while (cur >= 0 && is_git[cur] && hops < STORM_MAX_HOPS) {
            d++;
            hops++;
            cur = pt_find(pt, pt->items[cur].ppid);
        }
        if (d > maxd) {
            maxd = d;
            deepest = (int32_t)i;
        }
    }

    if (maxd >= git_chain_min && deepest >= 0) {
        int32_t root = deepest;
        int hops = 0;
        while (hops < STORM_MAX_HOPS) {
            int32_t par = pt_find(pt, pt->items[root].ppid);
            if (par < 0 || !is_git[par] || par == root) {
                break;
            }
            root = par;
            hops++;
        }
        out->kind = STORM_GIT;
        out->depth = maxd;
        snprintf(out->label, sizeof(out->label), "git-recursion");
        for (size_t i = 0; i < pt->len; i++) {
            if (!is_git[i]) {
                continue;
            }
            int32_t cur = (int32_t)i;
            int h = 0;
            while (cur >= 0 && is_git[cur] && h < STORM_MAX_HOPS) {
                if (cur == root) {
                    if (!iv_push(&out->target_indices, (int32_t)i)) {
                        free(is_git);
                        free(has_fam);
                        free(fams);
                        return false;
                    }
                    out->count++;
                    break;
                }
                cur = pt_find(pt, pt->items[cur].ppid);
                h++;
            }
        }
        free(is_git);
        free(has_fam);
        free(fams);
        return true;
    }

    /* (1b) Generic deep self-recursion guard: acts on read 1 regardless of free memory. */
    maxd = 0;
    deepest = -1;
    for (size_t i = 0; i < pt->len; i++) {
        if (!has_fam[i]) {
            continue;
        }
        const char *f = fams[i];
        int d = 0;
        int32_t cur = (int32_t)i;
        int hops = 0;
        while (cur >= 0 && has_fam[cur] && strcmp(fams[cur], f) == 0 && hops < STORM_MAX_HOPS) {
            d++;
            hops++;
            cur = pt_find(pt, pt->items[cur].ppid);
        }
        if (d > maxd) {
            maxd = d;
            deepest = (int32_t)i;
        }
    }

    if (maxd >= rec_chain_min && deepest >= 0) {
        const char *f = fams[deepest];
        int32_t root = deepest;
        int hops = 0;
        while (hops < STORM_MAX_HOPS) {
            int32_t par = pt_find(pt, pt->items[root].ppid);
            if (par < 0 || !has_fam[par] || strcmp(fams[par], f) != 0 || par == root) {
                break;
            }
            root = par;
            hops++;
        }
        out->kind = STORM_GEN;
        out->depth = maxd;
        snprintf(out->label, sizeof(out->label), "%s", f);
        /* Stop entire subtree rooted at `root` (including helper children like `paste`). */
        for (size_t i = 0; i < pt->len; i++) {
            int32_t cur = (int32_t)i;
            int h = 0;
            while (cur >= 0 && h < STORM_MAX_HOPS) {
                if (cur == root) {
                    if (!iv_push(&out->target_indices, (int32_t)i)) {
                        free(is_git);
                        free(has_fam);
                        free(fams);
                        return false;
                    }
                    out->count++;
                    break;
                }
                cur = pt_find(pt, pt->items[cur].ppid);
                h++;
            }
        }
        free(is_git);
        free(has_fam);
        free(fams);
        return true;
    }

    free(is_git);
    free(has_fam);
    free(fams);

    /* (2) Generic low-memory flat burst guard (only on second consecutive low-memory read). */
    if (check_burst) {
        size_t hsz = 64;
        while (hsz < pt->len * 2) {
            hsz *= 2;
        }
        size_t hmask = hsz - 1;
        int32_t *rep_idx = (int32_t *)malloc(hsz * sizeof(int32_t));
        int *counts = (int *)calloc(hsz, sizeof(int));
        if (!rep_idx || !counts) {
            free(rep_idx);
            free(counts);
            return false;
        }
        for (size_t i = 0; i < hsz; i++) {
            rep_idx[i] = -1;
        }

        int best_c = 0;
        const char *best_name = NULL;
        for (size_t i = 0; i < pt->len; i++) {
            const char *nm = pt->items[i].name;
            size_t slot = (size_t)fnv1a_str(nm) & hmask;
            while (rep_idx[slot] != -1) {
                if (strcmp(pt->items[rep_idx[slot]].name, nm) == 0) {
                    break;
                }
                slot = (slot + 1) & hmask;
            }
            if (rep_idx[slot] == -1) {
                rep_idx[slot] = (int32_t)i;
            }
            counts[slot]++;
            if (counts[slot] > best_c) {
                best_c = counts[slot];
                best_name = pt->items[rep_idx[slot]].name;
            }
        }

        if (best_name != NULL && best_c >= storm_min) {
            out->kind = STORM_BURST;
            out->count = best_c;
            snprintf(out->label, sizeof(out->label), "%s", best_name);
            for (size_t i = 0; i < pt->len; i++) {
                if (strcmp(pt->items[i].name, best_name) == 0) {
                    if (!iv_push(&out->target_indices, (int32_t)i)) {
                        free(rep_idx);
                        free(counts);
                        return false;
                    }
                }
            }
        }
        free(rep_idx);
        free(counts);
    }

    return true;
}

static int run_storm_tick(bool force_dry, bool force_enforce) {
    int free_min_pct = (int)env_long("FREE_MIN_PCT", 10);
    int storm_min = (int)env_long("STORM_MIN", 150);
    int git_chain_min = (int)env_long("GIT_CHAIN_MIN", 40);
    int rec_chain_min = (int)env_long("RECURSION_CHAIN_MIN", 40);

    bool dry_run = force_dry;
    if (!force_dry && !force_enforce) {
        const char *sd = getenv("STORM_DRY");
        if (sd && strcmp(sd, "1") == 0) {
            dry_run = true;
        }
    }

    const char *state_env = getenv("STORM_STATE");
    char state_dir[PATH_MAX];
    if (state_env && state_env[0] != '\0') {
        snprintf(state_dir, sizeof(state_dir), "%s", state_env);
    } else {
        const char *home = getenv("HOME");
        if (!home || !*home) {
            home = "/tmp";
        }
        snprintf(state_dir, sizeof(state_dir), "%s/.local/state/machines", home);
    }
    mkdir_p(state_dir);

    char log_path[PATH_MAX];
    char low_path[PATH_MAX];
    int ln1 = snprintf(log_path, sizeof(log_path), "%s/storm-guard.jsonl", state_dir);
    int ln2 = snprintf(low_path, sizeof(low_path), "%s/storm-guard.low", state_dir);
    if (ln1 < 0 || (size_t)ln1 >= sizeof(log_path) ||
        ln2 < 0 || (size_t)ln2 >= sizeof(low_path)) {
        return 1;
    }

    int free_pct = -1;
    bool has_free = env_int_optional("STORM_FREE_PCT", &free_pct);
    if (!has_free) {
        free_pct = os_read_free_pct();
        has_free = (free_pct >= 0);
    }

    bool low_exists = (access(low_path, F_OK) == 0);
    bool check_burst = has_free && (free_pct < free_min_pct) && low_exists;

    uid_t my_uid = getuid();
    const char *storm_ps = getenv("STORM_PS");
    bool fixture_mode = (storm_ps != NULL && storm_ps[0] != '\0');

    ProcTable pt;
    pt_init(&pt);
    const char *err_reason = NULL;
    bool read_ok = fixture_mode
        ? load_storm_ps_fixture(storm_ps, my_uid, &pt)
        : os_read_procs(&pt, my_uid, false, &err_reason);
    if (!read_ok) {
        pt_free(&pt);
        return 0; /* Do not crash launchd on transient probe error */
    }

    StormVerdict v;
    if (!storm_evaluate(&pt, git_chain_min, rec_chain_min, storm_min, check_burst, &v)) {
        pt_free(&pt);
        return 1;
    }

    if (v.kind != STORM_NONE) {
        char ts[64];
        format_utc_iso_z(ts, sizeof(ts));
        int log_free = has_free ? free_pct : 0;

        char full_name[NAME_MAX_LEN + 16];
        if (v.kind == STORM_GIT) {
            snprintf(full_name, sizeof(full_name), "git-recursion");
        } else if (v.kind == STORM_GEN) {
            snprintf(full_name, sizeof(full_name), "recursion:%s", v.label);
        } else {
            snprintf(full_name, sizeof(full_name), "%s", v.label);
        }

        if (dry_run || fixture_mode || my_uid == 0) {
            StrBuf sb;
            sb_init(&sb);
            sb_append_str(&sb, "{\"at\":");
            sb_append_json_str(&sb, ts);
            sb_append_str(&sb, ",\"free_pct\":");
            sb_append_i64(&sb, log_free);
            sb_append_str(&sb, ",\"name\":");
            sb_append_json_str(&sb, full_name);
            if (v.kind == STORM_GIT || v.kind == STORM_GEN) {
                sb_append_str(&sb, ",\"depth\":");
                sb_append_i64(&sb, v.depth);
            }
            sb_append_str(&sb, ",\"count\":");
            sb_append_i64(&sb, v.count);
            sb_append_str(&sb, ",\"would_stop\":\"");
            for (size_t i = 0; i < v.target_indices.len; i++) {
                const ProcEntry *e = &pt.items[v.target_indices.indices[i]];
                if (i > 0) {
                    sb_append_char(&sb, ' ');
                }
                sb_append_i64(&sb, (int64_t)e->pid);
            }
            sb_append_str(&sb, " \"}\n");
            if (!sb.oom) {
                append_file_line(log_path, sb.data, sb.len);
            }
            sb_free(&sb);
            sv_free(&v);
            pt_free(&pt);
            return 0;
        }

        /* Live enforcement: two-snapshot identity verification before every signal. */
        pid_t self_pid = getpid();
        pid_t self_ppid = getppid();

        /* Collect verified live targets */
        ProcEntry *verified = (ProcEntry *)malloc(v.target_indices.len * sizeof(ProcEntry));
        size_t n_verified = 0;
        if (verified) {
            for (size_t i = 0; i < v.target_indices.len; i++) {
                const ProcEntry *e = &pt.items[v.target_indices.indices[i]];
                if (e->uid != my_uid) {
                    continue;
                }
                if (is_protected_pid(&pt, e->pid, self_pid, self_ppid)) {
                    continue;
                }
                if (!os_verify_proc_alive(e->pid, my_uid, e->start_sec, e->start_usec)) {
                    continue;
                }
                verified[n_verified++] = *e;
            }
        }

        if (v.kind == STORM_GEN) {
            for (size_t i = 0; i < n_verified; i++) {
                (void)kill(verified[i].pid, SIGSTOP);
            }
        }
        for (size_t i = 0; i < n_verified; i++) {
            (void)kill(verified[i].pid, SIGTERM);
        }

        uint64_t grace_ms = (v.kind == STORM_GEN) ? 2000ULL : 5000ULL;
        int custom_grace = 0;
        if (env_int_optional("STORM_GRACE_MS", &custom_grace) &&
            custom_grace >= 0 && custom_grace <= 60000) {
            grace_ms = (uint64_t)custom_grace;
        }
        if (n_verified > 0) {
            sleep_ms(grace_ms, false);
        }

        int left_after_term = 0;
        for (size_t i = 0; i < n_verified; i++) {
            /* Re-verify pid + start_time before SIGKILL so recycled PIDs are never killed! */
            if (os_verify_proc_alive(verified[i].pid, my_uid,
                                     verified[i].start_sec, verified[i].start_usec)) {
                (void)kill(verified[i].pid, SIGKILL);
                left_after_term++;
            }
        }
        free(verified);

        StrBuf sb;
        sb_init(&sb);
        sb_append_str(&sb, "{\"at\":");
        sb_append_json_str(&sb, ts);
        sb_append_str(&sb, ",\"free_pct\":");
        sb_append_i64(&sb, log_free);
        sb_append_str(&sb, ",\"name\":");
        sb_append_json_str(&sb, full_name);
        if (v.kind == STORM_GIT || v.kind == STORM_GEN) {
            sb_append_str(&sb, ",\"depth\":");
            sb_append_i64(&sb, v.depth);
        }
        sb_append_str(&sb, ",\"count\":");
        sb_append_i64(&sb, v.count);
        sb_append_str(&sb, ",\"left_after_term\":");
        sb_append_i64(&sb, left_after_term);
        sb_append_str(&sb, ",\"action\":\"stopped\"}\n");
        if (!sb.oom) {
            append_file_line(log_path, sb.data, sb.len);
        }
        sb_free(&sb);
        sv_free(&v);
        pt_free(&pt);
        return 0;
    }

    sv_free(&v);
    pt_free(&pt);

    /* Update low-memory two-read latch when no action was taken. */
    if (!has_free) {
        return 0;
    }
    if (free_pct >= free_min_pct) {
        (void)unlink(low_path);
        return 0;
    }
    if (!low_exists) {
        int fd = open(low_path, O_WRONLY | O_CREAT | O_CLOEXEC, 0644);
        if (fd >= 0) {
            close(fd);
        }
    }
    return 0;
}

/* -------------------------------------------------------------------------
 * Built-in deterministic C self-test (--self-test)
 * ------------------------------------------------------------------------- */

typedef struct {
    pid_t pids[64];
    size_t count;
} TestSignalRecorder;

static int test_signal_sender(pid_t pid, int sig, void *ctx) {
    (void)sig;
    TestSignalRecorder *rec = (TestSignalRecorder *)ctx;
    if (rec->count < 64) {
        rec->pids[rec->count++] = pid;
    }
    return 1;
}

static bool pt_add_test(ProcTable *pt, pid_t pid, pid_t ppid, uid_t uid,
                        int64_t start_sec, const char *name) {
    ProcEntry e;
    memset(&e, 0, sizeof(e));
    e.pid = pid;
    e.ppid = ppid;
    e.uid = uid;
    e.start_sec = start_sec;
    snprintf(e.name, sizeof(e.name), "%s", name);
    return pt_push(pt, &e);
}

static int run_self_test(void) {
    int passed = 0;
    int failed = 0;

    /* Test 1: git-recursion deep chain with bridge shell mediation & tail-12 cut */
    {
        ProcTable s1, s2;
        pt_init(&s1);
        pt_init(&s2);
        uid_t uid = 501;
        /* Chain of 65 git processes with sh bridge between every pair -> depth = 65 */
        pid_t prev = 900;
        for (int i = 0; i < 65; i++) {
            pid_t gpid = 2000 + i * 2;
            const char *gname = (i % 2 == 0) ? "git" : "git-upload-pack";
            pt_add_test(&s1, gpid, prev, uid, 1000 + i, gname);
            pt_add_test(&s2, gpid, prev, uid, 1000 + i, gname);
            if (i < 64) {
                pid_t spid = gpid + 1;
                pt_add_test(&s1, spid, gpid, uid, 2000 + i, "sh");
                pt_add_test(&s2, spid, gpid, uid, 2000 + i, "sh");
                prev = spid;
            }
        }
        /* Unrelated shallow git + PID reuse mismatch on one tail candidate */
        pt_add_test(&s1, 9999, 500, uid, 555, "git");
        pt_add_test(&s2, 9999, 500, uid, 555, "git");
        /* Simulate PID reuse on leaf-most git (2000 + 64*2 = 2128): change start_sec in s2 */
        for (size_t i = 0; i < s2.len; i++) {
            if (s2.items[i].pid == 2128) {
                s2.items[i].start_sec = 999999;
            }
        }
        pt_rebuild_index(&s1);
        pt_rebuild_index(&s2);

        TestSignalRecorder rec = {{0}, 0};
        GitRecResult res;
        bool ok = git_rec_evaluate_pair(&s1, &s2, false, true, uid, 42, 41,
                                        test_signal_sender, &rec, &res);
        /* 66 total git procs, depth 65, 12 tail candidates minus 1 start_time mismatch = 11 targets */
        if (ok && res.git_count == 66 && res.storm_depth == 65 && res.targets == 11 && rec.count == 11) {
            bool any_bridge_or_mismatch = false;
            for (size_t i = 0; i < rec.count; i++) {
                if (rec.pids[i] == 2128 || (rec.pids[i] % 2 == 1) || rec.pids[i] == 9999) {
                    any_bridge_or_mismatch = true;
                }
            }
            if (!any_bridge_or_mismatch) {
                passed++;
            } else {
                fprintf(stderr, "FAIL test1: targeted bridge/reused/unrelated pid\n");
                failed++;
            }
        } else {
            fprintf(stderr, "FAIL test1: git=%d depth=%d targets=%d\n",
                    res.git_count, res.storm_depth, res.targets);
            failed++;
        }
        pt_free(&s1);
        pt_free(&s2);
    }

    /* Test 2: safety invariants (PID <= 1, self, parent, ancestor, wrong UID) */
    {
        ProcTable pt;
        pt_init(&pt);
        pt_add_test(&pt, 100, 10, 501, 1, "sh");
        pt_add_test(&pt, 200, 100, 501, 2, "sh");
        pt_add_test(&pt, 300, 200, 501, 3, "mini-storm-guard");
        pt_rebuild_index(&pt);
        bool ok = is_protected_pid(&pt, 0, 300, 200) &&
                  is_protected_pid(&pt, 1, 300, 200) &&
                  is_protected_pid(&pt, 300, 300, 200) &&
                  is_protected_pid(&pt, 200, 300, 200) &&
                  is_protected_pid(&pt, 100, 300, 200) &&
                  !is_protected_pid(&pt, 999, 300, 200);
        if (ok) {
            passed++;
        } else {
            fprintf(stderr, "FAIL test2: protected pid invariants\n");
            failed++;
        }
        pt_free(&pt);
    }

    /* Test 3: storm generic self-recursion with helper children and allowlist protection */
    {
        ProcTable pt;
        pt_init(&pt);
        pt_add_test(&pt, 1311, 859, 501, 1, "claude");
        pt_add_test(&pt, 14191, 1311, 501, 2, "zsh");
        for (int i = 0; i < 45; i++) {
            pid_t pid = 14192 + i;
            pid_t ppid = (i == 0) ? 14191 : (pid - 1);
            pt_add_test(&pt, pid, ppid, 501, 10 + i, "sh");
            if (i % 10 == 0) {
                pt_add_test(&pt, 24000 + i, pid, 501, 100 + i, "paste");
            }
        }
        pt_add_test(&pt, 99100, 500, 501, 999, "sh");
        pt_rebuild_index(&pt);

        StormVerdict v;
        bool ok = storm_evaluate(&pt, 40, 40, 150, false, &v);
        bool claude_hit = false;
        bool unrelated_hit = false;
        bool helper_hit = false;
        for (size_t i = 0; i < v.target_indices.len; i++) {
            pid_t p = pt.items[v.target_indices.indices[i]].pid;
            if (p == 1311) claude_hit = true;
            if (p == 99100) unrelated_hit = true;
            if (p == 24000) helper_hit = true;
        }
        if (ok && v.kind == STORM_GEN && strcmp(v.label, "sh") == 0 &&
            v.depth == 46 && helper_hit && !claude_hit && !unrelated_hit) {
            passed++;
        } else {
            fprintf(stderr, "FAIL test3: kind=%d label=%s depth=%d helper=%d claude=%d unrel=%d\n",
                    (int)v.kind, v.label, v.depth, helper_hit, claude_hit, unrelated_hit);
            failed++;
        }
        sv_free(&v);
        pt_free(&pt);
    }

    /* Test 4: OS live read smoke test (procs + memory percentage) */
    {
        ProcTable pt;
        pt_init(&pt);
        const char *err = NULL;
        bool ok = os_read_procs(&pt, getuid(), false, &err);
        int free_pct = os_read_free_pct();
        if (ok && free_pct >= 0 && free_pct <= 100) {
            passed++;
        } else {
            fprintf(stderr, "FAIL test4: os_read_procs=%d err=%s free_pct=%d\n",
                    ok, err ? err : "none", free_pct);
            failed++;
        }
        pt_free(&pt);
    }

    /* Test 5: JSON escaping */
    {
        StrBuf sb;
        sb_init(&sb);
        sb_append_json_str(&sb, "a\"b\\c\nd");
        if (!sb.oom && strcmp(sb.data, "\"a\\\"b\\\\c\\nd\"") == 0) {
            passed++;
        } else {
            fprintf(stderr, "FAIL test5: json_escape=%s\n", sb.data ? sb.data : "(null)");
            failed++;
        }
        sb_free(&sb);
    }

    printf("{\"self_test\":\"%s\",\"passed\":%d,\"failed\":%d}\n",
           failed == 0 ? "ok" : "fail", passed, failed);
    return failed == 0 ? 0 : 1;
}

/* -------------------------------------------------------------------------
 * CLI entry point
 * ------------------------------------------------------------------------- */

static void print_usage(FILE *out) {
    fprintf(out,
        "Usage: mini-storm-guard --mode <git-recursion|storm|both> [options]\n"
        "       mini-storm-guard --self-test | --version\n"
        "\n"
        "Options:\n"
        "  --mode <mode>     git-recursion, storm, or both\n"
        "  --dry-run         Log/report without sending signals\n"
        "  --enforce         Enable live enforcement\n"
        "  --loop <sec>      Repeat every <sec> seconds via nanosleep()\n"
        "  --max-ticks <N>   Stop --loop after N ticks (testing)\n"
        "  --log <path>      Append git-recursion JSONL to <path> instead of stdout\n"
        "  --self-test       Run built-in C11 unit tests\n"
        "  --version         Print version string\n");
}

int main(int argc, char **argv) {
    const char *mode_str = NULL;
    const char *log_path = NULL;
    bool flag_dry = false;
    bool flag_enforce = false;
    bool flag_self_test = false;
    bool flag_version = false;
    double loop_sec = 0.0;
    long max_ticks = 0;

    for (int i = 1; i < argc; i++) {
        const char *arg = argv[i];
        if (strcmp(arg, "--version") == 0) {
            flag_version = true;
        } else if (strcmp(arg, "--self-test") == 0) {
            flag_self_test = true;
        } else if (strcmp(arg, "--help") == 0 || strcmp(arg, "-h") == 0) {
            print_usage(stdout);
            return 0;
        } else if (strcmp(arg, "--dry-run") == 0) {
            flag_dry = true;
        } else if (strcmp(arg, "--enforce") == 0) {
            flag_enforce = true;
        } else if (strcmp(arg, "--mode") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "mini-storm-guard: error: --mode requires an argument\n");
                return 2;
            }
            mode_str = argv[++i];
        } else if (strncmp(arg, "--mode=", 7) == 0) {
            mode_str = arg + 7;
        } else if (strcmp(arg, "--loop") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "mini-storm-guard: error: --loop requires seconds\n");
                return 2;
            }
            char *end = NULL;
            loop_sec = strtod(argv[++i], &end);
            if (!end || *end != '\0' || loop_sec <= 0.0) {
                fprintf(stderr, "mini-storm-guard: error: invalid --loop value\n");
                return 2;
            }
        } else if (strcmp(arg, "--max-ticks") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "mini-storm-guard: error: --max-ticks requires an integer\n");
                return 2;
            }
            char *end = NULL;
            max_ticks = strtol(argv[++i], &end, 10);
            if (!end || *end != '\0' || max_ticks <= 0) {
                fprintf(stderr, "mini-storm-guard: error: invalid --max-ticks value\n");
                return 2;
            }
        } else if (strcmp(arg, "--log") == 0) {
            if (i + 1 >= argc) {
                fprintf(stderr, "mini-storm-guard: error: --log requires a path\n");
                return 2;
            }
            log_path = argv[++i];
        } else {
            fprintf(stderr, "mini-storm-guard: error: unrecognized argument: %s\n", arg);
            return 2;
        }
    }

    if (flag_version) {
        puts(MSG_VERSION);
        return 0;
    }
    if (flag_self_test) {
        return run_self_test();
    }
    if (flag_dry && flag_enforce) {
        fprintf(stderr, "mini-storm-guard: error: --dry-run and --enforce are mutually exclusive\n");
        return 2;
    }

    enum { MODE_STORM = 1, MODE_GIT_REC = 2, MODE_BOTH = 3 } mode = MODE_STORM;
    if (!mode_str) {
        fprintf(stderr, "mini-storm-guard: error: --mode is required (git-recursion|storm|both)\n");
        return 2;
    } else if (strcmp(mode_str, "storm") == 0) {
        mode = MODE_STORM;
    } else if (strcmp(mode_str, "git-recursion") == 0) {
        mode = MODE_GIT_REC;
        if (!flag_dry && !flag_enforce) {
            fprintf(stderr, "mini-git-recursion-guard: error: one of the arguments --dry-run --enforce is required\n");
            return 2;
        }
    } else if (strcmp(mode_str, "both") == 0) {
        mode = MODE_BOTH;
    } else {
        fprintf(stderr, "mini-storm-guard: error: unknown mode '%s'\n", mode_str);
        return 2;
    }

    if (loop_sec > 0.0) {
        struct sigaction sa;
        memset(&sa, 0, sizeof(sa));
        sa.sa_handler = handle_stop_signal;
        sigaction(SIGINT, &sa, NULL);
        sigaction(SIGTERM, &sa, NULL);
    }

    long ticks = 0;
    int last_rc = 0;
    for (;;) {
        if (mode == MODE_STORM) {
            last_rc = run_storm_tick(flag_dry, flag_enforce);
        } else if (mode == MODE_GIT_REC) {
            last_rc = run_git_recursion_tick(flag_enforce, log_path);
        } else {
            int rc1 = run_storm_tick(flag_dry, flag_enforce);
            int rc2 = run_git_recursion_tick(flag_enforce, log_path);
            last_rc = (rc1 != 0) ? rc1 : rc2;
        }
        ticks++;
        if (loop_sec <= 0.0 || g_stop_requested) {
            break;
        }
        if (max_ticks > 0 && ticks >= max_ticks) {
            break;
        }
        if (last_rc == 2) {
            /* Fatal CLI/safety error (e.g. --enforce on non-Mini) — do not spin */
            break;
        }
        uint64_t ms = (uint64_t)(loop_sec * 1000.0);
        if (ms == 0) {
            ms = 1;
        }
        sleep_ms(ms, true);
        if (g_stop_requested) {
            break;
        }
    }
    return last_rc;
}
