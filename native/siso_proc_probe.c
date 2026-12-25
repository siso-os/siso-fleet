/*
 * siso_proc_probe.c: Zero-dependency C11 process/file/lock/RSS inspector for Linux & macOS.
 *
 * Subcommands:
 *   --version                Print "siso-proc-probe 1.0"
 *   git-busy <dir>           JSON {"busy": bool, "pids": [...]} if any git proc has cwd or argv under <dir>
 *   open-by <path> [...]     JSON {"open": bool, "pids": [...]} if any live PID has <path> open
 *   lock-holder <path> [...] JSON {"held": bool, "pids": [...]} if any live PID holds <path> open/locked
 *   top-mem [--limit N]      JSON {"count": N, "total_procs": M, "processes": [...]} sorted by RSS desc
 *
 * Compile: cc -std=c11 -O2 -Wall -Wextra -Werror -o siso-proc-probe native/siso_proc_probe.c
 */

#if defined(__linux__)
#  define _XOPEN_SOURCE 700
#  define _DEFAULT_SOURCE
#elif defined(__APPLE__)
#  define _DARWIN_C_SOURCE
#endif

#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#if defined(__linux__)
#  include <sys/sysmacros.h>
#elif defined(__APPLE__)
#  include <libproc.h>
#  include <sys/proc_info.h>
#  include <sys/sysctl.h>
#endif

#ifndef PATH_MAX
#  define PATH_MAX 4096
#endif

#define PROBE_VERSION "siso-proc-probe 1.0"

typedef struct {
    pid_t *items;
    size_t len;
    size_t cap;
} PidList;

typedef struct {
    pid_t pid;
    pid_t ppid;
    uint64_t rss_bytes;
    char comm[256];
} ProcMem;

typedef struct {
    ProcMem *items;
    size_t len;
    size_t cap;
} ProcMemList;

typedef struct {
    char raw[PATH_MAX];
    char real[PATH_MAX];
    bool has_real;
    bool has_stat;
    bool is_dir;
    uint64_t dev;
    uint64_t ino;
#if defined(__linux__)
    unsigned int dev_major;
    unsigned int dev_minor;
#endif
} TargetPath;

/* ---------- small data structures & formatting ---------- */

static void pidlist_init(PidList *l) {
    l->items = NULL;
    l->len = 0;
    l->cap = 0;
}

static void pidlist_free(PidList *l) {
    free(l->items);
    l->items = NULL;
    l->len = 0;
    l->cap = 0;
}

static bool pidlist_push(PidList *l, pid_t pid) {
    if (l->len == l->cap) {
        size_t ncap = l->cap ? l->cap * 2 : 16;
        pid_t *nitems = (pid_t *)realloc(l->items, ncap * sizeof(pid_t));
        if (!nitems) return false;
        l->items = nitems;
        l->cap = ncap;
    }
    l->items[l->len++] = pid;
    return true;
}

static int cmp_pid(const void *a, const void *b) {
    pid_t pa = *(const pid_t *)a;
    pid_t pb = *(const pid_t *)b;
    return (pa > pb) - (pa < pb);
}

static void pidlist_sort_unique(PidList *l) {
    if (l->len <= 1) return;
    qsort(l->items, l->len, sizeof(pid_t), cmp_pid);
    size_t w = 1;
    for (size_t i = 1; i < l->len; i++) {
        if (l->items[i] != l->items[w - 1]) {
            l->items[w++] = l->items[i];
        }
    }
    l->len = w;
}

static void procmem_init(ProcMemList *l) {
    l->items = NULL;
    l->len = 0;
    l->cap = 0;
}

static void procmem_free(ProcMemList *l) {
    free(l->items);
    l->items = NULL;
    l->len = 0;
    l->cap = 0;
}

static bool procmem_push(ProcMemList *l, const ProcMem *pm) {
    if (l->len == l->cap) {
        size_t ncap = l->cap ? l->cap * 2 : 128;
        ProcMem *nitems = (ProcMem *)realloc(l->items, ncap * sizeof(ProcMem));
        if (!nitems) return false;
        l->items = nitems;
        l->cap = ncap;
    }
    l->items[l->len++] = *pm;
    return true;
}

