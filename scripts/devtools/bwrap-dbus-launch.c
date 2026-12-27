#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

static const int forwarded_signals[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGCHLD};
#define FORWARDED_SIGNAL_COUNT (sizeof(forwarded_signals) / sizeof(forwarded_signals[0]))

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

static void cleanup_on_abort(const char *socket_path)
{
    if (socket_path && *socket_path)
        (void)unlink(socket_path);
    const char *shared_dir = getenv("BWRAP_EXEC_CLEANUP_DIR");
    if (shared_dir && *shared_dir)
        cleanup_flat_dir(shared_dir);
}

static int hex_nibble(char c)
{
    if (c >= '0' && c <= '9')
        return c - '0';
    if (c >= 'a' && c <= 'f')
        return 10 + (c - 'a');
    if (c >= 'A' && c <= 'F')
        return 10 + (c - 'A');
    return -1;
}

static bool dbus_unescape(const char *src, size_t len, char *out, size_t out_cap, size_t *out_len)
{
    size_t w = 0;
    for (size_t i = 0; i < len; i++) {
        unsigned char ch = (unsigned char)src[i];
        if (ch == '%') {
            if (i + 2 >= len)
                return false;
            int hi = hex_nibble(src[i + 1]);
            int lo = hex_nibble(src[i + 2]);
            if (hi < 0 || lo < 0)
                return false;
            ch = (unsigned char)((hi << 4) | lo);
            i += 2;
        }
        if (w + 1 >= out_cap)
            return false;
        out[w++] = (char)ch;
    }
    out[w] = '\0';
    *out_len = w;
    return true;
}

static bool probe_dbus_session_bus(void)
{
    const char *addr = getenv("DBUS_SESSION_BUS_ADDRESS");
    if (!addr || strncmp(addr, "unix:", 5) != 0)
        return false;

    const char *params = addr + 5;
    const char *semi = strchr(params, ';');
    size_t total_len = semi ? (size_t)(semi - params) : strlen(params);

    char path_val[sizeof(((struct sockaddr_un *)0)->sun_path)];
    size_t path_len = 0;
    bool has_path = false;
    bool is_abstract = false;

    size_t pos = 0;
    while (pos < total_len) {
        const char *comma = memchr(params + pos, ',', total_len - pos);
        size_t seg_len = comma ? (size_t)(comma - (params + pos)) : (total_len - pos);
        const char *seg = params + pos;
        const char *eq = memchr(seg, '=', seg_len);
        if (!eq)
            return false;
        size_t key_len = (size_t)(eq - seg);
        const char *val = eq + 1;
        size_t val_len = seg_len - key_len - 1;
        if (key_len == 4 && memcmp(seg, "path", 4) == 0) {
            if (has_path || !dbus_unescape(val, val_len, path_val, sizeof(path_val), &path_len) ||
                path_len == 0)
                return false;
            has_path = true;
            is_abstract = false;
        } else if (key_len == 8 && memcmp(seg, "abstract", 8) == 0) {
            if (has_path ||
                !dbus_unescape(val, val_len, path_val, sizeof(path_val) - 1, &path_len) ||
                path_len == 0)
                return false;
            has_path = true;
            is_abstract = true;
        }
        pos += seg_len + (comma ? 1 : 0);
    }

    if (!has_path)
        return false;

    struct sockaddr_un sa;
    memset(&sa, 0, sizeof(sa));
    sa.sun_family = AF_UNIX;
    socklen_t sa_len;
    if (is_abstract) {
        sa.sun_path[0] = '\0';
        memcpy(sa.sun_path + 1, path_val, path_len);
        sa_len = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + 1 + path_len);
    } else {
        memcpy(sa.sun_path, path_val, path_len + 1);
        sa_len = (socklen_t)(offsetof(struct sockaddr_un, sun_path) + path_len + 1);
    }

    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return false;
    int rc;
    do {
        rc = connect(fd, (struct sockaddr *)&sa, sa_len);
    } while (rc < 0 && errno == EINTR);
    close(fd);
    return rc == 0;
}

