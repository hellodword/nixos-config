#define _GNU_SOURCE
#include <dirent.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <seccomp.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/pidfd.h>
#include <sys/prctl.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include "security-context-v1-client-protocol.h"

static const int signals[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGWINCH, SIGCHLD};
#define SIGNAL_COUNT (sizeof(signals) / sizeof(signals[0]))
#define REQUIRED_SEALS (F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_WRITE | F_SEAL_SEAL)

static const int base_deny[] = {
    SCMP_SYS(acct), SCMP_SYS(add_key), SCMP_SYS(bpf), SCMP_SYS(clock_adjtime), SCMP_SYS(clock_settime),
    SCMP_SYS(delete_module), SCMP_SYS(finit_module), SCMP_SYS(init_module), SCMP_SYS(io_uring_enter),
    SCMP_SYS(io_uring_register), SCMP_SYS(io_uring_setup), SCMP_SYS(kcmp), SCMP_SYS(kexec_file_load),
    SCMP_SYS(kexec_load), SCMP_SYS(keyctl), SCMP_SYS(lookup_dcookie), SCMP_SYS(nfsservctl),
    SCMP_SYS(open_by_handle_at), SCMP_SYS(perf_event_open), SCMP_SYS(process_vm_readv),
    SCMP_SYS(process_vm_writev), SCMP_SYS(ptrace), SCMP_SYS(quotactl), SCMP_SYS(reboot),
    SCMP_SYS(request_key), SCMP_SYS(settimeofday), SCMP_SYS(swapon), SCMP_SYS(swapoff),
    SCMP_SYS(syslog), SCMP_SYS(umount), SCMP_SYS(umount2), SCMP_SYS(uselib), SCMP_SYS(userfaultfd),
    SCMP_SYS(ustat), SCMP_SYS(vmsplice),
};
static const int userns_deny[] = {
    SCMP_SYS(chroot), SCMP_SYS(mount), SCMP_SYS(move_mount), SCMP_SYS(open_tree), SCMP_SYS(fsopen),
    SCMP_SYS(fsmount), SCMP_SYS(fspick), SCMP_SYS(pivot_root), SCMP_SYS(unshare), SCMP_SYS(setns),
};

static struct {
    const char *cleanup_dir;
    int signal_fd, secctx_fd, dbus_fd;
    pid_t dbus_pid, bwrap_pid;
    sigset_t pending;
    const char **secret_keys;
    char **dbus_args;
} state = {.signal_fd = -1, .secctx_fd = -1, .dbus_fd = -1, .dbus_pid = -1, .bwrap_pid = -1};

static void set_handlers(void (*handler)(int)) {
    struct sigaction action = {.sa_handler = handler};
    sigemptyset(&action.sa_mask);
    for (size_t i = 0; i < SIGNAL_COUNT; i++)
        if (sigaction(signals[i], &action, NULL) < 0) err(1, "sigaction");
}

static void die_with_parent(pid_t parent) {
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0) err(1, "prctl(PR_SET_PDEATHSIG)");
    if (getppid() != parent) _exit(128 + SIGKILL);
}

static void cleanup_dir_at(int parent_dfd, const char *name) {
    int fd = openat(parent_dfd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) { (void)unlinkat(parent_dfd, name, 0); return; }
    DIR *dir = fdopendir(fd);
    if (!dir) { close(fd); return; }
    for (struct dirent *e; (e = readdir(dir)) != NULL;)
        if (strcmp(e->d_name, ".") != 0 && strcmp(e->d_name, "..") != 0 &&
            unlinkat(fd, e->d_name, 0) < 0 && (errno == EISDIR || errno == EPERM))
            cleanup_dir_at(fd, e->d_name);
    closedir(dir);
    (void)unlinkat(parent_dfd, name, AT_REMOVEDIR);
}

