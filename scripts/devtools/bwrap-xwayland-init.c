#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/random.h>
#include <sys/signalfd.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define FAMILY_WILD 0xffff
#define READY_TIMEOUT_MS 15000
#define STOP_TIMEOUT_MS 2000

static const int handled_signals[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGCHLD};
#define HANDLED_SIGNAL_COUNT (sizeof(handled_signals) / sizeof(handled_signals[0]))

static long long monotonic_ms(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) < 0)
        err(1, "clock_gettime");
    return (long long)ts.tv_sec * 1000LL + ts.tv_nsec / 1000000LL;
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

static void write_all(int fd, const void *buf, size_t len)
{
    const char *p = buf;
    size_t done = 0;
    while (done < len) {
        ssize_t n = write(fd, p + done, len - done);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            err(1, "write(.Xauthority)");
        }
        done += (size_t)n;
    }
}

static void write_xau_field(int fd, const void *data, uint16_t len)
{
    uint16_t net_len = htons(len);
    write_all(fd, &net_len, sizeof(net_len));
    if (len > 0)
        write_all(fd, data, len);
}

static void create_xauthority(const char *xauth_path, const char *display_num)
{
    unsigned char cookie[16];
    size_t got = 0;
    while (got < sizeof(cookie)) {
        ssize_t n = getrandom(cookie + got, sizeof(cookie) - got, 0);
        if (n < 0) {
            if (errno == EINTR)
                continue;
            err(1, "getrandom");
        }
        got += (size_t)n;
    }

    (void)unlink(xauth_path);
    int fd = open(xauth_path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600);
    if (fd < 0)
        err(1, "open(%s)", xauth_path);
    if (fchmod(fd, 0600) < 0)
        err(1, "fchmod(%s)", xauth_path);

    uint16_t family = htons(FAMILY_WILD);
    write_all(fd, &family, sizeof(family));
    write_xau_field(fd, "", 0);
    write_xau_field(fd, display_num, (uint16_t)strlen(display_num));
    static const char auth_name[] = "MIT-MAGIC-COOKIE-1";
    write_xau_field(fd, auth_name, sizeof(auth_name) - 1);
    write_xau_field(fd, cookie, sizeof(cookie));

    explicit_bzero(cookie, sizeof(cookie));
    if (close(fd) < 0)
        err(1, "close(%s)", xauth_path);
}

static bool has_ready_line(char *msg, size_t len)
{
    msg[len] = '\0';
    char *save = NULL;
    for (char *line = strtok_r(msg, "\r\n", &save); line; line = strtok_r(NULL, "\r\n", &save)) {
        if (strcmp(line, "READY=1") == 0)
            return true;
    }
    return false;
}

static void stop_satellite(pid_t sat_pid, int signal_fd)
{
    if (sat_pid <= 1)
        return;
    int st;
    pid_t r = waitpid(sat_pid, &st, WNOHANG);
    if (r == sat_pid || (r < 0 && errno == ECHILD))
        return;

    (void)kill(sat_pid, SIGTERM);
    long long deadline = monotonic_ms() + STOP_TIMEOUT_MS;
    struct pollfd pfd = {.fd = signal_fd, .events = POLLIN};
    for (;;) {
        do {
            r = waitpid(sat_pid, &st, WNOHANG);
        } while (r < 0 && errno == EINTR);
        if (r == sat_pid || (r < 0 && errno == ECHILD))
            return;

        long long remaining = deadline - monotonic_ms();
        if (remaining <= 0) {
            (void)kill(sat_pid, SIGKILL);
            while (waitpid(sat_pid, &st, 0) < 0 && errno == EINTR) {
            }
            return;
        }
        if (poll(&pfd, 1, (int)(remaining < 50 ? remaining : 50)) > 0 && (pfd.revents & POLLIN)) {
            struct signalfd_siginfo ev;
            while (read(signal_fd, &ev, sizeof(ev)) > 0) {
            }
        }
    }
}