static int cmp_procmem_desc(const void *a, const void *b) {
    const ProcMem *pa = (const ProcMem *)a;
    const ProcMem *pb = (const ProcMem *)b;
    if (pa->rss_bytes != pb->rss_bytes) {
        return (pb->rss_bytes > pa->rss_bytes) ? 1 : -1;
    }
    return (pa->pid > pb->pid) - (pa->pid < pb->pid);
}

static void print_json_string(const char *s) {
    putchar('"');
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        unsigned char c = *p;
        switch (c) {
            case '"':  fputs("\\\"", stdout); break;
            case '\\': fputs("\\\\", stdout); break;
            case '\b': fputs("\\b", stdout);  break;
            case '\f': fputs("\\f", stdout);  break;
            case '\n': fputs("\\n", stdout);  break;
            case '\r': fputs("\\r", stdout);  break;
            case '\t': fputs("\\t", stdout);  break;
            default:
                if (c < 0x20 || c == 0x7f) {
                    printf("\\u%04x", (unsigned int)c);
                } else {
                    putchar((int)c);
                }
                break;
        }
    }
    putchar('"');
}

static void print_pids_json(const char *bool_key, const PidList *pids) {
    printf("{\"%s\":%s,\"pids\":[", bool_key, pids->len > 0 ? "true" : "false");
    for (size_t i = 0; i < pids->len; i++) {
        if (i > 0) putchar(',');
        printf("%lld", (long long)pids->items[i]);
    }
    puts("]}");
}

/* ---------- path normalization & matching ---------- */

static void copy_trunc(char *dst, size_t dst_sz, const char *src) {
    if (dst_sz == 0) return;
    size_t n = strlen(src);
    if (n >= dst_sz) n = dst_sz - 1;
    memcpy(dst, src, n);
    dst[n] = '\0';
}

static void strip_trailing_slashes(char *p) {
    size_t n = strlen(p);
    while (n > 1 && p[n - 1] == '/') {
        p[--n] = '\0';
    }
}

#if defined(__linux__)
static void strip_deleted_suffix(char *p) {
    static const char suffix[] = " (deleted)";
    size_t n = strlen(p);
    size_t slen = sizeof(suffix) - 1;
    if (n > slen && strcmp(p + n - slen, suffix) == 0) {
        p[n - slen] = '\0';
    }
}
#endif

static void normalize_target(const char *input, TargetPath *out) {
    memset(out, 0, sizeof(*out));
    copy_trunc(out->raw, sizeof(out->raw), input);
    strip_trailing_slashes(out->raw);

    if (realpath(input, out->real) != NULL) {
        out->has_real = true;
        strip_trailing_slashes(out->real);
    } else {
        copy_trunc(out->real, sizeof(out->real), out->raw);
    }

    struct stat st;
    if (stat(input, &st) == 0) {
        out->has_stat = true;
        out->dev = (uint64_t)st.st_dev;
        out->ino = (uint64_t)st.st_ino;
        out->is_dir = S_ISDIR(st.st_mode) != 0;
#if defined(__linux__)
        out->dev_major = major(st.st_dev);
        out->dev_minor = minor(st.st_dev);
#endif
    }
}

static bool path_under_dir(const char *cand, const char *dir) {
    if (!cand || !dir || !cand[0] || !dir[0]) return false;
    if (strcmp(dir, "/") == 0) return cand[0] == '/';
    size_t dlen = strlen(dir);
    if (strncmp(cand, dir, dlen) != 0) return false;
    return cand[dlen] == '\0' || cand[dlen] == '/';
}

static bool path_matches_target(const char *cand, const TargetPath *t) {
    if (!cand || !cand[0]) return false;
    if (t->is_dir) {
        return path_under_dir(cand, t->real) || path_under_dir(cand, t->raw);
    }
    return strcmp(cand, t->real) == 0 || strcmp(cand, t->raw) == 0;
}

static bool is_git_name(const char *name) {
    if (!name || !name[0]) return false;
    const char *slash = strrchr(name, '/');
    const char *base = slash ? slash + 1 : name;
    return strcmp(base, "git") == 0 || strncmp(base, "git-", 4) == 0;
}

