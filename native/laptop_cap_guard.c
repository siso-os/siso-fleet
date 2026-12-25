#define _POSIX_C_SOURCE 200809L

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
#include <time.h>
#include <unistd.h>

#define GUARD_VERSION "laptop-cap-guard 1.0"
#define MIB (1024ULL * 1024ULL)
#define MAX_WALK_DEPTH 32

static const char *const DOC =
    "laptop-cap-guard: when the laptop's apps stall on memory, end the agents' biggest PROCESS, never an agent's session.\n"
    "\n"
    "  laptop-cap-guard run            loop (the systemd user service agent-oom-guard.service)\n"
    "  laptop-cap-guard pick           print the process it would end now, end nothing\n"
    "  laptop-cap-guard --version      print version\n"
    "Settings (env): LAPTOP_CAP_GUARD_PRESSURE=25 (percent), _TICKS=3, _INTERVAL=2, _FLOOR_MB=400, _NEAR_CAP=0.85, _COOLDOWN=6\n"
    "Tests and drills: LAPTOP_CAP_CGROUP (cgroup root), LAPTOP_CAP_GUARD_WATCH (cgroup whose stall is read, default app.slice),\n"
    "LAPTOP_CAP_GUARD_AGENTS (the agents' slice, relative to the root), LAPTOP_CAP_GUARD_PROC (/proc), LAPTOP_CAP_GUARD_DRY=1.\n";

/* Exact protected agent process prefixes from bin/laptop-cap-guard: MAINS = ("claude", "codex") */
static const char *const PROTECTED_PREFIXES[] = {
    "claude",
    "codex",
};

typedef struct {
    char watch_dir[PATH_MAX];
    char agents_dir[PATH_MAX];
    char proc_dir[PATH_MAX];
    char log_path[PATH_MAX];
    double pressure;
    int ticks;
    double interval;
    uint64_t floor_bytes;
    double near_cap;
    double cooldown;
    bool dry;
    pid_t self_pid;
} Config;

typedef struct {
    bool found;
    pid_t pid;
    uint64_t bytes;
    char comm[128];
} Victim;

static volatile sig_atomic_t g_stop = 0;

static void on_signal(int sig) {
    (void)sig;
    g_stop = 1;
}

static bool env_double(const char *name, double def, double *out) {
    const char *v = getenv(name);
    if (!v || !*v) {
        *out = def;
        return true;
    }
    char *end = NULL;
    double d = strtod(v, &end);
    if (end == v || *end != '\0') {
        *out = def;
        return false;
    }
    *out = d;
    return true;
}

static int env_int(const char *name, int def) {
    const char *v = getenv(name);
    if (!v || !*v) return def;
    char *end = NULL;
    long n = strtol(v, &end, 10);
    if (end == v || *end != '\0') return def;
    return (int)n;
}

static uint64_t env_u64(const char *name, uint64_t def) {
    const char *v = getenv(name);
    if (!v || !*v) return def;
    char *end = NULL;
    unsigned long long n = strtoull(v, &end, 10);
    if (end == v || *end != '\0') return def;
    return (uint64_t)n;
}

static void join_path(char *dst, size_t dst_sz, const char *base, const char *rel) {
    if (!rel || !*rel) {
        snprintf(dst, dst_sz, "%s", base);
    } else if (rel[0] == '/') {
        snprintf(dst, dst_sz, "%s", rel);
    } else {
        size_t blen = strlen(base);
        if (blen > 0 && base[blen - 1] == '/') {
            snprintf(dst, dst_sz, "%s%s", base, rel);
        } else {
            snprintf(dst, dst_sz, "%s/%s", base, rel);
        }
    }
}

