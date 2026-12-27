#define _GNU_SOURCE
#include <dirent.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/pidfd.h>
#include <sys/prctl.h>
#include <sys/signalfd.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static const int signals[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGWINCH, SIGCHLD};
#define SIGNAL_COUNT (sizeof(signals) / sizeof(signals[0]))
#define REQUIRED_SEALS (F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_WRITE | F_SEAL_SEAL)

struct supervisor_resources {
    const char *cleanup_dir;
    int *hold_fds;
    size_t hold_fd_count;
    pid_t *reap_pids;
    size_t reap_pid_count;
};

static void set_handlers(void (*handler)(int))
{
    struct sigaction action = {.sa_handler = handler};
    sigemptyset(&action.sa_mask);
    for (size_t i = 0; i < SIGNAL_COUNT; i++)
        if (sigaction(signals[i], &action, NULL) < 0)
            err(1, "sigaction");
}

static void die_with_parent(pid_t parent)
{
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0)
        err(1, "prctl(PR_SET_PDEATHSIG)");
    if (getppid() != parent)
        _exit(128 + SIGKILL);
}

static void append_int(int **items, size_t *count, int value)
{
    for (size_t i = 0; i < *count; i++)
        if ((*items)[i] == value)
            return;
    int *grown = realloc(*items, (*count + 1) * sizeof(**items));
    if (!grown)
        err(1, "realloc");
    grown[*count] = value;
    *items = grown;
    (*count)++;
}

static void append_pid(pid_t **items, size_t *count, pid_t value)
{
    for (size_t i = 0; i < *count; i++)
        if ((*items)[i] == value)
            return;
    pid_t *grown = realloc(*items, (*count + 1) * sizeof(**items));
    if (!grown)
        err(1, "realloc");
    grown[*count] = value;
    *items = grown;
    (*count)++;
}

static int parse_fd_number(const char *raw)
{
    char *end = NULL;
    errno = 0;
    long fd = strtol(raw, &end, 10);
    if (errno || !end || *end != '\0' || fd < 3 || fd > INT_MAX)
        errx(2, "invalid fd number: %s", raw);
    int flags = fcntl((int)fd, F_GETFD);
    if (flags < 0)
        err(1, "fcntl(F_GETFD, %ld)", fd);
    if (fcntl((int)fd, F_SETFD, flags | FD_CLOEXEC) < 0)
        err(1, "fcntl(F_SETFD, %ld)", fd);
    return (int)fd;
}

static void parse_env_int_list(const char *var, bool is_fd, int **fds, size_t *fd_count,
                               pid_t **pids, size_t *pid_count)
{
    const char *raw = getenv(var);
    if (!raw || !*raw) {
        unsetenv(var);
        return;
    }
    char *copy = strdup(raw);
    if (!copy)
        err(1, "strdup");
    unsetenv(var);
    char *save = NULL;
    for (char *tok = strtok_r(copy, ",", &save); tok; tok = strtok_r(NULL, ",", &save)) {
        if (!*tok)
            continue;
        if (is_fd) {
            append_int(fds, fd_count, parse_fd_number(tok));
        } else {
            char *end = NULL;
            errno = 0;
            long pid = strtol(tok, &end, 10);
            if (errno || !end || *end != '\0' || pid <= 1 || pid > INT_MAX)
                errx(2, "invalid pid in %s: %s", var, tok);
            append_pid(pids, pid_count, (pid_t)pid);
        }
    }
    free(copy);
}

static void cleanup_flat_dir(const char *path)
{
    if (!path || !*path)
        return;
    DIR *dir = opendir(path);
    if (!dir)
        return;
    int dfd = dirfd(dir);
    struct dirent *ent;
    while ((ent = readdir(dir)) != NULL) {
        if (strcmp(ent->d_name, ".") == 0 || strcmp(ent->d_name, "..") == 0)
            continue;
        (void)unlinkat(dfd, ent->d_name, 0);
    }
    closedir(dir);
    (void)rmdir(path);
}

static long long monotonic_ms(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0)
        return 0;
    return (long long)ts.tv_sec * 1000LL + ts.tv_nsec / 1000000LL;
}