static bool arg_matches_dir(const char *arg, const char *cwd, const TargetPath *dir) {
    if (!arg || !arg[0]) return false;
    const char *val = arg;
    if (strncmp(arg, "--git-dir=", 10) == 0) {
        val = arg + 10;
    } else if (strncmp(arg, "--work-tree=", 12) == 0) {
        val = arg + 12;
    } else if (arg[0] == '-') {
        return false;
    }
    if (!val[0]) return false;

    if (val[0] == '/') {
        if (path_under_dir(val, dir->real) || path_under_dir(val, dir->raw)) {
            return true;
        }
        if (strlen(val) < PATH_MAX) {
            char resolved[PATH_MAX];
            if (realpath(val, resolved) != NULL) {
                strip_trailing_slashes(resolved);
                if (path_under_dir(resolved, dir->real)) return true;
            }
        }
        return false;
    }

    if (cwd && cwd[0] == '/') {
        size_t clen = strlen(cwd);
        size_t vlen = strlen(val);
        if (clen + 1 + vlen < PATH_MAX) {
            char joined[PATH_MAX];
            memcpy(joined, cwd, clen);
            joined[clen] = '/';
            memcpy(joined + clen + 1, val, vlen + 1);
            char resolved[PATH_MAX];
            if (realpath(joined, resolved) != NULL) {
                strip_trailing_slashes(resolved);
                if (path_under_dir(resolved, dir->real)) return true;
            }
        }
    }
    return false;
}

/* =========================================================================
 * Linux (/proc) implementation
 * ========================================================================= */
#if defined(__linux__)

static bool parse_pid_dir_name(const char *name, pid_t *out_pid) {
    if (!name || !name[0]) return false;
    unsigned long long val = 0;
    size_t len = 0;
    for (const char *p = name; *p; p++) {
        if (*p < '0' || *p > '9') return false;
        if (++len > 15) return false;
        val = val * 10ULL + (unsigned long long)(*p - '0');
    }
    if (val == 0 || val > (unsigned long long)INT_MAX) return false;
    *out_pid = (pid_t)val;
    return true;
}

static ssize_t read_small_file(const char *path, char *buf, size_t buf_sz) {
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    size_t total = 0;
    while (total + 1 < buf_sz) {
        ssize_t n = read(fd, buf + total, buf_sz - 1 - total);
        if (n < 0) {
            if (errno == EINTR) continue;
            close(fd);
            return -1;
        }
        if (n == 0) break;
        total += (size_t)n;
    }
    close(fd);
    buf[total] = '\0';
    return (ssize_t)total;
}

static void scan_git_busy_linux(const TargetPath *dir, PidList *out) {
    DIR *proc = opendir("/proc");
    if (!proc) return;

    pid_t self_pid = getpid();
    const size_t cmd_cap = 65536;
    char *cmd_buf = (char *)malloc(cmd_cap);
    if (!cmd_buf) {
        closedir(proc);
        return;
    }

    struct dirent *ent;
    while ((ent = readdir(proc)) != NULL) {
        pid_t pid = 0;
        if (!parse_pid_dir_name(ent->d_name, &pid) || pid == self_pid) continue;

        char pbuf[64];
        snprintf(pbuf, sizeof(pbuf), "/proc/%lld/comm", (long long)pid);
        char comm[64];
        ssize_t clen = read_small_file(pbuf, comm, sizeof(comm));
        if (clen <= 0) continue;
        while (clen > 0 && (comm[clen - 1] == '\n' || comm[clen - 1] == '\r')) {
            comm[--clen] = '\0';
        }
        if (!is_git_name(comm)) continue;

        char cwd[PATH_MAX];
        cwd[0] = '\0';
        snprintf(pbuf, sizeof(pbuf), "/proc/%lld/cwd", (long long)pid);
        ssize_t rlen = readlink(pbuf, cwd, sizeof(cwd) - 1);
        if (rlen > 0) {
            cwd[rlen] = '\0';
            strip_deleted_suffix(cwd);
            strip_trailing_slashes(cwd);
            if (path_under_dir(cwd, dir->real) || path_under_dir(cwd, dir->raw)) {
                pidlist_push(out, pid);
                continue;
            }
        }

        snprintf(pbuf, sizeof(pbuf), "/proc/%lld/cmdline", (long long)pid);
        ssize_t n = read_small_file(pbuf, cmd_buf, cmd_cap);
        if (n <= 0) continue;

        size_t pos = 0;
        int arg_idx = 0;
        while (pos < (size_t)n) {
            const char *arg = cmd_buf + pos;
            size_t alen = strlen(arg);
            if (arg_idx >= 1 && arg_matches_dir(arg, cwd, dir)) {
                pidlist_push(out, pid);
                break;
            }
            pos += alen + 1;
            arg_idx++;
        }
    }

    free(cmd_buf);
    closedir(proc);
}

