#define _GNU_SOURCE
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#define MAX_SECRET_ENV_BYTES (16 * 1024 * 1024)
#define REQUIRED_SEALS (F_SEAL_SHRINK | F_SEAL_GROW | F_SEAL_WRITE | F_SEAL_SEAL)

int main(int argc, char **argv)
{
    if (argc < 4 || strcmp(argv[2], "--") != 0)
        errx(2, "usage: bwrap-secret-env FD -- COMMAND [ARG...]");

    char *end = NULL;
    errno = 0;
    long parsed_fd = strtol(argv[1], &end, 10);
    if (errno || !end || *end != '\0' || parsed_fd < 3 || parsed_fd > INT_MAX)
        errx(2, "invalid secret environment fd: %s", argv[1]);
    int mfd = (int)parsed_fd;

    int seals = fcntl(mfd, F_GET_SEALS);
    if (seals < 0)
        err(1, "fcntl(F_GET_SEALS)");
    if ((seals & REQUIRED_SEALS) != REQUIRED_SEALS)
        errx(1, "secret environment memfd lacks required seals (0x%x)", seals);

    struct stat st;
    if (fstat(mfd, &st) < 0)
        err(1, "fstat(secret memfd)");
    if (st.st_size < 0 || st.st_size > MAX_SECRET_ENV_BYTES)
        errx(1, "invalid secret environment payload size");

    size_t size = (size_t)st.st_size;
    char *buf = NULL;
    if (size > 0) {
        buf = malloc(size);
        if (!buf)
            err(1, "malloc");
        size_t offset = 0;
        while (offset < size) {
            ssize_t n = pread(mfd, buf + offset, size - offset, (off_t)offset);
            if (n < 0) {
                if (errno == EINTR)
                    continue;
                explicit_bzero(buf, size);
                err(1, "pread(secret memfd)");
            }
            if (n == 0) {
                explicit_bzero(buf, size);
                errx(1, "unexpected EOF reading secret memfd");
            }
            offset += (size_t)n;
        }
    }

    char extra;
    ssize_t tail;
    do {
        tail = pread(mfd, &extra, 1, (off_t)size);
    } while (tail < 0 && errno == EINTR);
    if (tail != 0) {
        if (buf)
            explicit_bzero(buf, size);
        errx(1, "unexpected trailing data in secret memfd");
    }

    if (close(mfd) < 0) {
        if (buf)
            explicit_bzero(buf, size);
        err(1, "close(secret memfd)");
    }

    if (size > 0) {
        if (buf[size - 1] != '\0') {
            explicit_bzero(buf, size);
            errx(1, "unterminated secret environment entry");
        }
        size_t pos = 0;
        while (pos < size) {
            char *entry = buf + pos;
            size_t len = strlen(entry);
            char *eq = memchr(entry, '=', len);
            if (!eq || eq == entry) {
                explicit_bzero(buf, size);
                errx(1, "malformed secret environment entry");
            }
            *eq = '\0';
            if (setenv(entry, eq + 1, 1) < 0) {
                explicit_bzero(buf, size);
                err(1, "setenv");
            }
            pos += len + 1;
        }
        explicit_bzero(buf, size);
        free(buf);
    }

    execv(argv[3], &argv[3]);
    err(127, "%s", argv[3]);
}