static void load_config(Config *cfg) {
    memset(cfg, 0, sizeof(*cfg));
    uid_t uid = getuid();
    char default_root[PATH_MAX];
    snprintf(default_root, sizeof(default_root),
             "/sys/fs/cgroup/user.slice/user-%u.slice/user@%u.service",
             (unsigned)uid, (unsigned)uid);

    const char *root = getenv("LAPTOP_CAP_CGROUP");
    if (!root) root = default_root;

    const char *watch_rel = getenv("LAPTOP_CAP_GUARD_WATCH");
    if (!watch_rel) watch_rel = "app.slice";
    join_path(cfg->watch_dir, sizeof(cfg->watch_dir), root, watch_rel);

    const char *agents_rel = getenv("LAPTOP_CAP_GUARD_AGENTS");
    if (!agents_rel) agents_rel = "app.slice/app-t3code.slice/app-t3code-agents.slice";
    join_path(cfg->agents_dir, sizeof(cfg->agents_dir), root, agents_rel);

    const char *proc = getenv("LAPTOP_CAP_GUARD_PROC");
    if (!proc) proc = "/proc";
    snprintf(cfg->proc_dir, sizeof(cfg->proc_dir), "%s", proc);

    const char *home = getenv("HOME");
    if (!home || !*home) home = ".";
    snprintf(cfg->log_path, sizeof(cfg->log_path), "%s/.local/state/machines/laptop-feel.log", home);

    env_double("LAPTOP_CAP_GUARD_PRESSURE", 25.0, &cfg->pressure);
    cfg->ticks = env_int("LAPTOP_CAP_GUARD_TICKS", 3);
    env_double("LAPTOP_CAP_GUARD_INTERVAL", 2.0, &cfg->interval);
    cfg->floor_bytes = env_u64("LAPTOP_CAP_GUARD_FLOOR_MB", 400ULL) * MIB;
    env_double("LAPTOP_CAP_GUARD_NEAR_CAP", 0.85, &cfg->near_cap);
    env_double("LAPTOP_CAP_GUARD_COOLDOWN", 6.0, &cfg->cooldown);
    const char *dry = getenv("LAPTOP_CAP_GUARD_DRY");
    cfg->dry = (dry != NULL && strcmp(dry, "1") == 0);
    cfg->self_pid = getpid();
}

static bool is_protected_comm(const char *comm) {
    size_t count = sizeof(PROTECTED_PREFIXES) / sizeof(PROTECTED_PREFIXES[0]);
    for (size_t i = 0; i < count; i++) {
        size_t len = strlen(PROTECTED_PREFIXES[i]);
        if (strncmp(comm, PROTECTED_PREFIXES[i], len) == 0) {
            return true;
        }
    }
    return false;
}

static int full_stall_us(const char *watch_dir, uint64_t *out_us) {
    char path[PATH_MAX];
    join_path(path, sizeof(path), watch_dir, "memory.pressure");
    FILE *f = fopen(path, "r");
    if (!f) return -1;

    char line[512];
    int rc = -1;
    while (fgets(line, sizeof(line), f)) {
        if (strncmp(line, "full ", 5) != 0) continue;
        const char *p = strstr(line, "total=");
        if (p) {
            p += 6;
            char *end = NULL;
            unsigned long long val = strtoull(p, &end, 10);
            if (end != p) {
                *out_us = (uint64_t)val;
                rc = 0;
                break;
            }
        }
    }
    fclose(f);
    return rc;
}