static void scan_proc_locks_linux(const TargetPath *targets, size_t ntargets, pid_t self_pid, PidList *out) {
    FILE *fp = fopen("/proc/locks", "r");
    if (!fp) return;
    char line[512];
    while (fgets(line, sizeof(line), fp) != NULL) {
        /* Format: "<num>: <type> <mode> <access> <pid> <maj>:<min>:<ino> <start> <end>" */
        char *saveptr = NULL;
        char *tok = strtok_r(line, " \t\r\n", &saveptr);
        int idx = 0;
        long long pid_ll = -1;
        char devino[128] = "";
        while (tok != NULL) {
            if (idx == 4) {
                pid_ll = strtoll(tok, NULL, 10);
            } else if (idx == 5) {
                copy_trunc(devino, sizeof(devino), tok);
                break;
            }
            tok = strtok_r(NULL, " \t\r\n", &saveptr);
            idx++;
        }
        if (pid_ll <= 0 || (pid_t)pid_ll == self_pid || !devino[0]) continue;

        unsigned int maj = 0, min = 0;
        unsigned long long ino = 0;
        if (sscanf(devino, "%x:%x:%llu", &maj, &min, &ino) != 3) continue;

        for (size_t i = 0; i < ntargets; i++) {
            if (!targets[i].has_stat) continue;
            if (targets[i].dev_major == maj && targets[i].dev_minor == min && targets[i].ino == (uint64_t)ino) {
                char proc_dir[64];
                snprintf(proc_dir, sizeof(proc_dir), "/proc/%lld", pid_ll);
                struct stat pst;
                if (stat(proc_dir, &pst) == 0) {
                    pidlist_push(out, (pid_t)pid_ll);
                }
                break;
            }
        }
    }
    fclose(fp);
}

static void scan_open_linux(const TargetPath *targets, size_t ntargets, bool check_locks, PidList *out) {
    pid_t self_pid = getpid();
    if (check_locks) {
        scan_proc_locks_linux(targets, ntargets, self_pid, out);
    }

    bool any_dir = false;
    bool any_needs_link = false;
    for (size_t i = 0; i < ntargets; i++) {
        if (targets[i].is_dir) any_dir = true;
        if (!targets[i].has_stat || targets[i].is_dir) any_needs_link = true;
    }

    DIR *proc = opendir("/proc");
    if (!proc) return;

    struct dirent *ent;
    while ((ent = readdir(proc)) != NULL) {
        pid_t pid = 0;
        if (!parse_pid_dir_name(ent->d_name, &pid) || pid == self_pid) continue;

        char pbuf[64];
        snprintf(pbuf, sizeof(pbuf), "/proc/%lld/fd", (long long)pid);
        DIR *fddir = opendir(pbuf);
        bool matched = false;

        if (fddir) {
            int dfd = dirfd(fddir);
            struct dirent *fent;
            while (!matched && (fent = readdir(fddir)) != NULL) {
                if (fent->d_name[0] == '.') continue;

                struct stat fst;
                bool have_fst = (dfd >= 0 && fstatat(dfd, fent->d_name, &fst, 0) == 0);
                if (have_fst) {
                    for (size_t i = 0; i < ntargets; i++) {
                        if (targets[i].has_stat && !targets[i].is_dir &&
                            (uint64_t)fst.st_dev == targets[i].dev &&
                            (uint64_t)fst.st_ino == targets[i].ino) {
                            matched = true;
                            break;
                        }
                    }
                }
                if (!matched && any_needs_link && dfd >= 0) {
                    char linkbuf[PATH_MAX];
                    ssize_t rlen = readlinkat(dfd, fent->d_name, linkbuf, sizeof(linkbuf) - 1);
                    if (rlen > 0) {
                        linkbuf[rlen] = '\0';
                        strip_deleted_suffix(linkbuf);
                        strip_trailing_slashes(linkbuf);
                        for (size_t i = 0; i < ntargets; i++) {
                            if (path_matches_target(linkbuf, &targets[i])) {
                                matched = true;
                                break;
                            }
                        }
                    }
                }
            }
            closedir(fddir);
        }

        if (!matched && any_dir) {
            char cwd[PATH_MAX];
            snprintf(pbuf, sizeof(pbuf), "/proc/%lld/cwd", (long long)pid);
            ssize_t rlen = readlink(pbuf, cwd, sizeof(cwd) - 1);
            if (rlen > 0) {
                cwd[rlen] = '\0';
                strip_deleted_suffix(cwd);
                strip_trailing_slashes(cwd);
                for (size_t i = 0; i < ntargets; i++) {
                    if (targets[i].is_dir && path_matches_target(cwd, &targets[i])) {
                        matched = true;
                        break;
                    }
                }
            }
        }

        if (matched) {
            pidlist_push(out, pid);
        }
    }

    closedir(proc);
}

