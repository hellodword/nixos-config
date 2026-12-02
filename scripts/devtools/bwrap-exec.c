#define _GNU_SOURCE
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
#include <sys/pidfd.h>
#include <sys/prctl.h>
#include <sys/signalfd.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

static const int signals[] = {SIGTERM, SIGINT, SIGHUP, SIGQUIT, SIGCHLD};
#define SIGNAL_COUNT (sizeof(signals) / sizeof(signals[0]))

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

static void exec_bwrap(int argc, char **argv, int info_fd, const sigset_t *original_mask)
{
    if (setpgid(0, 0) < 0)
        err(1, "setpgid");
    // Discard any group signal received between fork and setpgid. The
    // supervisor received it too and will deliver it to the sandbox.
    set_handlers(SIG_IGN);
    set_handlers(SIG_DFL);
    if (fcntl(info_fd, F_SETFD, 0) < 0)
        err(1, "fcntl(info_fd)");

    char fd[32];
    snprintf(fd, sizeof(fd), "%d", info_fd);
    char **args = calloc((size_t)argc + 2, sizeof(*args));
    if (!args)
        err(1, "calloc");
    args[0] = argv[1];
    args[1] = "--info-fd";
    args[2] = fd;
    memcpy(args + 3, argv + 2, ((size_t)argc - 1) * sizeof(*args));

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

static int open_child_pidfd(pid_t child, pid_t bwrap)
{
    int fd = syscall(SYS_pidfd_open, child, 0);
    if (fd < 0) {
        if (errno != ESRCH)
            err(1, "pidfd_open(%d)", child);
        return -1;
    }
    // bwrap is still unreaped and forks no more children after --info-fd.
    FILE *status = open_proc(child, "status");
    if (status) {
        char expected[32], line[128];
        snprintf(expected, sizeof(expected), "PPid:\t%d\n", bwrap);
        while (fgets(line, sizeof(line), status)) {
            if (strcmp(line, expected) == 0) {
                fclose(status);
                return fd;
            }
        }
        fclose(status);
    }
    close(fd);
    return -1;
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
    if (argc < 2)
        errx(2, "usage: bwrap-exec BWRAP [OPTION...] -- COMMAND [ARG...]");
    sigset_t mask, original_mask, pending;
    sigemptyset(&mask);
    sigemptyset(&pending);
    for (size_t i = 0; i < SIGNAL_COUNT; i++)
        sigaddset(&mask, signals[i]);
    if (sigprocmask(SIG_BLOCK, &mask, &original_mask) < 0)
        err(1, "sigprocmask");
    set_handlers(SIG_DFL);

    // The wrapper puts --die-with-parent first when it requests this contract.
    bool linked = argc > 2 && strcmp(argv[2], "--die-with-parent") == 0;
    bool as_pid_1 = false;
    for (int i = 2; i < argc && strcmp(argv[i], "--") != 0; i++) {
        // The generated wrapper passes arbitrary environment values before --.
        if (strcmp(argv[i], "--setenv") == 0) {
            i += 2;
        } else if (strcmp(argv[i], "--as-pid-1") == 0) {
            as_pid_1 = true;
            break;
        }
    }
    if (linked)
        die_with_parent(getppid());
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
        exec_bwrap(argc, argv, info_pipe[1], &original_mask);
    }
    close(info_pipe[1]);

    struct pollfd fds[] = {{info_pipe[0], POLLIN, 0}, {signal_fd, POLLIN, 0}};
    char info[4096];
    size_t used = 0;
    pid_t child = 0;
    bool parsed = false;
    int child_fd = -1;
    for (;;) {
        if (poll(fds, 2, sigisemptyset(&pending) ? -1 : 5) < 0) {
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
                    child_fd = open_child_pidfd(child, bwrap);
                    if (child_fd < 0)
                        child = 0;
                    used = 0;
                } else if (used == sizeof(info) - 1) {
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
            if (WIFEXITED(status))
                return WEXITSTATUS(status);
            if (WIFSIGNALED(status))
                return 128 + WTERMSIG(status);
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