static void release_resources(struct supervisor_resources *res)
{
    for (size_t i = 0; i < res->hold_fd_count; i++) {
        if (res->hold_fds[i] >= 0) {
            close(res->hold_fds[i]);
            res->hold_fds[i] = -1;
        }
    }
    if (res->reap_pid_count > 0) {
        long long deadline = monotonic_ms() + 2000;
        for (size_t i = 0; i < res->reap_pid_count; i++) {
            pid_t target = res->reap_pids[i];
            if (target <= 1)
                continue;
            for (;;) {
                int st;
                pid_t r = waitpid(target, &st, WNOHANG);
                if (r == target || (r < 0 && errno == ECHILD))
                    break;
                if (r < 0 && errno != EINTR)
                    break;
                if (monotonic_ms() >= deadline) {
                    (void)kill(target, SIGKILL);
                    while (waitpid(target, &st, 0) < 0 && errno == EINTR) {
                    }
                    break;
                }
                struct timespec nap = {.tv_sec = 0, .tv_nsec = 5 * 1000 * 1000};
                nanosleep(&nap, NULL);
            }
        }
    }
    cleanup_flat_dir(res->cleanup_dir);
}

static void write_all(int fd, const void *buf, size_t len)
{
    const char *p = buf;
    size_t done = 0;
    while (done < len) {
        ssize_t n = write(fd, p + done, len - done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            err(1, "write(secret memfd)");
        }
        done += (size_t)n;
    }
}

static int build_secret_memfd(const char *const *keys, size_t key_count)
{
    if (key_count == 0)
        return -1;
    int mfd = -1;
    for (size_t i = 0; i < key_count; i++) {
        const char *key = keys[i];
        const char *val = getenv(key);
        if (!val)
            continue;
        if (mfd < 0) {
            mfd = memfd_create("bwrap-secret-env", MFD_CLOEXEC | MFD_ALLOW_SEALING);
            if (mfd < 0)
                err(1, "memfd_create");
        }
        write_all(mfd, key, strlen(key));
        write_all(mfd, "=", 1);
        write_all(mfd, val, strlen(val) + 1);
        if (unsetenv(key) < 0)
            err(1, "unsetenv(%s)", key);
    }
    if (mfd >= 0) {
        if (lseek(mfd, 0, SEEK_SET) < 0)
            err(1, "lseek(secret memfd)");
        if (fcntl(mfd, F_ADD_SEALS, REQUIRED_SEALS) < 0)
            err(1, "fcntl(F_ADD_SEALS)");
    }
    return mfd;
}

static void exec_bwrap(int bwrap_argc, char **bwrap_argv, int info_fd, int secret_mfd,
                       const char *secret_trampoline, const sigset_t *original_mask)
{
    if (setpgid(0, 0) < 0)
        err(1, "setpgid");
    // Discard any group signal received between fork and setpgid. The
    // supervisor received it too and will deliver it to the sandbox.
    set_handlers(SIG_IGN);
    set_handlers(SIG_DFL);
    if (fcntl(info_fd, F_SETFD, 0) < 0)
        err(1, "fcntl(info_fd)");
    if (secret_mfd >= 0 && fcntl(secret_mfd, F_SETFD, 0) < 0)
        err(1, "fcntl(secret_mfd)");

    char fd[32], secret_fd[32];
    snprintf(fd, sizeof(fd), "%d", info_fd);
    if (secret_mfd >= 0)
        snprintf(secret_fd, sizeof(secret_fd), "%d", secret_mfd);

    size_t extra = 2 + (secret_mfd >= 0 ? 3 : 0);
    char **args = calloc((size_t)bwrap_argc + extra + 1, sizeof(*args));
    if (!args)
        err(1, "calloc");

    size_t dst = 0;
    args[dst++] = bwrap_argv[0];
    args[dst++] = "--info-fd";
    args[dst++] = fd;

    bool injected = secret_mfd < 0;
    bool skip_setenv = false;
    int skip_count = 0;
    for (int i = 1; i < bwrap_argc; i++) {
        args[dst++] = bwrap_argv[i];
        if (skip_count > 0) {
            skip_count--;
            continue;
        }
        if (!injected) {
            if (strcmp(bwrap_argv[i], "--setenv") == 0) {
                skip_setenv = true;
                skip_count = 2;
                continue;
            }
            (void)skip_setenv;
            if (strcmp(bwrap_argv[i], "--") == 0) {
                args[dst++] = (char *)secret_trampoline;
                args[dst++] = secret_fd;
                args[dst++] = "--";
                injected = true;
            }
        }
    }
    if (!injected)
        errx(2, "missing -- command separator for secret environment injection");
    args[dst] = NULL;

    if (sigprocmask(SIG_SETMASK, original_mask, NULL) < 0)
        err(1, "sigprocmask");
    execv(args[0], args);
    err(127, "%s", args[0]);
}

