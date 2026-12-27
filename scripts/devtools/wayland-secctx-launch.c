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
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#include <wayland-client.h>

#include "security-context-v1-client-protocol.h"

struct registry_state {
    struct wp_security_context_manager_v1 *manager;
};

static const int forwarded_signals[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGCHLD};
#define FORWARDED_SIGNAL_COUNT (sizeof(forwarded_signals) / sizeof(forwarded_signals[0]))

static void registry_global(void *data, struct wl_registry *registry, uint32_t name,
                            const char *interface, uint32_t version)
{
    (void)version;
    struct registry_state *state = data;
    if (strcmp(interface, wp_security_context_manager_v1_interface.name) == 0 && !state->manager) {
        state->manager = wl_registry_bind(registry, name, &wp_security_context_manager_v1_interface, 1);
    }
}

static void registry_global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data;
    (void)registry;
    (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = registry_global,
    .global_remove = registry_global_remove,
};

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

static void cleanup_on_abort(const char *owned_dir, const char *listen_socket)
{
    if (listen_socket && *listen_socket)
        (void)unlink(listen_socket);
    if (owned_dir)
        cleanup_flat_dir(owned_dir);
    const char *shared_dir = getenv("BWRAP_EXEC_CLEANUP_DIR");
    if (shared_dir && *shared_dir)
        cleanup_flat_dir(shared_dir);
}

static void append_env_list(const char *var, int value)
{
    const char *existing = getenv(var);
    char buf[512];
    int written;
    if (existing && *existing)
        written = snprintf(buf, sizeof(buf), "%s,%d", existing, value);
    else
        written = snprintf(buf, sizeof(buf), "%d", value);
    if (written < 0 || (size_t)written >= sizeof(buf))
        errx(1, "%s overflow", var);
    if (setenv(var, buf, 1) < 0)
        err(1, "setenv(%s)", var);
}

static char *resolve_host_wayland_socket(const char *explicit_host)
{
    if (explicit_host && *explicit_host) {
        char *dup = strdup(explicit_host);
        if (!dup)
            err(1, "strdup");
        return dup;
    }
    const char *wl_disp = getenv("WAYLAND_DISPLAY");
    if (!wl_disp || !*wl_disp)
        return NULL;
    if (wl_disp[0] == '/') {
        struct stat st;
        if (stat(wl_disp, &st) < 0 || !S_ISSOCK(st.st_mode))
            return NULL;
        char *dup = strdup(wl_disp);
        if (!dup)
            err(1, "strdup");
        return dup;
    }
    const char *xdg_rt = getenv("XDG_RUNTIME_DIR");
    if (!xdg_rt || xdg_rt[0] != '/')
        return NULL;
    char candidate[PATH_MAX];
    int n = snprintf(candidate, sizeof(candidate), "%s/%s", xdg_rt, wl_disp);
    if (n < 0 || (size_t)n >= sizeof(candidate))
        return NULL;
    struct stat st;
    if (stat(candidate, &st) < 0 || !S_ISSOCK(st.st_mode))
        return NULL;
    char *dup = strdup(candidate);
    if (!dup)
        err(1, "strdup");
    return dup;
}

static int bind_unix_listener(const char *socket_path, const char *owned_dir)
{
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(socket_path) >= sizeof(addr.sun_path)) {
        cleanup_on_abort(owned_dir, NULL);
        errx(1, "Wayland security-context socket path too long: %s", socket_path);
    }
    memcpy(addr.sun_path, socket_path, strlen(socket_path) + 1);

    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        cleanup_on_abort(owned_dir, NULL);
        err(1, "socket(AF_UNIX)");
    }
    (void)unlink(socket_path);
    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        int saved = errno;
        close(fd);
        cleanup_on_abort(owned_dir, NULL);
        errno = saved;
        err(1, "bind(%s)", socket_path);
    }
    if (listen(fd, 128) < 0) {
        int saved = errno;
        close(fd);
        cleanup_on_abort(owned_dir, socket_path);
        errno = saved;
        err(1, "listen(%s)", socket_path);
    }
    return fd;
}