static void release_resources(void) {
    int *fds[3] = {&state.secctx_fd, &state.dbus_fd, &state.signal_fd};
    for (int i = 0; i < 3; i++) if (*fds[i] >= 0) { close(*fds[i]); *fds[i] = -1; }
    for (int k = 0; k < 2; k++) {
        pid_t *pp = k ? &state.dbus_pid : &state.bwrap_pid, p = *pp, r = 0;
        if (p <= 1) continue;
        if (!k) (void)kill(-p, SIGTERM);
        (void)kill(p, SIGTERM);
        for (int t = 0; t < 40 && (r = waitpid(p, NULL, WNOHANG)) != p && (r >= 0 || errno == EINTR); t++)
            nanosleep(&(struct timespec){0, 5000000}, NULL);
        if (r != p && (r >= 0 || errno == EINTR)) {
            if (!k) (void)kill(-p, SIGKILL);
            (void)kill(p, SIGKILL);
            while (waitpid(p, NULL, 0) < 0 && errno == EINTR) {}
        }
        *pp = -1;
    }
    if (state.cleanup_dir && *state.cleanup_dir) cleanup_dir_at(AT_FDCWD, state.cleanup_dir);
    free(state.secret_keys);
    free(state.dbus_args);
    state.secret_keys = NULL;
    state.dbus_args = NULL;
}

static _Noreturn void failx(int code, const char *fmt, ...) {
    release_resources();
    va_list ap;
    va_start(ap, fmt);
    verrx(code, fmt, ap);
}

static _Noreturn void fail(const char *fmt, ...) {
    int saved = errno;
    release_resources();
    errno = saved;
    va_list ap;
    va_start(ap, fmt);
    verr(1, fmt, ap);
}

static void registry_global(void *data, struct wl_registry *reg, uint32_t name, const char *iface, uint32_t ver) {
    (void)ver;
    struct wp_security_context_manager_v1 **mgr = data;
    if (!strcmp(iface, wp_security_context_manager_v1_interface.name) && !*mgr)
        *mgr = wl_registry_bind(reg, name, &wp_security_context_manager_v1_interface, 1);
}

static long long now_ms(void) { struct timespec t; return clock_gettime(CLOCK_MONOTONIC, &t), (long long)t.tv_sec * 1000LL + t.tv_nsec / 1000000LL; }

static int drain_signals(void) {
    errno = EAGAIN;
    for (struct signalfd_siginfo ev; state.signal_fd >= 0 && read(state.signal_fd, &ev, sizeof(ev)) == sizeof(ev);)
        if (ev.ssi_signo != SIGCHLD) sigaddset(&state.pending, (int)ev.ssi_signo);
    if (errno != EAGAIN && errno != EINTR) fail("read(signalfd)");
    for (size_t i = 0; i < 4; i++) if (sigismember(&state.pending, signals[i])) return signals[i];
    return 0;
}

static int wait_fd(int fd, long long deadline) {
    for (int sig, rem, r;;) {
        if ((sig = drain_signals())) { release_resources(); _exit(128 + sig); }
        if ((rem = (int)(deadline - now_ms())) <= 0) return -1;
        struct pollfd pfds[2] = {{fd, POLLIN, 0}, {state.signal_fd, POLLIN, 0}};
        if ((r = poll(pfds, 2, rem)) < 0 && errno != EINTR) fail("poll");
        if (r > 0 && !pfds[1].revents && pfds[0].revents) return pfds[0].revents;
    }
}

static void registry_remove(void *data, struct wl_registry *reg, uint32_t name) { (void)data; (void)reg; (void)name; }
static void sync_done(void *d, struct wl_callback *cb, uint32_t s) { (void)s; wl_callback_destroy(cb); *(bool *)d = true; }

static int wl_roundtrip(struct wl_display *d) {
    static const struct wl_callback_listener l = {sync_done};
    bool done = false;
    struct wl_callback *cb = wl_display_sync(d);
    if (cb && wl_callback_add_listener(cb, &l, &done) == 0)
        for (long long end = now_ms() + 5000; !done;) {
            while (!done && wl_display_prepare_read(d) != 0) if (wl_display_dispatch_pending(d) < 0) goto err;
            if (done) return 0;
            if (wl_display_flush(d) < 0 || wait_fd(wl_display_get_fd(d), end) < 0) { wl_display_cancel_read(d); break; }
            if (wl_display_read_events(d) < 0 || wl_display_dispatch_pending(d) < 0) break;
        }
err:
    if (!done && cb) wl_callback_destroy(cb);
    return done ? 0 : -1;
}