static void scan_top_mem_linux(ProcMemList *out) {
    long page_sz = sysconf(_SC_PAGESIZE);
    if (page_sz <= 0) page_sz = 4096;

    DIR *proc = opendir("/proc");
    if (!proc) return;

    struct dirent *ent;
    while ((ent = readdir(proc)) != NULL) {
        pid_t pid = 0;
        if (!parse_pid_dir_name(ent->d_name, &pid)) continue;

        char pbuf[64];
        snprintf(pbuf, sizeof(pbuf), "/proc/%lld/stat", (long long)pid);
        char sbuf[2048];
        ssize_t n = read_small_file(pbuf, sbuf, sizeof(sbuf));
        if (n <= 0) continue;

        char *lparen = strchr(sbuf, '(');
        char *rparen = strrchr(sbuf, ')');
        if (!lparen || !rparen || rparen <= lparen) continue;

        ProcMem pm;
        memset(&pm, 0, sizeof(pm));
        pm.pid = pid;

        size_t clen = (size_t)(rparen - lparen - 1);
        if (clen >= sizeof(pm.comm)) clen = sizeof(pm.comm) - 1;
        memcpy(pm.comm, lparen + 1, clen);
        pm.comm[clen] = '\0';

        /* Tokens after ") ": 0=state, 1=ppid, ..., 21=rss (pages). */
        const char *p = rparen + 1;
        int tok_idx = 0;
        long long ppid_ll = 0;
        long long rss_pages = 0;
        while (*p) {
            while (*p == ' ' || *p == '\t') p++;
            if (!*p || *p == '\n') break;
            const char *start = p;
            while (*p && *p != ' ' && *p != '\t' && *p != '\n') p++;
            if (tok_idx == 1) {
                ppid_ll = strtoll(start, NULL, 10);
            } else if (tok_idx == 21) {
                rss_pages = strtoll(start, NULL, 10);
                break;
            }
            tok_idx++;
        }

        pm.ppid = (pid_t)(ppid_ll > 0 ? ppid_ll : 0);
        pm.rss_bytes = (rss_pages > 0) ? (uint64_t)rss_pages * (uint64_t)page_sz : 0ULL;
        procmem_push(out, &pm);
    }

    closedir(proc);
}

/* =========================================================================
 * macOS (Darwin <libproc.h> + KERN_PROCARGS2) implementation
 * ========================================================================= */
#elif defined(__APPLE__)

static pid_t *darwin_list_pids(int *out_count) {
    *out_count = 0;
    int bytes = proc_listpids(PROC_ALL_PIDS, 0, NULL, 0);
    if (bytes <= 0) return NULL;
    int alloc_bytes = bytes * 2;
    if (alloc_bytes < 4096) alloc_bytes = 4096;
    pid_t *pids = (pid_t *)malloc((size_t)alloc_bytes);
    if (!pids) return NULL;
    int got = proc_listpids(PROC_ALL_PIDS, 0, pids, alloc_bytes);
    if (got <= 0) {
        free(pids);
        return NULL;
    }
    *out_count = got / (int)sizeof(pid_t);
    return pids;
}