static int supervise_child(char **cmd, int close_write_fd, const char *owned_dir,
                           const char *listen_socket)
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
        cleanup_on_abort(owned_dir, listen_socket);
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
            (void)unlink(listen_socket);
            if (owned_dir)
                cleanup_flat_dir(owned_dir);
            close(close_write_fd);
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
    bool handoff = false;
    const char *host_socket_opt = NULL;
    const char *listen_socket_opt = NULL;
    const char *sandbox_engine = "org.nixos-config.bwrap";
    const char *app_id = NULL;
    const char *instance_id = "";

    int idx = 1;
    while (idx < argc && strcmp(argv[idx], "--") != 0) {
        const char *arg = argv[idx];
        if (strcmp(arg, "--handoff") == 0) {
            handoff = true;
            idx++;
        } else if (strcmp(arg, "--host-socket") == 0 && idx + 1 < argc) {
            host_socket_opt = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--listen-socket") == 0 && idx + 1 < argc) {
            listen_socket_opt = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--sandbox-engine") == 0 && idx + 1 < argc) {
            sandbox_engine = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--app-id") == 0 && idx + 1 < argc) {
            app_id = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--instance-id") == 0 && idx + 1 < argc) {
            instance_id = argv[idx + 1];
            idx += 2;
        } else {
            cleanup_on_abort(NULL, NULL);
            errx(2, "unknown option: %s", arg);
        }
    }
    if (idx >= argc || strcmp(argv[idx], "--") != 0 || idx + 1 >= argc) {
        cleanup_on_abort(NULL, NULL);
        errx(2, "usage: wayland-secctx-launch [OPTIONS...] -- COMMAND [ARG...]");
    }
    char **cmd = &argv[idx + 1];

    char *host_socket = resolve_host_wayland_socket(host_socket_opt);
    if (!host_socket) {
        // Headless environment without an active Wayland socket: skip cleanly.
        execvp(cmd[0], cmd);
        err(127, "%s", cmd[0]);
    }

    char owned_dir_buf[PATH_MAX];
    const char *owned_dir = NULL;
    char listen_socket_buf[PATH_MAX];
    const char *listen_socket = listen_socket_opt;
    if (!listen_socket) {
        const char *base = getenv("XDG_RUNTIME_DIR");
        if (!base || base[0] != '/')
            base = "/tmp";
        int n = snprintf(owned_dir_buf, sizeof(owned_dir_buf), "%s/wl-secctx.XXXXXX", base);
        if (n < 0 || (size_t)n >= sizeof(owned_dir_buf))
            errx(1, "runtime path too long");
        mode_t old_umask = umask(0077);
        char *created = mkdtemp(owned_dir_buf);
        umask(old_umask);
        if (!created)
            err(1, "mkdtemp(%s)", owned_dir_buf);
        if (chmod(created, 0700) < 0) {
            cleanup_flat_dir(created);
            err(1, "chmod(%s)", created);
        }
        owned_dir = created;
        int sn = snprintf(listen_socket_buf, sizeof(listen_socket_buf), "%s/wayland-0", created);
        if (sn < 0 || (size_t)sn >= sizeof(listen_socket_buf)) {
            cleanup_flat_dir(created);
            errx(1, "socket path too long");
        }
        listen_socket = listen_socket_buf;
    }

    struct wl_display *display = wl_display_connect(host_socket);
    if (!display) {
        cleanup_on_abort(owned_dir, NULL);
        errx(1, "failed to connect to host Wayland socket %s", host_socket);
    }
    free(host_socket);

    struct registry_state state = {0};
    struct wl_registry *registry = wl_display_get_registry(display);
    if (!registry || wl_registry_add_listener(registry, &registry_listener, &state) < 0 ||
        wl_display_roundtrip(display) < 0) {
        if (registry)
            wl_registry_destroy(registry);
        wl_display_disconnect(display);
        cleanup_on_abort(owned_dir, NULL);
        errx(1, "Wayland registry roundtrip failed");
    }
    if (!state.manager) {
        wl_registry_destroy(registry);
        wl_display_disconnect(display);
        cleanup_on_abort(owned_dir, NULL);
        errx(1, "Wayland compositor does not advertise wp_security_context_manager_v1");
    }

    int listen_fd = bind_unix_listener(listen_socket, owned_dir);
    int close_pipe[2];
    if (pipe2(close_pipe, O_CLOEXEC) < 0) {
        int saved = errno;
        close(listen_fd);
        wp_security_context_manager_v1_destroy(state.manager);
        wl_registry_destroy(registry);
        wl_display_disconnect(display);
        cleanup_on_abort(owned_dir, listen_socket);
        errno = saved;
        err(1, "pipe2");
    }

    struct wp_security_context_v1 *ctx =
        wp_security_context_manager_v1_create_listener(state.manager, listen_fd, close_pipe[0]);
    if (!ctx) {
        close(close_pipe[0]);
        close(close_pipe[1]);
        close(listen_fd);
        wp_security_context_manager_v1_destroy(state.manager);
        wl_registry_destroy(registry);
        wl_display_disconnect(display);
        cleanup_on_abort(owned_dir, listen_socket);
        errx(1, "failed to create wp_security_context_v1 listener");
    }

    if (sandbox_engine && *sandbox_engine)
        wp_security_context_v1_set_sandbox_engine(ctx, sandbox_engine);
    if (app_id && *app_id)
        wp_security_context_v1_set_app_id(ctx, app_id);
    if (instance_id && *instance_id)
        wp_security_context_v1_set_instance_id(ctx, instance_id);
    wp_security_context_v1_commit(ctx);

    if (wl_display_roundtrip(display) < 0) {
        int proto_err = wl_display_get_error(display);
        wp_security_context_v1_destroy(ctx);
        wp_security_context_manager_v1_destroy(state.manager);
        wl_registry_destroy(registry);
        wl_display_disconnect(display);
        close(close_pipe[0]);
        close(close_pipe[1]);
        close(listen_fd);
        cleanup_on_abort(owned_dir, listen_socket);
        errx(1, "wp_security_context_v1 commit failed (error %d)", proto_err);
    }

    wp_security_context_v1_destroy(ctx);
    wp_security_context_manager_v1_destroy(state.manager);
    wl_registry_destroy(registry);
    (void)wl_display_flush(display);
    close(close_pipe[0]);
    close(listen_fd);
    wl_display_disconnect(display);

    if (handoff) {
        if (fcntl(close_pipe[1], F_SETFD, 0) < 0) {
            close(close_pipe[1]);
            cleanup_on_abort(owned_dir, listen_socket);
            err(1, "fcntl(close_pipe[1])");
        }
        append_env_list("BWRAP_EXEC_HOLD_FDS", close_pipe[1]);
        if (owned_dir && !getenv("BWRAP_EXEC_CLEANUP_DIR")) {
            if (setenv("BWRAP_EXEC_CLEANUP_DIR", owned_dir, 1) < 0)
                err(1, "setenv(BWRAP_EXEC_CLEANUP_DIR)");
        }
        execvp(cmd[0], cmd);
        int saved = errno;
        close(close_pipe[1]);
        cleanup_on_abort(owned_dir, listen_socket);
        errno = saved;
        err(127, "%s", cmd[0]);
    }

    if (!listen_socket_opt && owned_dir) {
        if (setenv("XDG_RUNTIME_DIR", owned_dir, 1) < 0 ||
            setenv("WAYLAND_DISPLAY", "wayland-0", 1) < 0) {
            close(close_pipe[1]);
            cleanup_on_abort(owned_dir, listen_socket);
            err(1, "setenv");
        }
    }
    return supervise_child(cmd, close_pipe[1], owned_dir, listen_socket);
}