static void setup_secctx(const char *listen_path, const char *app_id, const char *instance_id) {
    const char *wl = getenv("WAYLAND_DISPLAY"), *rt = getenv("XDG_RUNTIME_DIR");
    if (!wl || !*wl) return;
    char host_sock[PATH_MAX];
    int n = wl[0] == '/' ? snprintf(host_sock, sizeof(host_sock), "%s", wl)
                         : (rt && rt[0] == '/' ? snprintf(host_sock, sizeof(host_sock), "%s/%s", rt, wl) : -1);
    struct stat sb;
    if (n < 0 || n >= (int)sizeof(host_sock) || stat(host_sock, &sb) < 0 || !S_ISSOCK(sb.st_mode)) return;

    struct wl_display *display = wl_display_connect(host_sock);
    if (!display) failx(1, "failed to connect to host Wayland socket %s", host_sock);
    struct wp_security_context_manager_v1 *mgr = NULL;
    static const struct wl_registry_listener listener = {registry_global, registry_remove};
    struct wl_registry *reg = wl_display_get_registry(display);
    if (!reg || wl_registry_add_listener(reg, &listener, &mgr) < 0 || wl_roundtrip(display) < 0 || !mgr)
        { wl_display_disconnect(display); failx(1, "Wayland compositor does not advertise wp_security_context_manager_v1"); }

    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    if (strlen(listen_path) >= sizeof(addr.sun_path)) failx(1, "Wayland socket path too long: %s", listen_path);
    memcpy(addr.sun_path, listen_path, strlen(listen_path) + 1);
    int lfd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0), cpipe[2];
    (void)unlink(listen_path);
    if (lfd < 0 || bind(lfd, (struct sockaddr *)&addr, sizeof(addr)) < 0 ||
        listen(lfd, 128) < 0 || pipe2(cpipe, O_CLOEXEC) < 0)
        fail("Wayland listener(%s)", listen_path);

    struct wp_security_context_v1 *ctx = wp_security_context_manager_v1_create_listener(mgr, lfd, cpipe[0]);
    wp_security_context_v1_set_sandbox_engine(ctx, "org.nixos-config.bwrap");
    if (app_id && *app_id) wp_security_context_v1_set_app_id(ctx, app_id);
    if (instance_id && *instance_id) wp_security_context_v1_set_instance_id(ctx, instance_id);
    wp_security_context_v1_commit(ctx);
    int rc = wl_roundtrip(display);
    wp_security_context_v1_destroy(ctx);
    wp_security_context_manager_v1_destroy(mgr);
    wl_registry_destroy(reg);
    (void)wl_display_flush(display);
    close(cpipe[0]);
    close(lfd);
    wl_display_disconnect(display);
    if (rc < 0) { close(cpipe[1]); (void)unlink(listen_path); failx(1, "wp_security_context_v1 commit failed"); }
    state.secctx_fd = cpipe[1];
}

static void setup_dbus_proxy(const char *proxy_bin, const char *sock_path, size_t arg_count, const sigset_t *orig_mask) {
    const char *addr = getenv("DBUS_SESSION_BUS_ADDRESS");
    if (!addr || !*addr) return;
    int spipe[2];
    if (pipe2(spipe, O_CLOEXEC) < 0) fail("pipe2(dbus)");
    pid_t parent = getpid(), pid = fork();
    if (pid < 0) fail("fork(dbus)");
    if (pid == 0) {
        if (sigprocmask(SIG_SETMASK, orig_mask, NULL) < 0 || prctl(PR_SET_PDEATHSIG, SIGTERM) < 0 || fcntl(spipe[1], F_SETFD, 0) < 0) err(1, "dbus child");
        if (getppid() != parent) _exit(128 + SIGTERM);
        char fd_flag[32], **pargv = calloc(arg_count + 5, sizeof(*pargv));
        if (!pargv) err(1, "calloc");
        snprintf(fd_flag, sizeof(fd_flag), "--fd=%d", spipe[1]);
        pargv[0] = (char *)proxy_bin;
        pargv[1] = fd_flag;
        pargv[2] = (char *)addr;
        pargv[3] = (char *)sock_path;
        for (size_t i = 0; i < arg_count; i++) pargv[4 + i] = state.dbus_args[i];
        execv(proxy_bin, pargv);
        err(127, "%s", proxy_bin);
    }
    close(spipe[1]);
    state.dbus_fd = spipe[0];
    state.dbus_pid = pid;
    char ready;
    ssize_t n = -1;
    if (wait_fd(spipe[0], now_ms() + 10000) > 0) do { n = read(spipe[0], &ready, 1); } while (n < 0 && errno == EINTR);
    struct stat sb;
    if (n != 1 || stat(sock_path, &sb) < 0 || !S_ISSOCK(sb.st_mode))
        failx(1, "xdg-dbus-proxy failed before signaling readiness on %s", sock_path);
}

