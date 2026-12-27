#define _GNU_SOURCE
#include <err.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>
#include <wayland-client.h>
#include <wayland-server-core.h>
#include <wayland-server-protocol.h>

#include "security-context-v1-client-protocol.h"
#include "security-context-v1-server-protocol.h"

struct compositor_state;

struct secctx_instance {
    struct compositor_state *comp;
    int listen_fd;
    int close_fd;
    char *sandbox_engine;
    char *app_id;
    char *instance_id;
    bool committed;
    bool close_open_at_commit;
    bool close_open_during_client;
    bool close_hup_observed;
    int accepted_clients;
    struct wl_event_source *listen_source;
    struct wl_event_source *close_source;
};

struct sandboxed_client {
    struct wl_listener destroy_listener;
    struct wl_client *client;
    struct wl_list link;
};

struct compositor_state {
    struct wl_display *display;
    struct wl_global *secctx_global;
    struct wl_list sandboxed_clients;
    struct secctx_instance *last_ctx;
    bool exit_on_close;
};

static bool is_fd_open_without_hup(int fd)
{
    if (fd < 0)
        return false;
    struct pollfd pfd = {.fd = fd, .events = POLLIN};
    int rc;
    do {
        rc = poll(&pfd, 1, 0);
    } while (rc < 0 && errno == EINTR);
    if (rc < 0)
        return false;
    return (pfd.revents & (POLLHUP | POLLERR | POLLNVAL)) == 0;
}

static void on_sandboxed_client_destroy(struct wl_listener *listener, void *data)
{
    (void)data;
    struct sandboxed_client *sc = wl_container_of(listener, sc, destroy_listener);
    wl_list_remove(&sc->link);
    free(sc);
}

static bool global_filter(const struct wl_client *client, const struct wl_global *global,
                          void *data)
{
    struct compositor_state *comp = data;
    if (global != comp->secctx_global)
        return true;
    struct sandboxed_client *sc;
    wl_list_for_each(sc, &comp->sandboxed_clients, link) {
        if (sc->client == client)
            return false;
    }
    return true;
}

static void stop_secctx_sources(struct secctx_instance *inst)
{
    if (inst->listen_source) {
        wl_event_source_remove(inst->listen_source);
        inst->listen_source = NULL;
    }
    if (inst->close_source) {
        wl_event_source_remove(inst->close_source);
        inst->close_source = NULL;
    }
    if (inst->listen_fd >= 0) {
        close(inst->listen_fd);
        inst->listen_fd = -1;
    }
    if (inst->close_fd >= 0) {
        close(inst->close_fd);
        inst->close_fd = -1;
    }
}

static int on_secctx_listen_readable(int fd, uint32_t mask, void *data)
{
    (void)mask;
    struct secctx_instance *inst = data;
    int client_fd = accept4(fd, NULL, NULL, SOCK_CLOEXEC);
    if (client_fd < 0)
        return 0;
    if (is_fd_open_without_hup(inst->close_fd))
        inst->close_open_during_client = true;
    struct wl_client *client = wl_client_create(inst->comp->display, client_fd);
    if (!client) {
        close(client_fd);
        return 0;
    }
    struct sandboxed_client *sc = calloc(1, sizeof(*sc));
    if (!sc)
        err(1, "calloc");
    sc->client = client;
    sc->destroy_listener.notify = on_sandboxed_client_destroy;
    wl_client_add_destroy_listener(client, &sc->destroy_listener);
    wl_list_insert(&inst->comp->sandboxed_clients, &sc->link);
    inst->accepted_clients++;
    return 0;
}

static int on_secctx_close_event(int fd, uint32_t mask, void *data)
{
    (void)fd;
    struct secctx_instance *inst = data;
    if (mask & (WL_EVENT_HANGUP | WL_EVENT_ERROR)) {
        inst->close_hup_observed = true;
        stop_secctx_sources(inst);
        if (inst->comp->exit_on_close)
            wl_display_terminate(inst->comp->display);
    }
    return 0;
}