// Bubblewrap writes this integer first, then the optional namespace IDs.
// Wait for its delimiter in case a pipe read splits the number.
static pid_t parse_child_pid(const char *info)
{
    const char key[] = "\"child-pid\"";
    const char *field = strstr(info, key);
    if (!field)
        return 0;
    field += sizeof(key) - 1;
    field += strspn(field, " \t\r\n");
    if (*field != ':')
        return 0;
    char *end;
    errno = 0;
    long pid = strtol(field + 1, &end, 10);
    if (errno || pid <= 1 || pid > INT_MAX || !*end || !strchr(",} \t\r\n", *end))
        return 0;
    return (pid_t)pid;
}

static FILE *open_proc(pid_t pid, const char *entry)
{
    char path[96];
    snprintf(path, sizeof(path), "/proc/%d/%s", pid, entry);
    return fopen(path, "re");
}

enum child_lookup {
    CHILD_READY,
    CHILD_GONE,
    CHILD_RETRY,
};

static bool is_transient_errno(int errnum)
{
    return errnum == EINTR || errnum == EAGAIN || errnum == EWOULDBLOCK ||
           errnum == EMFILE || errnum == ENFILE || errnum == ENOMEM;
}

static enum child_lookup open_child_pidfd(pid_t child, pid_t bwrap, int *fd_out)
{
    int fd;
    do {
        fd = syscall(SYS_pidfd_open, child, 0);
    } while (fd < 0 && errno == EINTR);
    if (fd < 0) {
        if (errno == ESRCH)
            return CHILD_GONE;
        if (is_transient_errno(errno))
            return CHILD_RETRY;
        err(1, "pidfd_open(%d)", child);
    }
    // bwrap is still unreaped and forks no more children after --info-fd.
    FILE *status;
    do {
        status = open_proc(child, "status");
    } while (!status && errno == EINTR);
    if (!status) {
        int saved = errno;
        close(fd);
        if (saved == ENOENT || saved == ESRCH)
            return CHILD_GONE;
        if (is_transient_errno(saved))
            return CHILD_RETRY;
        errno = saved;
        warn("open /proc/%d/status", child);
        return CHILD_GONE;
    }
    char expected[32], line[128];
    snprintf(expected, sizeof(expected), "PPid:\t%d\n", bwrap);
    bool matched = false;
    while (fgets(line, sizeof(line), status)) {
        if (strcmp(line, expected) == 0) {
            matched = true;
            break;
        }
    }
    bool read_error = ferror(status) != 0;
    fclose(status);
    if (matched) {
        *fd_out = fd;
        return CHILD_READY;
    }
    close(fd);
    return read_error ? CHILD_RETRY : CHILD_GONE;
}

static bool is_group_leader(pid_t pid)
{
    FILE *stat = open_proc(pid, "stat");
    if (!stat)
        return false;
    // comm can contain whitespace, newlines and closing parentheses.
    char *data = NULL;
    size_t capacity = 0;
    char *end = getdelim(&data, &capacity, '\0', stat) > 0 ? strrchr(data, ')') : NULL;
    pid_t pgrp;
    bool leader = end && sscanf(end + 1, " %*c %*d %d", &pgrp) == 1 && pgrp == pid;
    free(data);
    fclose(stat);
    return leader;
}

static bool pid1_ready(pid_t child, int sig)
{
    FILE *status = open_proc(child, "status");
    if (!status)
        return false;
    char line[128];
    bool tini = false;
    unsigned long long blocked = 0;
    while (fgets(line, sizeof(line), status)) {
        if (strcmp(line, "Name:\ttini\n") == 0)
            tini = true;
        if (sscanf(line, "SigBlk: %llx", &blocked) == 1)
            break;
    }
    fclose(status);
    // Linux temporarily clears SigBlk during sigtimedwait. tini installs its
    // mask before forking, so its child's process group also proves readiness.
    if (!(blocked & (1ULL << (sig - 1))) && !tini)
        return false;
    char entry[48];
    snprintf(entry, sizeof(entry), "task/%d/children", child);
    FILE *children = open_proc(child, entry);
    if (!children)
        return false;
    pid_t gc;
    bool ready = false;
    while (fscanf(children, "%d", &gc) == 1) {
        if (is_group_leader(gc)) {
            ready = true;
            break;
        }
    }
    fclose(children);
    return ready;
}