int main(int argc, char **argv)
{
    const char *satellite_bin = NULL;
    const char *immodules_cache = NULL;
    const char *tmp_dir = "/tmp";
    const char *display_num = "0";

    int idx = 1;
    while (idx < argc && strcmp(argv[idx], "--") != 0) {
        const char *arg = argv[idx];
        if (strcmp(arg, "--satellite") == 0 && idx + 1 < argc) {
            satellite_bin = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--immodules-cache") == 0 && idx + 1 < argc) {
            immodules_cache = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--tmp-dir") == 0 && idx + 1 < argc) {
            tmp_dir = argv[idx + 1];
            idx += 2;
        } else if (strcmp(arg, "--display") == 0 && idx + 1 < argc) {
            display_num = argv[idx + 1];
            idx += 2;
        } else {
            errx(2, "unknown option: %s", arg);
        }
    }
    if (!satellite_bin || !immodules_cache || idx >= argc || strcmp(argv[idx], "--") != 0 ||
        idx + 1 >= argc) {
        errx(2,
             "usage: bwrap-xwayland-init --satellite BIN --immodules-cache PATH "
             "[--tmp-dir DIR] [--display NUM] -- COMMAND [ARG...]");
    }
    char **cmd = &argv[idx + 1];

    const char *wl_disp = getenv("WAYLAND_DISPLAY");
    if (!wl_disp || !*wl_disp) {
        unsetenv("NIXOS_OZONE_WL");
        execvp(cmd[0], cmd);
        err(127, "%s", cmd[0]);
    }

    char wl_sock_path[PATH_MAX];
    if (wl_disp[0] == '/') {
        if (snprintf(wl_sock_path, sizeof(wl_sock_path), "%s", wl_disp) >= (int)sizeof(wl_sock_path))
            errx(1, "WAYLAND_DISPLAY path too long");
    } else {
        const char *xdg_rt = getenv("XDG_RUNTIME_DIR");
        if (!xdg_rt || xdg_rt[0] != '/')
            errx(1, "XDG_RUNTIME_DIR must be an absolute path when WAYLAND_DISPLAY is set");
        if (snprintf(wl_sock_path, sizeof(wl_sock_path), "%s/%s", xdg_rt, wl_disp) >=
            (int)sizeof(wl_sock_path))
            errx(1, "Wayland socket path too long");
    }
    struct stat st;
    if (stat(wl_sock_path, &st) < 0 || !S_ISSOCK(st.st_mode))
        errx(1, "Wayland socket %s is unavailable", wl_sock_path);

    char x11_dir[PATH_MAX], xauth_path[PATH_MAX], x11_sock_path[PATH_MAX], sat_rt[PATH_MAX];
    if (snprintf(x11_dir, sizeof(x11_dir), "%s/.X11-unix", tmp_dir) >= (int)sizeof(x11_dir) ||
        snprintf(xauth_path, sizeof(xauth_path), "%s/.Xauthority", tmp_dir) >=
            (int)sizeof(xauth_path) ||
        snprintf(x11_sock_path, sizeof(x11_sock_path), "%s/.X11-unix/X%s", tmp_dir, display_num) >=
            (int)sizeof(x11_sock_path) ||
        snprintf(sat_rt, sizeof(sat_rt), "%s/.xwls-XXXXXX", tmp_dir) >= (int)sizeof(sat_rt)) {
        errx(1, "XWayland temporary path too long");
    }

    if (mkdir(x11_dir, 01777) < 0 && errno != EEXIST)
        err(1, "mkdir(%s)", x11_dir);
    if (chmod(x11_dir, 01777) < 0)
        err(1, "chmod(%s)", x11_dir);

    create_xauthority(xauth_path, display_num);

    mode_t old_umask = umask(0077);
    if (!mkdtemp(sat_rt)) {
        umask(old_umask);
        err(1, "mkdtemp(%s)", sat_rt);
    }
    umask(old_umask);
    if (chmod(sat_rt, 0700) < 0) {
        cleanup_flat_dir(sat_rt);
        err(1, "chmod(%s)", sat_rt);
    }

    char sat_wl_link[PATH_MAX], notify_path[PATH_MAX];
    if (snprintf(sat_wl_link, sizeof(sat_wl_link), "%s/wayland-0", sat_rt) >=
            (int)sizeof(sat_wl_link) ||
        snprintf(notify_path, sizeof(notify_path), "%s/notify.sock", sat_rt) >=
            (int)sizeof(notify_path)) {
        cleanup_flat_dir(sat_rt);
        errx(1, "satellite runtime path too long");
    }
    if (symlink(wl_sock_path, sat_wl_link) < 0) {
        cleanup_flat_dir(sat_rt);
        err(1, "symlink(%s)", sat_wl_link);
    }

    struct sockaddr_un notify_addr;
    memset(&notify_addr, 0, sizeof(notify_addr));
    notify_addr.sun_family = AF_UNIX;
    if (strlen(notify_path) >= sizeof(notify_addr.sun_path)) {
        cleanup_flat_dir(sat_rt);
        errx(1, "NOTIFY_SOCKET path too long: %s", notify_path);
    }
    memcpy(notify_addr.sun_path, notify_path, strlen(notify_path) + 1);

    int notify_fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (notify_fd < 0) {
        cleanup_flat_dir(sat_rt);
        err(1, "socket(NOTIFY_SOCKET)");
    }
    if (bind(notify_fd, (struct sockaddr *)&notify_addr, sizeof(notify_addr)) < 0) {
        int saved = errno;
        close(notify_fd);
        cleanup_flat_dir(sat_rt);
        errno = saved;
        err(1, "bind(%s)", notify_path);
    }

    sigset_t mask, original_mask;
    sigemptyset(&mask);
    for (size_t i = 0; i < HANDLED_SIGNAL_COUNT; i++)
        sigaddset(&mask, handled_signals[i]);
    if (sigprocmask(SIG_BLOCK, &mask, &original_mask) < 0)
        err(1, "sigprocmask");

    int sfd = signalfd(-1, &mask, SFD_CLOEXEC | SFD_NONBLOCK);
    if (sfd < 0)
        err(1, "signalfd");

    pid_t supervisor = getpid();
    pid_t sat_pid = fork();
    if (sat_pid < 0) {
        close(sfd);
        close(notify_fd);
        cleanup_flat_dir(sat_rt);
        err(1, "fork(xwayland-satellite)");
    }
    if (sat_pid == 0) {
        if (prctl(PR_SET_PDEATHSIG, SIGTERM) < 0)
            err(1, "prctl(PR_SET_PDEATHSIG)");
        if (getppid() != supervisor)
            _exit(128 + SIGTERM);
        if (sigprocmask(SIG_SETMASK, &original_mask, NULL) < 0)
            err(1, "sigprocmask");
        if (setenv("XDG_RUNTIME_DIR", sat_rt, 1) < 0 ||
            setenv("WAYLAND_DISPLAY", "wayland-0", 1) < 0 ||
            setenv("NOTIFY_SOCKET", notify_path, 1) < 0)
            err(1, "setenv");

        char display_arg[32];
        snprintf(display_arg, sizeof(display_arg), ":%s", display_num);
        char *sat_argv[] = {
            (char *)satellite_bin,
            display_arg,
            "-nolisten",
            "local",
            "-nolisten",
            "tcp",
            "-auth",
            xauth_path,
            NULL,
        };
        execv(satellite_bin, sat_argv);
        err(127, "%s", satellite_bin);
    }

    long long ready_deadline = monotonic_ms() + READY_TIMEOUT_MS;
    bool ready = false;
    struct pollfd wait_fds[] = {
        {.fd = notify_fd, .events = POLLIN},
        {.fd = sfd, .events = POLLIN},
    };
    while (!ready) {
        int sat_status;
        pid_t r;
        do {
            r = waitpid(sat_pid, &sat_status, WNOHANG);
        } while (r < 0 && errno == EINTR);
        if (r == sat_pid) {
            close(notify_fd);
            close(sfd);
            cleanup_flat_dir(sat_rt);
            int code = WIFEXITED(sat_status) ? WEXITSTATUS(sat_status) : 128 + WTERMSIG(sat_status);
            errx(code ? code : 1, "xwayland-satellite exited before signaling READY=1");
        }

        long long remaining = ready_deadline - monotonic_ms();
        if (remaining <= 0) {
            stop_satellite(sat_pid, sfd);
            close(notify_fd);
            close(sfd);
            cleanup_flat_dir(sat_rt);
            errx(1, "timed out waiting for xwayland-satellite READY=1");
        }

        int rc = poll(wait_fds, 2, (int)(remaining < 100 ? remaining : 100));
        if (rc < 0) {
            if (errno == EINTR)
                continue;
            err(1, "poll");
        }
        if (wait_fds[0].revents & POLLIN) {
            char msg[1024];
            ssize_t n = recv(notify_fd, msg, sizeof(msg) - 1, MSG_DONTWAIT);
            if (n > 0 && has_ready_line(msg, (size_t)n))
                ready = true;
        }
        if (wait_fds[1].revents & POLLIN) {
            struct signalfd_siginfo ev;
            while (read(sfd, &ev, sizeof(ev)) == sizeof(ev)) {
                if (ev.ssi_signo != SIGCHLD) {
                    stop_satellite(sat_pid, sfd);
                    close(notify_fd);
                    close(sfd);
                    cleanup_flat_dir(sat_rt);
                    return 128 + (int)ev.ssi_signo;
                }
            }
        }
    }

    close(notify_fd);
    (void)unlink(notify_path);

    if (stat(x11_sock_path, &st) < 0 || !S_ISSOCK(st.st_mode)) {
        stop_satellite(sat_pid, sfd);
        close(sfd);
        cleanup_flat_dir(sat_rt);
        errx(1, "xwayland-satellite did not create X11 socket %s", x11_sock_path);
    }

    char client_display[PATH_MAX];
    if (snprintf(client_display, sizeof(client_display), "unix:%s", x11_sock_path) >=
        (int)sizeof(client_display)) {
        stop_satellite(sat_pid, sfd);
        close(sfd);
        cleanup_flat_dir(sat_rt);
        errx(1, "DISPLAY value too long");
    }

    pid_t app_pid = fork();
    if (app_pid < 0) {
        stop_satellite(sat_pid, sfd);
        close(sfd);
        cleanup_flat_dir(sat_rt);
        err(1, "fork(application)");
    }
    if (app_pid == 0) {
        if (sigprocmask(SIG_SETMASK, &original_mask, NULL) < 0)
            err(1, "sigprocmask");
        unsetenv("NIXOS_OZONE_WL");
        unsetenv("NOTIFY_SOCKET");
        unsetenv("WAYLAND_DISPLAY");
        if (setenv("DISPLAY", client_display, 1) < 0 ||
            setenv("XAUTHORITY", xauth_path, 1) < 0 ||
            setenv("GTK_IM_MODULE", "fcitx", 1) < 0 ||
            setenv("GTK_IM_MODULE_FILE", immodules_cache, 1) < 0)
            err(1, "setenv");
        execvp(cmd[0], cmd);
        err(127, "%s", cmd[0]);
    }

    struct pollfd app_pfd = {.fd = sfd, .events = POLLIN};
    for (;;) {
        int app_status;
        pid_t r;
        do {
            r = waitpid(app_pid, &app_status, WNOHANG);
        } while (r < 0 && errno == EINTR);
        if (r == app_pid) {
            stop_satellite(sat_pid, sfd);
            close(sfd);
            cleanup_flat_dir(sat_rt);
            if (WIFEXITED(app_status))
                return WEXITSTATUS(app_status);
            if (WIFSIGNALED(app_status))
                return 128 + WTERMSIG(app_status);
            return 1;
        }

        if (sat_pid > 1) {
            int sat_status;
            do {
                r = waitpid(sat_pid, &sat_status, WNOHANG);
            } while (r < 0 && errno == EINTR);
            if (r == sat_pid)
                sat_pid = -1;
        }

        if (poll(&app_pfd, 1, -1) < 0) {
            if (errno == EINTR)
                continue;
            err(1, "poll");
        }
        while (app_pfd.revents & POLLIN) {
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
                (void)kill(app_pid, (int)ev.ssi_signo);
        }
    }
}