static void secctx_destroy(struct wl_client *client, struct wl_resource *resource)
{
    (void)client;
    wl_resource_destroy(resource);
}

static void secctx_set_sandbox_engine(struct wl_client *client, struct wl_resource *resource,
                                      const char *name)
{
    (void)client;
    struct secctx_instance *inst = wl_resource_get_user_data(resource);
    if (inst->committed) {
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_V1_ERROR_ALREADY_USED,
                               "already committed");
        return;
    }
    if (inst->sandbox_engine) {
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_V1_ERROR_ALREADY_SET,
                               "sandbox_engine already set");
        return;
    }
    inst->sandbox_engine = strdup(name);
}

static void secctx_set_app_id(struct wl_client *client, struct wl_resource *resource,
                              const char *app_id)
{
    (void)client;
    struct secctx_instance *inst = wl_resource_get_user_data(resource);
    if (inst->committed) {
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_V1_ERROR_ALREADY_USED,
                               "already committed");
        return;
    }
    if (inst->app_id) {
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_V1_ERROR_ALREADY_SET,
                               "app_id already set");
        return;
    }
    inst->app_id = strdup(app_id);
}

static void secctx_set_instance_id(struct wl_client *client, struct wl_resource *resource,
                                   const char *instance_id)
{
    (void)client;
    struct secctx_instance *inst = wl_resource_get_user_data(resource);
    if (inst->committed) {
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_V1_ERROR_ALREADY_USED,
                               "already committed");
        return;
    }
    if (inst->instance_id) {
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_V1_ERROR_ALREADY_SET,
                               "instance_id already set");
        return;
    }
    inst->instance_id = strdup(instance_id);
}

static void secctx_commit(struct wl_client *client, struct wl_resource *resource)
{
    (void)client;
    struct secctx_instance *inst = wl_resource_get_user_data(resource);
    if (inst->committed) {
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_V1_ERROR_ALREADY_USED,
                               "already committed");
        return;
    }
    inst->committed = true;
    inst->close_open_at_commit = is_fd_open_without_hup(inst->close_fd);
    struct wl_event_loop *loop = wl_display_get_event_loop(inst->comp->display);
    if (!inst->close_open_at_commit) {
        inst->close_hup_observed = true;
        stop_secctx_sources(inst);
        if (inst->comp->exit_on_close)
            wl_display_terminate(inst->comp->display);
        return;
    }
    inst->listen_source =
        wl_event_loop_add_fd(loop, inst->listen_fd, WL_EVENT_READABLE, on_secctx_listen_readable,
                             inst);
    inst->close_source =
        wl_event_loop_add_fd(loop, inst->close_fd, WL_EVENT_HANGUP | WL_EVENT_ERROR,
                             on_secctx_close_event, inst);
}

static const struct wp_security_context_v1_interface secctx_impl = {
    .destroy = secctx_destroy,
    .set_sandbox_engine = secctx_set_sandbox_engine,
    .set_app_id = secctx_set_app_id,
    .set_instance_id = secctx_set_instance_id,
    .commit = secctx_commit,
};

static void manager_destroy(struct wl_client *client, struct wl_resource *resource)
{
    (void)client;
    wl_resource_destroy(resource);
}

static void manager_create_listener(struct wl_client *client, struct wl_resource *resource,
                                    uint32_t id, int32_t listen_fd, int32_t close_fd)
{
    struct compositor_state *comp = wl_resource_get_user_data(resource);
    int accept_conn = 0;
    socklen_t opt_len = sizeof(accept_conn);
    if (getsockopt(listen_fd, SOL_SOCKET, SO_ACCEPTCONN, &accept_conn, &opt_len) < 0 ||
        !accept_conn) {
        close(listen_fd);
        close(close_fd);
        wl_resource_post_error(resource, WP_SECURITY_CONTEXT_MANAGER_V1_ERROR_INVALID_LISTEN_FD,
                               "listen_fd is not a listening socket");
        return;
    }

    struct secctx_instance *inst = calloc(1, sizeof(*inst));
    if (!inst)
        err(1, "calloc");
    inst->comp = comp;
    inst->listen_fd = listen_fd;
    inst->close_fd = close_fd;
    comp->last_ctx = inst;

    struct wl_resource *ctx_res =
        wl_resource_create(client, &wp_security_context_v1_interface, 1, id);
    if (!ctx_res) {
        wl_client_post_no_memory(client);
        return;
    }
    wl_resource_set_implementation(ctx_res, &secctx_impl, inst, NULL);
}