static bool read_proc_info(const char *proc_dir, pid_t pid, char *comm_out, size_t comm_sz, uint64_t *bytes_out) {
    char path[PATH_MAX + 64];
    int pn = snprintf(path, sizeof(path), "%s/%ld/comm", proc_dir, (long)pid);
    if (pn < 0 || (size_t)pn >= sizeof(path)) return false;
    FILE *f = fopen(path, "r");
    if (!f) return false;
    if (!fgets(comm_out, (int)comm_sz, f)) {
        fclose(f);
        return false;
    }
    fclose(f);

    /* Strip leading/trailing whitespace matching Python .strip() */
    size_t len = strlen(comm_out);
    while (len > 0 && isspace((unsigned char)comm_out[len - 1])) {
        comm_out[--len] = '\0';
    }
    size_t lead = 0;
    while (comm_out[lead] && isspace((unsigned char)comm_out[lead])) {
        lead++;
    }
    if (lead > 0) {
        memmove(comm_out, comm_out + lead, strlen(comm_out + lead) + 1);
    }

    pn = snprintf(path, sizeof(path), "%s/%ld/status", proc_dir, (long)pid);
    if (pn < 0 || (size_t)pn >= sizeof(path)) return false;
    f = fopen(path, "r");
    if (!f) return false;

    uint64_t kb = 0;
    char line[512];
    while (fgets(line, sizeof(line), f)) {
        const char *val_str = NULL;
        if (strncmp(line, "RssAnon:", 8) == 0) {
            val_str = line + 8;
        } else if (strncmp(line, "VmSwap:", 7) == 0) {
            val_str = line + 7;
        }
        if (val_str) {
            while (*val_str && isspace((unsigned char)*val_str)) val_str++;
            char *end = NULL;
            unsigned long long n = strtoull(val_str, &end, 10);
            if (end != val_str) {
                kb += (uint64_t)n;
            }
        }
    }
    fclose(f);
    *bytes_out = kb * 1024ULL;
    return true;
}

static void read_cmdline(const char *proc_dir, pid_t pid, char *out, size_t out_sz) {
    out[0] = '\0';
    char path[PATH_MAX + 64];
    int pn = snprintf(path, sizeof(path), "%s/%ld/cmdline", proc_dir, (long)pid);
    if (pn < 0 || (size_t)pn >= sizeof(path)) return;
    FILE *f = fopen(path, "rb");
    if (!f) return;

    char raw[512];
    size_t n = fread(raw, 1, sizeof(raw) - 1, f);
    fclose(f);
    for (size_t i = 0; i < n; i++) {
        if (raw[i] == '\0') raw[i] = ' ';
    }
    raw[n] = '\0';

    size_t start = 0;
    while (start < n && isspace((unsigned char)raw[start])) start++;
    size_t end = n;
    while (end > start && isspace((unsigned char)raw[end - 1])) end--;

    size_t len = end - start;
    if (len > 120) len = 120;
    if (len >= out_sz) len = out_sz - 1;
    memcpy(out, raw + start, len);
    out[len] = '\0';
}

static void scan_procs_file(const Config *cfg, const char *procs_path, Victim *best) {
    FILE *f = fopen(procs_path, "r");
    if (!f) return;
    long pid_val = 0;
    while (fscanf(f, "%ld", &pid_val) == 1) {
        pid_t pid = (pid_t)pid_val;
        if (pid <= 0 || pid == cfg->self_pid) continue;
        char comm[128];
        uint64_t bytes = 0;
        if (!read_proc_info(cfg->proc_dir, pid, comm, sizeof(comm), &bytes)) continue;
        if (is_protected_comm(comm)) continue;
        if (!best->found || bytes > best->bytes) {
            best->found = true;
            best->pid = pid;
            best->bytes = bytes;
            snprintf(best->comm, sizeof(best->comm), "%s", comm);
        }
    }
    fclose(f);
}

static void walk_agents(const Config *cfg, const char *dir_path, int depth, Victim *best) {
    if (depth > MAX_WALK_DEPTH) return;
    DIR *dp = opendir(dir_path);
    if (!dp) return;

    struct dirent *ent;
    while ((ent = readdir(dp)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0) continue;
        char child[PATH_MAX];
        join_path(child, sizeof(child), dir_path, ent->d_name);
        if (strcmp(ent->d_name, "cgroup.procs") == 0) {
            scan_procs_file(cfg, child, best);
            continue;
        }
        struct stat st;
        if (lstat(child, &st) == 0 && S_ISDIR(st.st_mode)) {
            walk_agents(cfg, child, depth + 1, best);
        }
    }
    closedir(dp);
}

static Victim pick_victim(const Config *cfg) {
    Victim best;
    memset(&best, 0, sizeof(best));
    walk_agents(cfg, cfg->agents_dir, 0, &best);
    return best;
}