static void scan_git_busy_darwin(const TargetPath *dir, PidList *out) {
    int npids = 0;
    pid_t *pids = darwin_list_pids(&npids);
    if (!pids) return;

    int argmax = 0;
    size_t argmax_sz = sizeof(argmax);
    int mib_max[2] = {CTL_KERN, KERN_ARGMAX};
    if (sysctl(mib_max, 2, &argmax, &argmax_sz, NULL, 0) != 0 || argmax <= 0 || argmax > 262144) {
        argmax = 65536;
    }
    char *argbuf = (char *)malloc((size_t)argmax);
    if (!argbuf) {
        free(pids);
        return;
    }

    pid_t self_pid = getpid();
    for (int i = 0; i < npids; i++) {
        pid_t pid = pids[i];
        if (pid <= 0 || pid == self_pid) continue;

        struct proc_bsdinfo bsd;
        if (proc_pidinfo(pid, PROC_PIDTBSDINFO, 0, &bsd, (int)sizeof(bsd)) != (int)sizeof(bsd)) {
            continue;
        }
        if (!is_git_name(bsd.pbi_name) && !is_git_name(bsd.pbi_comm)) {
            continue;
        }

        char cwd[PATH_MAX];
        cwd[0] = '\0';
        struct proc_vnodepathinfo vpi;
        if (proc_pidinfo(pid, PROC_PIDVNODEPATHINFO, 0, &vpi, (int)sizeof(vpi)) == (int)sizeof(vpi)) {
            copy_trunc(cwd, sizeof(cwd), vpi.pvi_cdir.vip_path);
            strip_trailing_slashes(cwd);
            if (path_under_dir(cwd, dir->real) || path_under_dir(cwd, dir->raw)) {
                pidlist_push(out, pid);
                continue;
            }
        }

        int mib[3] = {CTL_KERN, KERN_PROCARGS2, pid};
        size_t len = (size_t)argmax;
        if (sysctl(mib, 3, argbuf, &len, NULL, 0) != 0 || len < sizeof(int)) {
            continue;
        }
        int argc_p = 0;
        memcpy(&argc_p, argbuf, sizeof(int));
        if (argc_p <= 1) continue;

        size_t pos = sizeof(int);
        /* Skip exec_path (NUL-terminated) and any padding NUL bytes. */
        while (pos < len && argbuf[pos] != '\0') pos++;
        while (pos < len && argbuf[pos] == '\0') pos++;

        for (int a = 0; a < argc_p && pos < len; a++) {
            const char *arg = argbuf + pos;
            size_t alen = strnlen(arg, len - pos);
            if (pos + alen >= len) break;
            if (a >= 1 && arg_matches_dir(arg, cwd, dir)) {
                pidlist_push(out, pid);
                break;
            }
            pos += alen + 1;
        }
    }

    free(argbuf);
    free(pids);
}