static void append_env_list(const char *var, long value)
{
    const char *existing = getenv(var);
    char buf[512];
    int written;
    if (existing && *existing)
        written = snprintf(buf, sizeof(buf), "%s,%ld", existing, value);
    else
        written = snprintf(buf, sizeof(buf), "%ld", value);
    if (written < 0 || (size_t)written >= sizeof(buf))
        errx(1, "%s overflow", var);
    if (setenv(var, buf, 1) < 0)
        err(1, "setenv(%s)", var);
}

static int supervise_child(char **cmd, int sync_read_fd, pid_t proxy_pid, const char *socket_path)
{
    sigset_t mask, original_mask;
    sigemptyset(&mask);
    for (size_t i = 0; i < FORWARDED_SIGNAL_COUNT; i++)
        sigaddset(&mask, forwarded_signals[i]);
    if (sigprocmask(SIG_BLOCK, &mask, &original_mask) < 0)
        err(1, "sigprocmask");

    int sfd = signalfd(-1, &mask, SFD_CLOEXEC | SFD_NONBLOCK);
    if (sfd < 0)
        err(1, "signalfd");

    pid_t child = fork();
    if (child < 0) {
        close(sync_read_fd);
        (void)waitpid(proxy_pid, NULL, 0);
        cleanup_on_abort(socket_path);
        err(1, "fork");
    }
    if (child == 0) {
        if (sigprocmask(SIG_SETMASK, &original_mask, NULL) < 0)
            err(1, "sigprocmask");
        execvp(cmd[0], cmd);
        err(127, "%s", cmd[0]);
    }

    struct pollfd pfd = {.fd = sfd, .events = POLLIN};
    for (;;) {
        int status;
        pid_t reaped;
        do {
            reaped = waitpid(child, &status, WNOHANG);
        } while (reaped < 0 && errno == EINTR);
        if (reaped == child) {
            close(sfd);
            close(sync_read_fd);
            while (waitpid(proxy_pid, NULL, 0) < 0 && errno == EINTR) {
            }
            (void)unlink(socket_path);
            if (WIFEXITED(status))
                return WEXITSTATUS(status);
            if (WIFSIGNALED(status))
                return 128 + WTERMSIG(status);
            return 1;
        }
        if (poll(&pfd, 1, -1) < 0) {
            if (errno == EINTR)
                continue;
            err(1, "poll");
        }
        while (pfd.revents & POLLIN) {
            struct signalfd_siginfo ev;
            ssize_t n = read(sfd, &ev, sizeof(ev));
            if (n < 0) {
                if (errno == EAGAIN)
                    break;
                if (errno == EINTR)
                    continue;
                err(1, "read(signalfd)");
            }
            if (ev.ssi_signo != SIGCHLD)
                (void)kill(child, (int)ev.ssi_signo);
        }
    }
}