static const struct wp_security_context_manager_v1_interface manager_impl = {
    .destroy = manager_destroy,
    .create_listener = manager_create_listener,
};

static void bind_manager(struct wl_client *client, void *data, uint32_t version, uint32_t id)
{
    (void)version;
    struct compositor_state *comp = data;
    struct wl_resource *res =
        wl_resource_create(client, &wp_security_context_manager_v1_interface, 1, id);
    if (!res) {
        wl_client_post_no_memory(client);
        return;
    }
    wl_resource_set_implementation(res, &manager_impl, comp, NULL);
}

static void bind_dummy_shm(struct wl_client *client, void *data, uint32_t version, uint32_t id)
{
    (void)data;
    (void)version;
    struct wl_resource *res = wl_resource_create(client, &wl_shm_interface, 1, id);
    if (!res)
        wl_client_post_no_memory(client);
}

static int on_term_signal(int sig, void *data)
{
    (void)sig;
    struct wl_display *display = data;
    wl_display_terminate(display);
    return 0;
}

static void write_json_string(FILE *fp, const char *s)
{
    if (!s) {
        fputs("null", fp);
        return;
    }
    fputc('"', fp);
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        if (*p == '"' || *p == '\\') {
            fputc('\\', fp);
            fputc(*p, fp);
        } else if (*p < 0x20) {
            fprintf(fp, "\\u%04x", *p);
        } else {
            fputc(*p, fp);
        }
    }
    fputc('"', fp);
}

static int run_server(int argc, char **argv)
{
    const char *socket_path = NULL;
    const char *report_path = NULL;
    bool advertise_secctx = true;
    bool exit_on_close = false;

    for (int i = 2; i < argc; i++) {
        if (strcmp(argv[i], "--socket") == 0 && i + 1 < argc) {
            socket_path = argv[++i];
        } else if (strcmp(argv[i], "--report") == 0 && i + 1 < argc) {
            report_path = argv[++i];
        } else if (strcmp(argv[i], "--no-secctx") == 0) {
            advertise_secctx = false;
        } else if (strcmp(argv[i], "--exit-on-close") == 0) {
            exit_on_close = true;
        } else {
            errx(2, "unknown server option: %s", argv[i]);
        }
    }
    if (!socket_path)
        errx(2, "--server requires --socket PATH");

    struct compositor_state comp = {
        .display = wl_display_create(),
        .exit_on_close = exit_on_close,
    };
    if (!comp.display)
        errx(1, "wl_display_create failed");
    wl_list_init(&comp.sandboxed_clients);
    wl_display_set_global_filter(comp.display, global_filter, &comp);

    if (!wl_global_create(comp.display, &wl_shm_interface, 1, NULL, bind_dummy_shm))
        errx(1, "wl_global_create(wl_shm) failed");
    if (advertise_secctx) {
        comp.secctx_global =
            wl_global_create(comp.display, &wp_security_context_manager_v1_interface, 1, &comp,
                             bind_manager);
        if (!comp.secctx_global)
            errx(1, "wl_global_create(wp_security_context_manager_v1) failed");
    }

    if (wl_display_add_socket(comp.display, socket_path) < 0)
        err(1, "wl_display_add_socket(%s)", socket_path);

    struct wl_event_loop *loop = wl_display_get_event_loop(comp.display);
    struct wl_event_source *sigterm_src =
        wl_event_loop_add_signal(loop, SIGTERM, on_term_signal, comp.display);
    struct wl_event_source *sigint_src =
        wl_event_loop_add_signal(loop, SIGINT, on_term_signal, comp.display);

    puts("READY");
    fflush(stdout);

    wl_display_run(comp.display);

    if (report_path) {
        FILE *fp = fopen(report_path, "we");
        if (!fp)
            err(1, "fopen(%s)", report_path);
        struct secctx_instance *inst = comp.last_ctx;
        fprintf(fp, "{\"created\":%s", inst ? "true" : "false");
        if (inst) {
            fputs(",\"sandbox_engine\":", fp);
            write_json_string(fp, inst->sandbox_engine);
            fputs(",\"app_id\":", fp);
            write_json_string(fp, inst->app_id);
            fputs(",\"instance_id\":", fp);
            write_json_string(fp, inst->instance_id);
            fprintf(fp,
                    ",\"committed\":%s,\"close_open_at_commit\":%s,"
                    "\"close_open_during_client\":%s,\"close_hup_observed\":%s,"
                    "\"accepted_clients\":%d",
                    inst->committed ? "true" : "false",
                    inst->close_open_at_commit ? "true" : "false",
                    inst->close_open_during_client ? "true" : "false",
                    inst->close_hup_observed ? "true" : "false",
                    inst->accepted_clients);
        }
        fputs("}\n", fp);
        fclose(fp);
    }

    if (comp.last_ctx) {
        stop_secctx_sources(comp.last_ctx);
        free(comp.last_ctx->sandbox_engine);
        free(comp.last_ctx->app_id);
        free(comp.last_ctx->instance_id);
        free(comp.last_ctx);
    }
    if (sigterm_src)
        wl_event_source_remove(sigterm_src);
    if (sigint_src)
        wl_event_source_remove(sigint_src);
    wl_display_destroy(comp.display);
    return 0;
}