static void write_all(int fd, const void *buf, size_t len) {
    for (size_t done = 0; done < len;) {
        ssize_t n = write(fd, (const char *)buf + done, len - done);
        if (n < 0 && errno != EINTR) fail("write(memfd)");
        if (n > 0) done += (size_t)n;
    }
}

static int build_secret_memfd(size_t count) {
    int mfd = -1;
    for (size_t i = 0; i < count; i++) {
        const char *k = state.secret_keys[i], *v = getenv(k);
        if (!v) continue;
        if (mfd < 0 && (mfd = memfd_create("bwrap-args", MFD_CLOEXEC | MFD_ALLOW_SEALING)) < 0) fail("memfd_create");
        write_all(mfd, "--setenv", 9);
        write_all(mfd, k, strlen(k) + 1);
        write_all(mfd, v, strlen(v) + 1);
        if (unsetenv(k) < 0) fail("unsetenv(%s)", k);
    }
    if (mfd >= 0 && (lseek(mfd, 0, SEEK_SET) < 0 || fcntl(mfd, F_ADD_SEALS, REQUIRED_SEALS) < 0)) fail("seal");
    return mfd;
}

static int build_seccomp_memfd(bool allow_userns) {
    scmp_filter_ctx ctx = seccomp_init(SCMP_ACT_ALLOW);
    if (!ctx) failx(1, "seccomp_init");
    for (size_t i = 0; i < sizeof(base_deny) / sizeof(base_deny[0]); i++)
        if (seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EPERM), base_deny[i], 0) < 0) failx(1, "seccomp(base)");
    if (!allow_userns)
        for (size_t i = 0; i < sizeof(userns_deny) / sizeof(userns_deny[0]); i++)
            if (seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EPERM), userns_deny[i], 0) < 0) failx(1, "seccomp(userns)");
    for (unsigned int d = 0; d < 17; d++)
        if (d != AF_UNIX && d != AF_INET && d != AF_INET6 && d != AF_NETLINK &&
            seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EAFNOSUPPORT), SCMP_SYS(socket), 1, SCMP_A0_32(SCMP_CMP_EQ, d, 0)) < 0)
            failx(1, "seccomp(socket)");
    if (seccomp_rule_add(ctx, SCMP_ACT_ERRNO(EAFNOSUPPORT), SCMP_SYS(socket), 1, SCMP_A0_32(SCMP_CMP_GE, 17, 0)) < 0)
        failx(1, "seccomp(socket>=17)");
    int mfd = memfd_create("bwrap-seccomp", MFD_CLOEXEC);
    if (mfd < 0 || seccomp_export_bpf(ctx, mfd) < 0 || lseek(mfd, 0, SEEK_SET) < 0) fail("seccomp_export_bpf");
    seccomp_release(ctx);
    return mfd;
}

static bool is_two_arg_flag(const char *a) {
    return !strcmp(a, "--setenv") || !strcmp(a, "--bind") || !strcmp(a, "--ro-bind") ||
           !strcmp(a, "--dev-bind") || !strcmp(a, "--symlink") || !strcmp(a, "--ro-bind-data");
}