static void agents_use(const Config *cfg, uint64_t *cur_out, bool *has_cap_out, uint64_t *cap_out) {
    *cur_out = 0;
    *has_cap_out = false;
    *cap_out = 0;

    char p_cur[PATH_MAX];
    char p_max[PATH_MAX];
    join_path(p_cur, sizeof(p_cur), cfg->agents_dir, "memory.current");
    join_path(p_max, sizeof(p_max), cfg->agents_dir, "memory.max");

    FILE *fc = fopen(p_cur, "r");
    if (!fc) return;
    unsigned long long cur_val = 0;
    int got_cur = fscanf(fc, "%llu", &cur_val);
    fclose(fc);
    if (got_cur != 1) return;

    FILE *fm = fopen(p_max, "r");
    if (!fm) return;
    char mbuf[64];
    if (!fgets(mbuf, sizeof(mbuf), fm)) {
        fclose(fm);
        return;
    }
    fclose(fm);

    size_t len = strlen(mbuf);
    while (len > 0 && isspace((unsigned char)mbuf[len - 1])) mbuf[--len] = '\0';
    *cur_out = (uint64_t)cur_val;
    if (strcmp(mbuf, "max") == 0) {
        *has_cap_out = false;
    } else {
        char *end = NULL;
        unsigned long long cap_val = strtoull(mbuf, &end, 10);
        if (end != mbuf && *end == '\0') {
            *has_cap_out = true;
            *cap_out = (uint64_t)cap_val;
        }
    }
}

static bool worth_ending(const Config *cfg, const Victim *v) {
    if (!v->found) return false;
    uint64_t cur = 0;
    bool has_cap = false;
    uint64_t cap = 0;
    agents_use(cfg, &cur, &has_cap, &cap);
    if (v->bytes >= cfg->floor_bytes) return true;
    if (has_cap && (double)cur >= cfg->near_cap * (double)cap && v->bytes > 0) return true;
    return false;
}

static void mkdir_p(const char *path) {
    char tmp[PATH_MAX];
    snprintf(tmp, sizeof(tmp), "%s", path);
    for (char *p = tmp + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            (void)mkdir(tmp, 0755);
            *p = '/';
        }
    }
    (void)mkdir(tmp, 0755);
}