int main(int argc, char **argv)
{
    if (argc == 2 && strcmp(argv[1], "--probe") == 0)
        return probe_dbus_session_bus() ? 0 : 1;

    bool handoff = false;
    const char *proxy_bin = NULL;
    const char *socket_path = NULL;
    char **filter_args = calloc((size_t)argc + 1, sizeof(*filter_args));
    if (!filter_args)
        err(1, "calloc");
    size_t filter_count = 0;

    int idx = 1;
    while (idx < argc && strcmp(argv[idx], "--") != 0) {
        const char *arg = argv[idx];
        if (strcmp(arg, "--handoff") == 0) {
            handoff = true;
            idx++;
        } else if (strcmp(arg, "--proxy") == 0 && idx + 1 < argc) {
            proxy_bin = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--socket") == 0 && idx + 1 < argc) {
            socket_path = argv[idx + 1];
            idx += 2;
        } else {
            filter_args[filter_count++] = argv[idx++];
        }
    }
    if (!proxy_bin || !socket_path || idx >= argc || strcmp(argv[idx], "--") != 0 ||
        idx + 1 >= argc) {
        cleanup_on_abort(socket_path);
        errx(2,
             "usage: bwrap-dbus-launch [--handoff] --proxy BIN --socket PATH [FILTER...] -- "
             "COMMAND [ARG...]");
    }
    char **cmd = &argv[idx + 1];

    const char *dbus_addr = getenv("DBUS_SESSION_BUS_ADDRESS");
    if (!dbus_addr || !*dbus_addr) {
        cleanup_on_abort(socket_path);
        errx(1, "DBUS_SESSION_BUS_ADDRESS is unset");
    }

    int sync_pipe[2];
    if (pipe2(sync_pipe, O_CLOEXEC) < 0) {
        cleanup_on_abort(socket_path);
        err(1, "pipe2");
    }

    pid_t parent = getpid();
    pid_t proxy_pid = fork();
    if (proxy_pid < 0) {
        close(sync_pipe[0]);
        close(sync_pipe[1]);
        cleanup_on_abort(socket_path);
        err(1, "fork");
    }
    if (proxy_pid == 0) {
        if (prctl(PR_SET_PDEATHSIG, SIGTERM) < 0)
            err(1, "prctl(PR_SET_PDEATHSIG)");
        if (getppid() != parent)
            _exit(128 + SIGTERM);
        if (fcntl(sync_pipe[1], F_SETFD, 0) < 0)
            err(1, "fcntl(sync_pipe[1])");

        char fd_flag[32];
        snprintf(fd_flag, sizeof(fd_flag), "--fd=%d", sync_pipe[1]);

        char **proxy_argv = calloc(filter_count + 5, sizeof(*proxy_argv));
        if (!proxy_argv)
            err(1, "calloc");
        proxy_argv[0] = (char *)proxy_bin;
        proxy_argv[1] = fd_flag;
        proxy_argv[2] = (char *)dbus_addr;
        proxy_argv[3] = (char *)socket_path;
        for (size_t i = 0; i < filter_count; i++)
            proxy_argv[4 + i] = filter_args[i];
        proxy_argv[4 + filter_count] = NULL;

        execv(proxy_bin, proxy_argv);
        err(127, "%s", proxy_bin);
    }
    free(filter_args);
    close(sync_pipe[1]);

    char ready = '\0';
    ssize_t n;
    do {
        n = read(sync_pipe[0], &ready, 1);
    } while (n < 0 && errno == EINTR);
    if (n != 1) {
        close(sync_pipe[0]);
        while (waitpid(proxy_pid, NULL, 0) < 0 && errno == EINTR) {
        }
        cleanup_on_abort(socket_path);
        errx(1, "xdg-dbus-proxy failed before signaling readiness");
    }

    struct stat st;
    if (stat(socket_path, &st) < 0 || !S_ISSOCK(st.st_mode)) {
        close(sync_pipe[0]);
        (void)kill(proxy_pid, SIGTERM);
        while (waitpid(proxy_pid, NULL, 0) < 0 && errno == EINTR) {
        }
        cleanup_on_abort(socket_path);
        errx(1, "xdg-dbus-proxy did not create listening socket %s", socket_path);
    }

    if (handoff) {
        if (fcntl(sync_pipe[0], F_SETFD, 0) < 0) {
            close(sync_pipe[0]);
            while (waitpid(proxy_pid, NULL, 0) < 0 && errno == EINTR) {
            }
            cleanup_on_abort(socket_path);
            err(1, "fcntl(sync_pipe[0])");
        }
        append_env_list("BWRAP_EXEC_HOLD_FDS", sync_pipe[0]);
        append_env_list("BWRAP_EXEC_REAP_PIDS", proxy_pid);
        execvp(cmd[0], cmd);
        int saved = errno;
        close(sync_pipe[0]);
        while (waitpid(proxy_pid, NULL, 0) < 0 && errno == EINTR) {
        }
        cleanup_on_abort(socket_path);
        errno = saved;
        err(127, "%s", cmd[0]);
    }

    return supervise_child(cmd, sync_pipe[0], proxy_pid, socket_path);
}