static void exec_bwrap(int argc, char **argv, int info_fd, int seccomp_fd, int secret_fd, const sigset_t *orig_mask) {
    if (setpgid(0, 0) < 0) err(1, "setpgid");
    set_handlers(SIG_IGN);
    set_handlers(SIG_DFL);
    if (fcntl(info_fd, F_SETFD, 0) < 0 || (seccomp_fd >= 0 && fcntl(seccomp_fd, F_SETFD, 0) < 0) ||
        (secret_fd >= 0 && fcntl(secret_fd, F_SETFD, 0) < 0)) err(1, "fcntl(F_SETFD)");
    char s_info[16], s_sec[16], s_arg[16], **args = calloc((size_t)argc + 7, sizeof(*args));
    if (!args) err(1, "calloc");
    snprintf(s_info, sizeof(s_info), "%d", info_fd);
    snprintf(s_sec, sizeof(s_sec), "%d", seccomp_fd);
    snprintf(s_arg, sizeof(s_arg), "%d", secret_fd);
    size_t d = 0;
    args[d++] = argv[0];
    args[d++] = "--info-fd";
    args[d++] = s_info;
    if (seccomp_fd >= 0) { args[d++] = "--seccomp"; args[d++] = s_sec; }
    bool inj = secret_fd < 0, pre = true;
    for (int i = 1, skip = 0; i < argc; i++) {
        if (skip > 0) { args[d++] = argv[i]; skip--; continue; }
        if (pre && !strcmp(argv[i], "--")) {
            if (!inj) { args[d++] = "--args"; args[d++] = s_arg; inj = true; }
            pre = false;
        }
        args[d++] = argv[i];
        if (pre && is_two_arg_flag(argv[i])) skip = 2;
        else if (pre && !inj && !strcmp(argv[i], "--clearenv")) { args[d++] = "--args"; args[d++] = s_arg; inj = true; }
    }
    if (!inj) { args[d++] = "--args"; args[d++] = s_arg; }
    if (sigprocmask(SIG_SETMASK, orig_mask, NULL) < 0) err(1, "sigprocmask");
    execv(args[0], args);
    err(127, "%s", args[0]);
}

static pid_t parse_child_pid(const char *info) {
    const char *f = strstr(info, "\"child-pid\"");
    if (!f || (f += 11 + strspn(f + 11, " \t\r\n"))[0] != ':') return 0;
    char *end;
    errno = 0;
    long pid = strtol(f + 1, &end, 10);
    return (errno || pid <= 1 || pid > INT_MAX || !*end || !strchr(",} \t\r\n", *end)) ? 0 : (pid_t)pid;
}

static FILE *open_proc(pid_t pid, const char *entry) {
    char path[96];
    snprintf(path, sizeof(path), "/proc/%d/%s", pid, entry);
    return fopen(path, "re");
}

static bool transient_err(int e) {
    return e == EINTR || e == EAGAIN || e == EWOULDBLOCK || e == EMFILE || e == ENFILE || e == ENOMEM;
}

static int open_child_pidfd(pid_t child, pid_t bwrap, int *fd_out) {
    int fd;
    do { fd = syscall(SYS_pidfd_open, child, 0); } while (fd < 0 && errno == EINTR);
    if (fd < 0) return errno == ESRCH ? -1 : (transient_err(errno) ? 0 : (err(1, "pidfd_open"), -1));
    FILE *st;
    do { st = open_proc(child, "status"); } while (!st && errno == EINTR);
    if (!st) { int e = errno; close(fd); return transient_err(e) ? 0 : -1; }
    char exp[32], line[128];
    snprintf(exp, sizeof(exp), "PPid:\t%d\n", bwrap);
    bool match = false;
    while (fgets(line, sizeof(line), st))
        if (!strcmp(line, exp) && (match = true)) break;
    bool rerr = ferror(st) != 0;
    fclose(st);
    if (match) return (*fd_out = fd), 1;
    close(fd);
    return rerr ? 0 : -1;
}