static void log_event(const Config *cfg, const char *msg) {
    time_t now = time(NULL);
    struct tm gmt;
    char ts[32] = "1970-01-01T00:00:00Z";
    if (gmtime_r(&now, &gmt) != NULL) {
        strftime(ts, sizeof(ts), "%Y-%m-%dT%H:%M:%SZ", &gmt);
    }

    char parent[PATH_MAX];
    snprintf(parent, sizeof(parent), "%s", cfg->log_path);
    char *slash = strrchr(parent, '/');
    if (slash && slash != parent) {
        *slash = '\0';
        mkdir_p(parent);
    }

    int fd = open(cfg->log_path, O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (fd >= 0) {
        FILE *f = fdopen(fd, "a");
        if (f) {
            fprintf(f, "%s\nGUARD %s\n", ts, msg);
            fclose(f);
        } else {
            close(fd);
        }
    }

    printf("laptop-cap-guard: %s\n", msg);
    fflush(stdout);
}

static void format_py_repr(const char *src, char *dst, size_t dst_sz) {
    size_t j = 0;
    if (dst_sz < 3) {
        if (dst_sz > 0) dst[0] = '\0';
        return;
    }
    dst[j++] = '\'';
    for (size_t i = 0; src[i] != '\0' && j + 4 < dst_sz; i++) {
        unsigned char c = (unsigned char)src[i];
        if (c == '\\' || c == '\'') {
            dst[j++] = '\\';
            dst[j++] = (char)c;
        } else if (c == '\n') {
            dst[j++] = '\\';
            dst[j++] = 'n';
        } else if (c == '\r') {
            dst[j++] = '\\';
            dst[j++] = 'r';
        } else if (c == '\t') {
            dst[j++] = '\\';
            dst[j++] = 't';
        } else {
            dst[j++] = (char)c;
        }
    }
    dst[j++] = '\'';
    dst[j] = '\0';
}

static void end_victim(const Config *cfg, const Victim *v, double share) {
    char cmd[128];
    char cmd_repr[280];
    read_cmdline(cfg->proc_dir, v->pid, cmd, sizeof(cmd));
    format_py_repr(cmd, cmd_repr, sizeof(cmd_repr));

    char msg[640];
    snprintf(msg, sizeof(msg),
             "app.slice fully stalled on memory %.0f%% of the last %.0f s; ended %s (pid %ld, %llu MB) %s, its agent's session lives",
             share,
             (double)cfg->ticks * cfg->interval,
             v->comm,
             (long)v->pid,
             (unsigned long long)(v->bytes / MIB),
             cmd_repr);

    if (cfg->dry) {
        char dry_msg[700];
        snprintf(dry_msg, sizeof(dry_msg), "DRY RUN, would have %s", msg);
        log_event(cfg, dry_msg);
        return;
    }

    if (kill(v->pid, SIGKILL) != 0) {
        if (errno == ESRCH) return;
    }
    log_event(cfg, msg);
}

static void sleep_seconds(double secs) {
    if (secs <= 0.0 || g_stop) return;
    struct timespec req;
    req.tv_sec = (time_t)secs;
    req.tv_nsec = (long)((secs - (double)req.tv_sec) * 1e9);
    if (req.tv_nsec < 0) req.tv_nsec = 0;
    if (req.tv_nsec >= 1000000000L) {
        req.tv_sec += 1;
        req.tv_nsec -= 1000000000L;
    }
    while (!g_stop && nanosleep(&req, &req) == -1 && errno == EINTR) {
        /* continue sleeping unless stop requested */
    }
}

static int run_daemon(const Config *cfg) {
    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);

    uint64_t prev = 0;
    if (full_stall_us(cfg->watch_dir, &prev) != 0) {
        fprintf(stderr, "laptop-cap-guard: failed to read %s/memory.pressure\n", cfg->watch_dir);
        return 1;
    }

    int over = 0;
    while (!g_stop) {
        sleep_seconds(cfg->interval);
        if (g_stop) break;

        uint64_t now = 0;
        if (full_stall_us(cfg->watch_dir, &now) != 0) {
            fprintf(stderr, "laptop-cap-guard: failed to read %s/memory.pressure\n", cfg->watch_dir);
            return 1;
        }
        double delta = (now >= prev) ? (double)(now - prev) : 0.0;
        double denom = (cfg->interval > 0.0) ? (cfg->interval * 1e6) : 1.0;
        double share = 100.0 * delta / denom;
        prev = now;

        over = (share >= cfg->pressure) ? (over + 1) : 0;
        if (over >= cfg->ticks) {
            Victim v = pick_victim(cfg);
            if (worth_ending(cfg, &v)) {
                end_victim(cfg, &v, share);
                over = 0;
                sleep_seconds(cfg->cooldown);
                if (g_stop) break;
                if (full_stall_us(cfg->watch_dir, &prev) != 0) {
                    return 1;
                }
            }
        }
    }
    return 0;
}

int main(int argc, char **argv) {
    const char *cmd = (argc > 1) ? argv[1] : "run";

    if (strcmp(cmd, "--version") == 0) {
        puts(GUARD_VERSION);
        return 0;
    }

    Config cfg;
    load_config(&cfg);

    if (strcmp(cmd, "run") == 0) {
        return run_daemon(&cfg);
    }

    if (strcmp(cmd, "pick") == 0) {
        Victim v = pick_victim(&cfg);
        if (!v.found) {
            puts("nothing to end");
        } else {
            bool worth = worth_ending(&cfg, &v);
            printf("%s pid %ld %llu MB; worth ending: %s\n",
                   v.comm,
                   (long)v.pid,
                   (unsigned long long)(v.bytes / MIB),
                   worth ? "True" : "False");
        }
        return 0;
    }

    fputs(DOC, stderr);
    return 1;
}