static void scan_open_darwin(const TargetPath *targets, size_t ntargets, PidList *out) {
    int npids = 0;
    pid_t *pids = darwin_list_pids(&npids);
    if (!pids) return;

    bool any_dir = false;
    for (size_t i = 0; i < ntargets; i++) {
        if (targets[i].is_dir) any_dir = true;
    }

    struct proc_fdinfo *fds = NULL;
    int fds_cap_bytes = 0;
    pid_t self_pid = getpid();

    for (int i = 0; i < npids; i++) {
        pid_t pid = pids[i];
        if (pid <= 0 || pid == self_pid) continue;

        bool matched = false;
        int needed = proc_pidinfo(pid, PROC_PIDLISTFDS, 0, NULL, 0);
        if (needed > 0) {
            if (needed > fds_cap_bytes) {
                int ncap = needed * 2;
                struct proc_fdinfo *nfds = (struct proc_fdinfo *)realloc(fds, (size_t)ncap);
                if (!nfds) continue;
                fds = nfds;
                fds_cap_bytes = ncap;
            }
            int got = proc_pidinfo(pid, PROC_PIDLISTFDS, 0, fds, fds_cap_bytes);
            int nfds = got / (int)sizeof(struct proc_fdinfo);
            for (int f = 0; f < nfds && !matched; f++) {
                if (fds[f].proc_fdtype != PROX_FDTYPE_VNODE) continue;
                struct vnode_fdinfowithpath vfi;
                if (proc_pidfdinfo(pid, fds[f].proc_fd, PROC_PIDFDVNODEPATHINFO, &vfi, (int)sizeof(vfi)) <= 0) {
                    continue;
                }
                uint64_t fdev = (uint64_t)vfi.pvip.vip_vi.vi_stat.vst_dev;
                uint64_t fino = (uint64_t)vfi.pvip.vip_vi.vi_stat.vst_ino;
                char fpath[PATH_MAX];
                copy_trunc(fpath, sizeof(fpath), vfi.pvip.vip_path);
                strip_trailing_slashes(fpath);

                for (size_t t = 0; t < ntargets; t++) {
                    if (targets[t].has_stat && !targets[t].is_dir &&
                        fdev == targets[t].dev && fino == targets[t].ino) {
                        matched = true;
                        break;
                    }
                    if (path_matches_target(fpath, &targets[t])) {
                        matched = true;
                        break;
                    }
                }
            }
        }

        if (!matched && any_dir) {
            struct proc_vnodepathinfo vpi;
            if (proc_pidinfo(pid, PROC_PIDVNODEPATHINFO, 0, &vpi, (int)sizeof(vpi)) == (int)sizeof(vpi)) {
                char cwd[PATH_MAX];
                copy_trunc(cwd, sizeof(cwd), vpi.pvi_cdir.vip_path);
                strip_trailing_slashes(cwd);
                for (size_t t = 0; t < ntargets; t++) {
                    if (targets[t].is_dir && path_matches_target(cwd, &targets[t])) {
                        matched = true;
                        break;
                    }
                }
            }
        }

        if (matched) {
            pidlist_push(out, pid);
        }
    }

    free(fds);
    free(pids);
}

static void scan_top_mem_darwin(ProcMemList *out) {
    int npids = 0;
    pid_t *pids = darwin_list_pids(&npids);
    if (!pids) return;

    for (int i = 0; i < npids; i++) {
        pid_t pid = pids[i];
        if (pid <= 0) continue;

        struct proc_taskallinfo tai;
        if (proc_pidinfo(pid, PROC_PIDTASKALLINFO, 0, &tai, (int)sizeof(tai)) != (int)sizeof(tai)) {
            continue;
        }
        ProcMem pm;
        memset(&pm, 0, sizeof(pm));
        pm.pid = pid;
        pm.ppid = (pid_t)tai.pbsd.pbi_ppid;
        pm.rss_bytes = (uint64_t)tai.ptinfo.pti_resident_size;
        const char *name = tai.pbsd.pbi_name[0] ? tai.pbsd.pbi_name : tai.pbsd.pbi_comm;
        copy_trunc(pm.comm, sizeof(pm.comm), name);
        procmem_push(out, &pm);
    }

    free(pids);
}

#endif

/* ---------- subcommand dispatch ---------- */

static int cmd_git_busy(int argc, char **argv) {
    if (argc < 3 || !argv[2][0]) {
        fprintf(stderr, "usage: siso-proc-probe git-busy <dir>\n");
        return 2;
    }
    TargetPath dir;
    normalize_target(argv[2], &dir);

    PidList pids;
    pidlist_init(&pids);
#if defined(__linux__)
    scan_git_busy_linux(&dir, &pids);
#elif defined(__APPLE__)
    scan_git_busy_darwin(&dir, &pids);
#endif
    pidlist_sort_unique(&pids);
    print_pids_json("busy", &pids);
    pidlist_free(&pids);
    return 0;
}