static bool pid1_ready(pid_t child, int sig) {
    FILE *st = open_proc(child, "status");
    if (!st) return false;
    char line[128], entry[48];
    bool tini = false, ready = false;
    unsigned long long blk = 0;
    while (fgets(line, sizeof(line), st)) {
        if (!strcmp(line, "Name:\ttini\n")) tini = true;
        if (sscanf(line, "SigBlk: %llx", &blk) == 1) break;
    }
    fclose(st);
    if (!(blk & (1ULL << (sig - 1))) && !tini) return false;
    snprintf(entry, sizeof(entry), "task/%d/children", child);
    FILE *ch = open_proc(child, entry);
    if (!ch) return false;
    for (pid_t gc; !ready && fscanf(ch, "%d", &gc) == 1;) {
        FILE *sf = open_proc(gc, "stat");
        if (!sf) continue;
        char *buf = NULL;
        size_t cap = 0;
        char *end = getdelim(&buf, &cap, '\0', sf) > 0 ? strrchr(buf, ')') : NULL;
        pid_t pgrp;
        ready = end && sscanf(end + 1, " %*c %*d %d", &pgrp) == 1 && pgrp == gc;
        free(buf);
        fclose(sf);
    }
    fclose(ch);
    return ready;
}

static void forward(int child_fd, pid_t child, int sig, bool as_pid_1) {
    if (!as_pid_1) {
        if (syscall(SYS_pidfd_send_signal, child_fd, 0, NULL, 0) < 0) return;
        if (syscall(SYS_pidfd_send_signal, child_fd, sig, NULL, PIDFD_SIGNAL_PROCESS_GROUP) == 0 || errno != ESRCH) return;
    }
    if (syscall(SYS_pidfd_send_signal, child_fd, sig, NULL, 0) < 0 && errno != ESRCH)
        warn("forward signal %d to sandbox %d", sig, child);
}