static void forward(int child_fd, pid_t child, int sig, bool as_pid_1)
{
    if (!as_pid_1) {
        if (syscall(SYS_pidfd_send_signal, child_fd, 0, NULL, 0) < 0) {
            if (errno != ESRCH)
                warn("probe sandbox %d", child);
            return;
        }
        // The pidfd still identifies the original group if bwrap reaps the
        // child between the probe and delivery. Before setsid only the child exists.
        if (syscall(SYS_pidfd_send_signal, child_fd, sig, NULL, PIDFD_SIGNAL_PROCESS_GROUP) == 0)
            return;
        if (errno != ESRCH) {
            warn("forward signal %d to sandbox group %d", sig, child);
            return;
        }
    }
    if (syscall(SYS_pidfd_send_signal, child_fd, sig, NULL, 0) < 0 && errno != ESRCH)
        warn("forward signal %d to sandbox %d", sig, child);
}

int main(int argc, char **argv)
{
    struct supervisor_resources res = {0};
    char *env_cleanup = NULL;
    const char *raw_cleanup = getenv("BWRAP_EXEC_CLEANUP_DIR");
    if (raw_cleanup && *raw_cleanup) {
        env_cleanup = strdup(raw_cleanup);
        if (!env_cleanup)
            err(1, "strdup");
        res.cleanup_dir = env_cleanup;
    }
    unsetenv("BWRAP_EXEC_CLEANUP_DIR");
    parse_env_int_list("BWRAP_EXEC_HOLD_FDS", true, &res.hold_fds, &res.hold_fd_count,
                       &res.reap_pids, &res.reap_pid_count);
    parse_env_int_list("BWRAP_EXEC_REAP_PIDS", false, &res.hold_fds, &res.hold_fd_count,
                       &res.reap_pids, &res.reap_pid_count);

    const char *secret_trampoline = NULL;
    const char **secret_keys = NULL;
    size_t secret_key_count = 0;

    int opt_idx = 1;
    while (opt_idx < argc && strncmp(argv[opt_idx], "--", 2) == 0) {
        const char *opt = argv[opt_idx];
        if (strcmp(opt, "--cleanup-dir") == 0 && opt_idx + 1 < argc) {
            res.cleanup_dir = argv[opt_idx + 1];
            opt_idx += 2;
        } else if (strcmp(opt, "--hold-fd") == 0 && opt_idx + 1 < argc) {
            append_int(&res.hold_fds, &res.hold_fd_count, parse_fd_number(argv[opt_idx + 1]));
            opt_idx += 2;
        } else if (strcmp(opt, "--reap-pid") == 0 && opt_idx + 1 < argc) {
            char *end = NULL;
            errno = 0;
            long pid = strtol(argv[opt_idx + 1], &end, 10);
            if (errno || !end || *end != '\0' || pid <= 1 || pid > INT_MAX)
                errx(2, "invalid --reap-pid: %s", argv[opt_idx + 1]);
            append_pid(&res.reap_pids, &res.reap_pid_count, (pid_t)pid);
            opt_idx += 2;
        } else if (strcmp(opt, "--secret-trampoline") == 0 && opt_idx + 1 < argc) {
            secret_trampoline = argv[opt_idx + 1];
            opt_idx += 2;
        } else if (strcmp(opt, "--secret-env") == 0 && opt_idx + 1 < argc) {
            const char **grown = realloc(secret_keys, (secret_key_count + 1) * sizeof(*secret_keys));
            if (!grown)
                err(1, "realloc");
            grown[secret_key_count++] = argv[opt_idx + 1];
            secret_keys = grown;
            opt_idx += 2;
        } else {
            errx(2, "unknown bwrap-exec option: %s", opt);
        }
    }

    int bwrap_argc = argc - opt_idx;
    char **bwrap_argv = argv + opt_idx;
    if (bwrap_argc < 1) {
        release_resources(&res);
        errx(2, "usage: bwrap-exec [SUPERVISOR_OPTION...] BWRAP [OPTION...] -- COMMAND [ARG...]");
    }
    if (secret_key_count > 0 && !secret_trampoline) {
        release_resources(&res);
        errx(2, "--secret-env requires --secret-trampoline");
    }

    sigset_t mask, original_mask, pending;
    sigemptyset(&mask);
    sigemptyset(&pending);
    for (size_t i = 0; i < SIGNAL_COUNT; i++)
        sigaddset(&mask, signals[i]);
    if (sigprocmask(SIG_BLOCK, &mask, &original_mask) < 0)
        err(1, "sigprocmask");
    set_handlers(SIG_DFL);

    // The wrapper puts --die-with-parent first when it requests this contract.
    bool linked = bwrap_argc > 1 && strcmp(bwrap_argv[1], "--die-with-parent") == 0;
    bool as_pid_1 = false;
    for (int i = 1; i < bwrap_argc && strcmp(bwrap_argv[i], "--") != 0; i++) {
        // The generated wrapper passes arbitrary environment values before --.
        if (strcmp(bwrap_argv[i], "--setenv") == 0) {
            i += 2;
        } else if (strcmp(bwrap_argv[i], "--as-pid-1") == 0) {
            as_pid_1 = true;
            break;
        }
    }
    if (linked)
        die_with_parent(getppid());

    int secret_mfd = build_secret_memfd(secret_keys, secret_key_count);
    free(secret_keys);

    int info_pipe[2];
    if (pipe2(info_pipe, O_CLOEXEC) < 0)
        err(1, "pipe2");
    int signal_fd = signalfd(-1, &mask, SFD_CLOEXEC | SFD_NONBLOCK);
    if (signal_fd < 0)
        err(1, "signalfd");

    pid_t supervisor = getpid();
    pid_t bwrap = fork();
    if (bwrap < 0)
        err(1, "fork");
    if (bwrap == 0) {
        if (linked)
            die_with_parent(supervisor);
        exec_bwrap(bwrap_argc, bwrap_argv, info_pipe[1], secret_mfd, secret_trampoline, &original_mask);
    }
    close(info_pipe[1]);
    if (secret_mfd >= 0)
        close(secret_mfd);

    struct pollfd fds[] = {{info_pipe[0], POLLIN, 0}, {signal_fd, POLLIN, 0}};
    char info[4096];
    size_t used = 0;
    pid_t child = 0;
    bool parsed = false;
    int child_fd = -1;
    for (;;) {
        int timeout = (!sigisemptyset(&pending) || (child > 0 && child_fd < 0)) ? 5 : -1;
        if (poll(fds, 2, timeout) < 0) {
            if (errno == EINTR)
                continue;
            err(1, "poll");
        }
        if (fds[0].revents) {
            ssize_t n = read(fds[0].fd, info + used, sizeof(info) - used - 1);
            if (n < 0) {
                if (errno != EINTR)
                    err(1, "read(info_fd)");
            } else if (n == 0) {
                close(fds[0].fd);
                fds[0].fd = -1;
            } else if (!parsed) {
                used += (size_t)n;
                info[used] = '\0';
                child = parse_child_pid(info);
                if (child) {
                    parsed = true;
                    used = 0;
                } else if (used == sizeof(info) - 1) {
                    release_resources(&res);
                    errx(1, "missing child-pid in bwrap info");
                }
            }
        }
        if (fds[1].revents) {
            while (true) {
                struct signalfd_siginfo event;
                ssize_t n = read(signal_fd, &event, sizeof(event));
                if (n < 0) {
                    if (errno == EAGAIN)
                        break;
                    if (errno == EINTR)
                        continue;
                    err(1, "read(signalfd)");
                }
                if (n != sizeof(event))
                    errx(1, "short read from signalfd");
                if (event.ssi_signo != SIGCHLD)
                    sigaddset(&pending, event.ssi_signo);
            }
        }

        int status;
        pid_t reaped;
        do {
            reaped = waitpid(bwrap, &status, WNOHANG);
        } while (reaped < 0 && errno == EINTR);
        if (reaped < 0)
            err(1, "waitpid");
        if (reaped == bwrap) {
            release_resources(&res);
            free(env_cleanup);
            free(res.hold_fds);
            free(res.reap_pids);
            if (WIFEXITED(status))
                return WEXITSTATUS(status);
            if (WIFSIGNALED(status))
                return 128 + WTERMSIG(status);
        }
        if (child > 0 && child_fd < 0) {
            enum child_lookup lookup = open_child_pidfd(child, bwrap, &child_fd);
            if (lookup == CHILD_GONE)
                child = 0;
        }
        if (child_fd >= 0) {
            for (size_t i = 0; i < SIGNAL_COUNT; i++) {
                int sig = signals[i];
                if (!sigismember(&pending, sig) || (as_pid_1 && !pid1_ready(child, sig)))
                    continue;
                forward(child_fd, child, sig, as_pid_1);
                sigdelset(&pending, sig);
            }
        }
    }
}