static int cmd_open_or_lock(int argc, char **argv, const char *bool_key, bool check_locks) {
    if (argc < 3) {
        fprintf(stderr, "usage: siso-proc-probe %s <path> [<path2> ...]\n", argv[1]);
        return 2;
    }
    size_t ntargets = (size_t)(argc - 2);
    TargetPath *targets = (TargetPath *)calloc(ntargets, sizeof(TargetPath));
    if (!targets) return 1;
    for (size_t i = 0; i < ntargets; i++) {
        normalize_target(argv[2 + i], &targets[i]);
    }

    PidList pids;
    pidlist_init(&pids);
#if defined(__linux__)
    scan_open_linux(targets, ntargets, check_locks, &pids);
#elif defined(__APPLE__)
    (void)check_locks;
    scan_open_darwin(targets, ntargets, &pids);
#else
    (void)check_locks;
#endif
    pidlist_sort_unique(&pids);
    print_pids_json(bool_key, &pids);
    pidlist_free(&pids);
    free(targets);
    return 0;
}

static int cmd_top_mem(int argc, char **argv) {
    size_t limit = 15;
    for (int i = 2; i < argc; i++) {
        if ((strcmp(argv[i], "--limit") == 0 || strcmp(argv[i], "-n") == 0) && i + 1 < argc) {
            long long v = strtoll(argv[++i], NULL, 10);
            if (v < 1) v = 1;
            if (v > 10000) v = 10000;
            limit = (size_t)v;
        } else if (strncmp(argv[i], "--limit=", 8) == 0) {
            long long v = strtoll(argv[i] + 8, NULL, 10);
            if (v < 1) v = 1;
            if (v > 10000) v = 10000;
            limit = (size_t)v;
        } else {
            fprintf(stderr, "usage: siso-proc-probe top-mem [--limit N]\n");
            return 2;
        }
    }

    ProcMemList list;
    procmem_init(&list);
#if defined(__linux__)
    scan_top_mem_linux(&list);
#elif defined(__APPLE__)
    scan_top_mem_darwin(&list);
#endif
    if (list.len > 1) {
        qsort(list.items, list.len, sizeof(ProcMem), cmp_procmem_desc);
    }

    size_t count = list.len < limit ? list.len : limit;
    printf("{\"count\":%zu,\"total_procs\":%zu,\"processes\":[", count, list.len);
    for (size_t i = 0; i < count; i++) {
        const ProcMem *pm = &list.items[i];
        double rss_mb = (double)pm->rss_bytes / (1024.0 * 1024.0);
        if (i > 0) putchar(',');
        printf("{\"pid\":%lld,\"ppid\":%lld,\"rss_bytes\":%llu,\"rss_mb\":%.2f,\"comm\":",
               (long long)pm->pid,
               (long long)pm->ppid,
               (unsigned long long)pm->rss_bytes,
               rss_mb);
        print_json_string(pm->comm);
        putchar('}');
    }
    puts("]}");

    procmem_free(&list);
    return 0;
}

static void print_usage(FILE *fp) {
    fprintf(fp,
            "usage: siso-proc-probe <command> [args...]\n"
            "  --version                print version\n"
            "  git-busy <dir>           check if any git process uses <dir>\n"
            "  open-by <path> [...]     list live PIDs with <path> open\n"
            "  lock-holder <path> [...] list live PIDs holding <path> open or locked\n"
            "  top-mem [--limit 15]     list top RSS processes as JSON\n");
}

int main(int argc, char **argv) {
    if (argc < 2) {
        print_usage(stderr);
        return 2;
    }
    const char *cmd = argv[1];
    if (strcmp(cmd, "--version") == 0 || strcmp(cmd, "-V") == 0) {
        puts(PROBE_VERSION);
        return 0;
    }
    if (strcmp(cmd, "--help") == 0 || strcmp(cmd, "-h") == 0) {
        print_usage(stdout);
        return 0;
    }
    if (strcmp(cmd, "git-busy") == 0) {
        return cmd_git_busy(argc, argv);
    }
    if (strcmp(cmd, "open-by") == 0) {
        return cmd_open_or_lock(argc, argv, "open", false);
    }
    if (strcmp(cmd, "lock-holder") == 0) {
        return cmd_open_or_lock(argc, argv, "held", true);
    }
    if (strcmp(cmd, "top-mem") == 0) {
        return cmd_top_mem(argc, argv);
    }
    fprintf(stderr, "siso-proc-probe: unknown command '%s'\n", cmd);
    print_usage(stderr);
    return 2;
}