int main(int argc, char **argv) {
    state.secret_keys = calloc((size_t)argc + 1, sizeof(*state.secret_keys));
    state.dbus_args = calloc((size_t)argc + 1, sizeof(*state.dbus_args));
    if (!state.secret_keys || !state.dbus_args) err(1, "calloc");
    size_t secret_cnt = 0, dbus_cnt = 0;
    const char *secctx_sock = NULL, *app_id = NULL, *inst_id = "", *dbus_bin = NULL, *dbus_sock = NULL;
    bool allow_userns = false;

    int idx = 1;
    while (idx < argc && !strncmp(argv[idx], "--", 2)) {
        const char *o = argv[idx++];
        if (!strcmp(o, "--allow-userns")) allow_userns = true;
        else if (idx < argc && !strcmp(o, "--cleanup-dir")) state.cleanup_dir = argv[idx++];
        else if (idx < argc && !strcmp(o, "--secret-env")) state.secret_keys[secret_cnt++] = argv[idx++];
        else if (idx < argc && !strcmp(o, "--secctx-socket")) secctx_sock = argv[idx++];
        else if (idx < argc && !strcmp(o, "--app-id")) app_id = argv[idx++];
        else if (idx < argc && !strcmp(o, "--instance-id")) inst_id = argv[idx++];
        else if (idx < argc && !strcmp(o, "--dbus-proxy")) dbus_bin = argv[idx++];
        else if (idx < argc && !strcmp(o, "--dbus-socket")) dbus_sock = argv[idx++];
        else if (idx < argc && !strcmp(o, "--dbus-arg")) state.dbus_args[dbus_cnt++] = argv[idx++];
        else failx(2, "unknown bwrap-exec option: %s", o);
    }
    int bwrap_argc = argc - idx;
    char **bwrap_argv = argv + idx;
    if (bwrap_argc < 1 || ((dbus_bin != NULL) != (dbus_sock != NULL)))
        failx(2, "usage: bwrap-exec [OPTION...] BWRAP [BWRAP_OPTION...] -- COMMAND [ARG...]");

    sigset_t mask, orig_mask;
    sigemptyset(&mask);
    for (size_t i = 0; i < SIGNAL_COUNT; i++) sigaddset(&mask, signals[i]);
    if (sigprocmask(SIG_BLOCK, &mask, &orig_mask) < 0) fail("sigprocmask");
    set_handlers(SIG_DFL);
    if ((state.signal_fd = signalfd(-1, &mask, SFD_CLOEXEC | SFD_NONBLOCK)) < 0) fail("signalfd");

    bool linked = false, as_pid_1 = false, parsed = false;
    for (int i = 1; i < bwrap_argc && strcmp(bwrap_argv[i], "--") != 0; i++) {
        if (is_two_arg_flag(bwrap_argv[i])) i += 2;
        else if (!strcmp(bwrap_argv[i], "--die-with-parent")) linked = true;
        else if (!strcmp(bwrap_argv[i], "--as-pid-1")) as_pid_1 = true;
    }
    if (linked) die_with_parent(getppid());
    if (secctx_sock) setup_secctx(secctx_sock, app_id, inst_id);
    if (dbus_bin) setup_dbus_proxy(dbus_bin, dbus_sock, dbus_cnt, &orig_mask);

    int secret_mfd = build_secret_memfd(secret_cnt);
    int seccomp_mfd = build_seccomp_memfd(allow_userns);
    free(state.secret_keys);
    free(state.dbus_args);
    state.secret_keys = NULL;
    state.dbus_args = NULL;

    int info_pipe[2], child_fd = -1, init_sig = drain_signals();
    if (init_sig) { release_resources(); return 128 + init_sig; }
    if (pipe2(info_pipe, O_CLOEXEC) < 0) fail("pipe2");
    pid_t supervisor = getpid(), child = 0;
    if ((state.bwrap_pid = fork()) < 0) fail("fork");
    if (state.bwrap_pid == 0) {
        if (linked) die_with_parent(supervisor);
        exec_bwrap(bwrap_argc, bwrap_argv, info_pipe[1], seccomp_mfd, secret_mfd, &orig_mask);
    }
    close(info_pipe[1]);
    if (seccomp_mfd >= 0) close(seccomp_mfd);
    if (secret_mfd >= 0) close(secret_mfd);

    struct pollfd fds[] = {{info_pipe[0], POLLIN, 0}, {state.signal_fd, POLLIN, 0}};
    char info[4096];
    size_t used = 0;
    long long term_deadline = 0;
    for (;;) {
        if (poll(fds, 2, (!sigisemptyset(&state.pending) || (child > 0 && child_fd < 0)) ? 5 : -1) < 0) {
            if (errno == EINTR) continue;
            fail("poll");
        }
        if (fds[0].revents) {
            ssize_t n = read(fds[0].fd, info + used, sizeof(info) - used - 1);
            if (n < 0 && errno != EINTR) fail("read(info_fd)");
            if (n == 0) { close(fds[0].fd); fds[0].fd = -1; }
            else if (n > 0 && !parsed) {
                info[used += (size_t)n] = '\0';
                if ((child = parse_child_pid(info))) { parsed = true; used = 0; }
                else if (used == sizeof(info) - 1) failx(1, "missing child-pid in bwrap info");
            }
        }
        if (fds[1].revents) (void)drain_signals();
        int status, exit_code = -1, tsig = 0;
        pid_t reaped;
        do { reaped = waitpid(state.bwrap_pid, &status, WNOHANG); } while (reaped < 0 && errno == EINTR);
        if (reaped < 0) fail("waitpid");
        if (reaped == state.bwrap_pid) {
            state.bwrap_pid = -1;
            exit_code = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
        }
        if (exit_code < 0 && child > 0 && child_fd < 0 && open_child_pidfd(child, state.bwrap_pid, &child_fd) < 0) child = 0;
        if (exit_code < 0 && child_fd >= 0)
            for (size_t i = 0; i < SIGNAL_COUNT; i++) {
                int sig = signals[i];
                if (sigismember(&state.pending, sig) && (!as_pid_1 || pid1_ready(child, sig))) {
                    forward(child_fd, child, sig, as_pid_1);
                    sigdelset(&state.pending, sig);
                }
            }
        if (exit_code < 0 && !sigisemptyset(&state.pending) && (tsig = drain_signals()) &&
            (child <= 0 || (term_deadline && now_ms() >= term_deadline))) exit_code = 128 + tsig;
        if (exit_code >= 0) {
            if (child_fd >= 0) close(child_fd);
            if (fds[0].fd >= 0) close(fds[0].fd);
            return release_resources(), exit_code;
        }
        term_deadline = tsig ? (term_deadline ? term_deadline : now_ms() + 1000) : 0;
    }
}