struct probe_state {
    bool saw_shm;
    bool saw_secctx;
};

static void probe_global(void *data, struct wl_registry *registry, uint32_t name,
                         const char *interface, uint32_t version)
{
    (void)registry;
    (void)name;
    (void)version;
    struct probe_state *st = data;
    if (strcmp(interface, "wl_shm") == 0)
        st->saw_shm = true;
    if (strcmp(interface, wp_security_context_manager_v1_interface.name) == 0)
        st->saw_secctx = true;
}

static void probe_global_remove(void *data, struct wl_registry *registry, uint32_t name)
{
    (void)data;
    (void)registry;
    (void)name;
}

static const struct wl_registry_listener probe_listener = {
    .global = probe_global,
    .global_remove = probe_global_remove,
};

static int run_client_probe(bool wait_stdin)
{
    struct wl_display *display = wl_display_connect(NULL);
    if (!display)
        errx(1, "wl_display_connect failed");
    struct probe_state st = {0};
    struct wl_registry *reg = wl_display_get_registry(display);
    if (!reg || wl_registry_add_listener(reg, &probe_listener, &st) < 0 ||
        wl_display_roundtrip(display) < 0)
        errx(1, "client probe roundtrip failed");

    printf("{\"saw_shm\":%s,\"saw_secctx\":%s,\"wayland_display\":",
           st.saw_shm ? "true" : "false", st.saw_secctx ? "true" : "false");
    write_json_string(stdout, getenv("WAYLAND_DISPLAY"));
    puts("}");
    fflush(stdout);

    if (wait_stdin) {
        char ch;
        while (read(STDIN_FILENO, &ch, 1) < 0 && errno == EINTR) {
        }
    }

    wl_registry_destroy(reg);
    wl_display_disconnect(display);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc >= 2 && strcmp(argv[1], "--server") == 0)
        return run_server(argc, argv);
    if (argc >= 2 && strcmp(argv[1], "--client-probe") == 0) {
        bool wait_stdin = argc >= 3 && strcmp(argv[2], "--wait-stdin") == 0;
        return run_client_probe(wait_stdin);
    }
    errx(2, "usage: wayland-secctx-test-helper (--server ... | --client-probe [--wait-stdin])");
}
