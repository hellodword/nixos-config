"""Unified Bubblewrap policy launcher for desktop/CLI wrappers and project tools."""
import grp
import json
import os
from pathlib import Path
import pwd
import socket
from string import Template
import subprocess
import sys
import tempfile
from urllib.parse import unquote_to_bytes

MASKED_PROJECT_DIRS = ("tmp", ".wrangler", ".config", ".secrets", ".codex")
FORBIDDEN_ROOTS = tuple("/nix /proc /dev /sys /etc /run /boot /root /persist /usr /bin /sbin /lib /lib64 /var/lib /var/log /var/run".split())
HOME_WORK_SUBDIRS = tuple("Downloads Documents Pictures Videos Music Desktop share dev".split())
HOME_PROTECTED = (*".ssh .gnupg .pki .codex .gemini .docker .secrets .git-credentials .android backups .config/sops .config/Bitwarden .config/site-files .config/opencode .config/mozilla/firefox .config/mozilla/firefox-direct .config/google-chrome .config/google-chrome-direct .cache/mozilla/firefox .cache/mozilla/firefox-direct .cache/google-chrome-direct .local/share/kwalletd .local/share/opencode .local/state/opencode".split(), ".config/Bitwarden CLI")
SYS_PROTECTED = tuple("/etc/ssh /etc/shadow /etc/gshadow /etc/NetworkManager/system-connections /run/site-identity /run/secrets /persist /tmp/.X11-unix /tmp/.ICE-unix".split())
PORTAL_BASE = "org.freedesktop.portal.Desktop=*@/org/freedesktop/portal/desktop"
DOCS_BASE = "org.freedesktop.portal.Documents=*@/org/freedesktop/portal/documents"

def norm_lex(p):
    return "/" + os.path.normpath(p).lstrip("/")

def within(c, p):
    return c == p or c.startswith(p.rstrip("/") + "/")

def real_dir(p):
    return os.path.isdir(p) and not os.path.islink(p)

def real_ok(p):
    try:
        return os.path.realpath(p, strict=True)
    except OSError:
        return ""

def dbus_proxy_args(dbus):
    def rules(flag, spec):
        return [f"{flag}={d}={r}" for d, v in spec.items() for r in (v if isinstance(v, list) else [v])] if isinstance(spec, dict) else [f"{flag}={r}" for r in spec]
    p = bool(dbus.get("portal"))
    return ["--filter", *(["--log"] if dbus.get("log") else []), *(["--sloppy-names"] if dbus.get("sloppyNames") else []),
            *(f"--see={n}" for n in dbus.get("see", ())), *(f"--talk={n}" for n in dbus.get("talk", ())), *(f"--own={n}" for n in dbus.get("own", ())),
            *rules("--call", dbus.get("call", ())), *([f"--call={PORTAL_BASE}", f"--call={PORTAL_BASE}/request/*", f"--call={PORTAL_BASE}/session/*", f"--call={DOCS_BASE}", f"--call={DOCS_BASE}/*"] if p else []),
            *rules("--broadcast", dbus.get("broadcast", ())), *(["--broadcast=org.freedesktop.portal.Desktop=org.freedesktop.portal.Settings.*@/org/freedesktop/portal/desktop", f"--broadcast={PORTAL_BASE}/request/*", f"--broadcast={PORTAL_BASE}/session/*"] if p else [])]

def probe_dbus():
    addr, target = os.environ.get("DBUS_SESSION_BUS_ADDRESS", ""), None
    if not addr.startswith("unix:"):
        return False
    for part in addr[5:].split(";", 1)[0].split(","):
        k, sep, v = part.partition("=")
        if not sep or (k in ("path", "abstract") and (target is not None or not v)):
            return False
        if k in ("path", "abstract"):
            target = (b"\0" + unquote_to_bytes(v)) if k == "abstract" else unquote_to_bytes(v).decode("latin1")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        return bool(target) and s.connect_ex(target) == 0

def xwayland_init(satellite, immodules_cache, cmd):
    if not os.environ.get("WAYLAND_DISPLAY"):
        os.environ.pop("NIXOS_OZONE_WL", None)
        os.execvp(cmd[0], cmd)
    tmp = Path(os.environ.get("BWRAP_XWAYLAND_TMP", "/tmp"))
    (tmp / ".X11-unix").mkdir(mode=0o1777, exist_ok=True)
    (tmp / ".X11-unix").chmod(0o1777)
    notify_path, sat = str(tmp / f".xwls-notify-{os.getpid()}.sock"), None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
            notify.bind(notify_path)
            notify.settimeout(15.0)
            sat = subprocess.Popen([satellite, ":0", "-nolisten", "tcp", "-nolisten", "local", "-ac"], env={**os.environ, "NOTIFY_SOCKET": notify_path})
            while sat.poll() is None and b"READY=1" not in notify.recv(1024).splitlines():
                pass
        Path(notify_path).unlink(missing_ok=True)
        if sat.poll() is not None:
            raise RuntimeError("xwayland-satellite exited before READY=1")
        drop = {"WAYLAND_DISPLAY", "NIXOS_OZONE_WL", "NOTIFY_SOCKET", "BWRAP_XWAYLAND_TMP"}
        env = {**{k: v for k, v in os.environ.items() if k not in drop}, "DISPLAY": f"unix:{tmp / '.X11-unix/X0'}", "GTK_IM_MODULE": "fcitx", "GTK_IM_MODULE_FILE": immodules_cache}
        rc = subprocess.run(cmd, env=env).returncode
        return rc if rc >= 0 else 128 - rc
    finally:
        Path(notify_path).unlink(missing_ok=True)
        if sat is not None:
            sat.terminate()
            try:
                sat.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sat.kill()
                sat.wait()

def static_etc_mounts(directory, static, store):
    def trace(path, refs):
        cur = Path(path.anchor)
        for part in path.parts[1:]:
            cur = cur.parent if part == ".." else cur / part
            refs.update((static,) if cur == static else ((cur,) if cur.parent == store else ()))
            if cur != static and cur.is_symlink():
                cur = trace(cur.parent / cur.readlink(), refs)
        return cur
    mounts, dirs, seen = set(), [directory], set()
    while dirs:
        d = dirs.pop()
        if d.resolve() not in seen:
            seen.add(d.resolve())
            for link in (x for x in d.rglob("*") if x.is_symlink() and x.exists()):
                refs = set()
                t = trace(link, refs).resolve()
                if static in refs and store in t.parents:
                    mounts.update((*refs, store / t.relative_to(store).parts[0]))
                    dirs += [link] if t.is_dir() else []
    return mounts

def build_bwrap_invocation(policy, bwrap_exec, bwrap_bin, arguments):
    mode, xwayland, cwd, home = policy["mode"], policy["xwayland"], os.getcwd(), os.path.realpath(os.environ["HOME"])
    raw_xdg = os.environ.get("XDG_RUNTIME_DIR", "")
    xdg_rt = norm_lex(raw_xdg) if (raw_xdg.startswith("/") and "/../" not in f"/{raw_xdg.lstrip('/')}/") else ""
    sbox_xdg = xdg_rt or f"/run/user/{os.getuid()}"
    wl = os.environ.get("WAYLAND_DISPLAY", "") if policy["waylandEnabled"] else ""
    wl_cand = wl if wl.startswith("/") else (f"{xdg_rt}/{wl}" if (wl and xdg_rt) else "")
    wl_sock = wl_cand if (wl_cand and Path(wl_cand).is_socket()) else ""
    dbus_cfg = policy["dbus"]
    dbus_on = probe_dbus() if dbus_cfg else False
    host_rt = tempfile.mkdtemp(prefix="bwrap-runtime.", dir=xdg_rt if (xdg_rt and os.path.isdir(xdg_rt) and os.access(xdg_rt, os.W_OK)) else "/tmp") if (wl_sock or dbus_on) else ""
    os.chmod(host_rt, 0o700) if host_rt else None
    rt_mask = sbox_xdg if host_rt else ""

    ns = ["--unshare-all", "--as-pid-1", *(["--share-net"] if policy["network"] else [])] if policy["unsharePid"] else ["--unshare-ipc", "--unshare-uts", "--unshare-cgroup", *([] if policy["network"] else ["--unshare-net"])]
    args = [*([ "--die-with-parent"] if policy["dieWithParent"] else []), *ns, "--unshare-user", *(["--disable-userns"] if policy["disableUserns"] else []),
            "--cap-drop", "ALL", "--clearenv", "--new-session", "--tmpfs", "/", "--proc", "/proc", "--dev", "/dev", "--dir", "/nix/store"]
    ro, rw, granted, views, slots, masks, remount, repos = set(), set(), set(), set(), set(), set(), set(), set()
    tmp_globs = [f"/tmp/{n}" for n in os.listdir("/tmp") if n.startswith(("ssh-", "tmux-", "kitty"))] if os.path.isdir("/tmp") else []

    if mode == "ro-full":
        sbox_tmp, protected = "/run/bwrap-tmp", ["/tmp/.X11-unix", "/tmp/.ICE-unix", *tmp_globs]
        args += ["--perms", "0700", "--tmpfs", sbox_tmp, *(x for e in sorted(os.listdir("/")) if e not in {"proc", "dev", "sys", "run", "bin", "nix"} and os.path.islink(f"/{e}") for x in ("--symlink", os.readlink(f"/{e}"), f"/{e}"))]
        ro.update(f"/{e}" for e in os.listdir("/") if e not in {"proc", "dev", "sys", "run", "bin", "nix"} and not os.path.islink(f"/{e}") and os.path.exists(f"/{e}"))
        ro.update(p for p in ("/nix/store", "/nix/var/nix/profiles", "/run/current-system", "/run/booted-system", "/run/nixos", "/run/site-identity") if os.path.exists(p))
    else:
        sbox_tmp, protected = "/tmp", []
        args += ["--perms", "01777", "--tmpfs", "/tmp", *(x for p in Path(policy["closure"]).read_text().splitlines() if p for x in ("--ro-bind", p, p))]
    args += ["--symlink", policy["shell"], "/bin/sh", "--symlink", policy["shell"], "/bin/bash"]

    def work_root(p):
        return p not in ("/", "/var") and not any(within(p, f) for f in FORBIDDEN_ROOTS) and not (xdg_rt and within(p, xdg_rt))

    def mounted(p, req=""):
        while p:
            if p in rw or p in ro:
                return (req != "ro") if p in rw else (req != "rw")
            if p in masks and real_dir(p):
                return False
            p = p.rsplit("/", 1)[0]
        return False

    raw_tmp, env_pwd = os.environ.get("TMPDIR") or "/tmp", os.environ.get("PWD", "")
    tmpdir, log_tmp = os.path.realpath(raw_tmp), norm_lex(raw_tmp if raw_tmp.startswith("/") else f"{cwd}/{raw_tmp}")
    pwd_str = env_pwd if (env_pwd.startswith("/") and real_ok(env_pwd) == cwd) else cwd
    log_cwd, hbase = norm_lex(pwd_str), home.rstrip("/")
    work_dirs = [f"{hbase}/{d}" for d in HOME_WORK_SUBDIRS]

    def add_repo(r):
        if r not in repos:
            repos.add(r)
            protected.extend((*(f"{r}/{s}" for s in (".secrets", ".config", ".codex", ".wrangler", "keys.txt", "tmp/vps")), *([f"{r}/{n}" for n in sorted(os.listdir(r)) if n.endswith(".key")] if os.path.isdir(r) else [])))

    def add_parents(cur):
        while cur:
            add_repo(cur) if (os.path.isdir(f"{cur}/.git") or os.path.isfile(f"{cur}/.git")) else None
            cur = cur.rsplit("/", 1)[0]

    def scan_dev():
        dev = Path(f"{hbase}/dev")
        for g in ([x for pat in (".git", "*/.git", "*/*/.git", "*/*/*/.git", "*/*/*/*/.git") for x in dev.glob(pat)] if dev.is_dir() else ()):
            add_repo(str(g.parent)) if (g.is_dir() or g.is_file()) else None

    if mode not in ("hermetic", "ro-full"):
        protected = [*(f"{hbase}/{s}" for s in HOME_PROTECTED), *SYS_PROTECTED, *tmp_globs]
        for c in {cwd, tmpdir, log_cwd, log_tmp}:
            add_parents(c)
        scan_dev() if mode in ("ro-host", "rw-work") else None
    if mode != "hermetic":
        ss = os.environ.get("SSH_AUTH_SOCK", "")
        protected += [*(x for x in (xdg_rt, host_rt) if x), *([norm_lex(ss)] if ((mode == "ro-full" or "SSH_AUTH_SOCK" not in policy["variables"]) and ss.startswith("/") and "/../" not in f"/{ss.lstrip('/')}/") else [])]

    def sens(p):
        return any(within(p, pr) for pr in protected)

    if mode in ("ro-host", "rw-work"):
        ro.update(p for p in (*([] if xwayland else ["/tmp"]), "/etc", "/run/current-system") if os.path.isdir(p))
        ro.update([home] if (os.path.isdir(home) and work_root(home) and not sens(home)) else [])
        rw.update(((["/tmp"] if (not xwayland and home != "/tmp") else []) + [p for p in work_dirs if real_dir(p) and work_root(p) and not sens(p)]) if mode == "rw-work" else [])
        if work_root(cwd) and not within(cwd, home) and not sens(pwd_str) and not sens(cwd) and not (xwayland and within(cwd, "/tmp")):
            (rw if mode == "rw-work" else ro).add(cwd)
        if os.path.isdir(tmpdir) and work_root(tmpdir) and not sens(tmpdir) and not sens(log_tmp) and not (xwayland and within(tmpdir, "/tmp")):
            if mode == "rw-work" and (not within(tmpdir, home) or mounted(tmpdir, "rw")):
                rw.add(tmpdir)
            elif not within(tmpdir, "/tmp") and not within(tmpdir, home):
                ro.add(tmpdir)

    if policy["cacheDirEnv"] and not os.environ.get(policy["cacheDirEnv"]):
        ch, rch = "", os.environ.get("XDG_CACHE_HOME", "")
        if rch.startswith("/") and os.path.isdir(rch):
            cr, cd = os.path.realpath(rch), f"{os.path.realpath(rch)}/{policy['name']}"
            add_parents(cr)
            if work_root(cr) and not sens(cd) and not os.path.islink(cd) and (not within(cd, home) or mounted(cd, "rw")):
                try:
                    Path(cd).mkdir(parents=True, exist_ok=True, mode=0o700)
                    ch = cr if os.access(cd, os.W_OK | os.X_OK) else ""
                    rw.update([cd] if ch else [])
                except OSError:
                    pass
        args += (["--perms", "0700", "--tmpfs", "/run/bwrap-cache"] if not ch else []) + ["--setenv", "XDG_CACHE_HOME", ch or "/run/bwrap-cache"]

    vmap = {"$HOME": home, "$PWD": cwd, "$TMPDIR": tmpdir, "$XDG_RUNTIME_DIR": raw_xdg or None}

    def exp_var(raw):
        h, sep, t = raw.partition("/")
        return None if (b := vmap.get(h, h)) is None else norm_lex(f"{b}/{t}" if sep else b)

    if mode == "scoped":
        for kind, binds in (("ro", policy["roBinds"]), ("rw", policy["rwBinds"])):
            for raw in binds:
                p = exp_var(raw)
                if not p or (xwayland and within(p, "/tmp")):
                    continue
                if raw in ("$PWD", "$TMPDIR"):
                    bad_alias = (raw == "$PWD" and pwd_str != p and (sens(pwd_str) or sens(log_cwd))) or (raw == "$TMPDIR" and log_tmp != p and sens(log_tmp))
                    bad_home = kind == "rw" and (within(home, p) or (within(p, home) and not any(within(r, home) and within(p, r) for r in (*work_dirs, *rw))))
                    if not (os.path.isdir(p) and work_root(p) and not sens(p)) or bad_alias or bad_home:
                        continue
                else:
                    if kind == "rw" and not os.path.exists(p) and not os.path.islink(p) and os.path.exists(home) and os.stat(home).st_uid == os.getuid() and within(os.path.realpath(p), home):
                        Path(p).mkdir(parents=True, exist_ok=True, mode=0o700)
                    if not os.path.exists(p):
                        continue
                    granted.add(p)
                (rw if kind == "rw" else ro).add(p)
        prefs, after = [p for r in policy["roFileArgsUnder"] if (p := exp_var(r))], False
        for arg in (arguments if prefs else ()):
            if not after and (arg == "--" or arg.startswith("-")):
                after = arg == "--"
            elif (ra := real_ok(arg)) and os.path.isfile(ra) and not (xwayland and within(ra, "/tmp")) and any(within(ra, pf) and ra != pf for pf in prefs):
                ro.add(ra)
                granted.add(ra)
        scan_dev() if (os.path.isdir(f"{hbase}/dev") and any(within(p, f"{hbase}/dev") or within(f"{hbase}/dev", p) for p in (*ro, *rw))) else None

    if policy["audioSocket"] and xdg_rt:
        for p in (x for x in (f"{xdg_rt}/pulse", f"{xdg_rt}/pipewire-0") if os.path.exists(x)):
            ro.add(p)
            granted.add(p)
        args += ["--setenv", "XDG_RUNTIME_DIR", xdg_rt]
    for on, dev_n, sys_p in ((policy["usbDevices"], "/dev/bus/usb", ("/sys/bus/usb", "/sys/devices")), (policy["gpuDevices"], "/dev/dri", ("/sys/dev/char", "/sys/devices", "/run/opengl-driver", "/run/opengl-driver-32"))):
        if on:
            args += ["--dev-bind", dev_n, dev_n] if os.path.isdir(dev_n) else []
            ro.update(p for p in sys_p if (os.path.exists(p) if p.startswith("/run/") else os.path.isdir(p)))

    raw_masks = {p for p in protected if p not in granted and os.path.lexists(p) and mounted(p)}
    for p in raw_masks:
        anc = p.rsplit("/", 1)[0]
        while anc and anc not in granted and not (anc in raw_masks and real_dir(anc)):
            anc = anc.rsplit("/", 1)[0]
        masks.update([p] if not (anc and anc not in granted) else [])
    masks.update([rt_mask] if rt_mask else [])

    for repo in (repos if mode == "rw-work" else ()):
        gm = f"{repo}/.git"
        if not os.path.islink(gm) and real_ok(gm) == gm and (os.path.isdir(gm) or os.path.isfile(gm)):
            for p in [x for x in rw if within(x, gm)]:
                rw.remove(p)
                ro.add(p)
            ro.update([gm] if mounted(repo, "rw") else [])
            lines = Path(gm).read_text(errors="replace").splitlines() if os.path.isfile(gm) else []
            gd = lines[0][8:] if lines and lines[0].startswith("gitdir: ") else ""
            gdr = real_ok(gd if gd.startswith("/") else f"{repo}/{gd}") if gd else ""
            cf = f"{gdr}/commondir" if gdr else ""
            cl = Path(cf).read_text(errors="replace").splitlines() if (cf and os.path.isfile(cf) and not os.path.islink(cf)) else []
            cdr = real_ok(cl[0] if cl[0].startswith("/") else f"{gdr}/{cl[0]}") if (cl and cl[0]) else ""
            ro.update(t for t in (cdr, gdr) if t and real_dir(t) and not within(repo, t) and t not in rw and mounted(t, "rw"))

    for cur in ("/etc/passwd", "/etc/group", "/etc/nsswitch.conf", *(["/etc/hosts", "/etc/resolv.conf", "/etc/ssl/certs/ca-certificates.crt"] if policy["network"] else []), *ro, *rw, *masks, *(x for x in (home, cwd) if not os.path.isdir(x))):
        while (par := cur.rsplit("/", 1)[0]):
            if (os.path.islink(cur) or not os.path.exists(cur)) and mounted(par, "ro"):
                views.add(par)
                slots.add(cur)
            cur = par

    paths, deferred = sorted(ro | rw | views | masks), set()

    def mount_host(p):
        if p in ro:
            zr, _, zl = (real_ok(p) if (p == "/etc/localtime" and os.path.islink(p)) else "").rpartition("/zoneinfo/")
            if zl and os.path.isdir(f"{zr}/zoneinfo"):
                args.extend((["--ro-bind", f"{zr}/zoneinfo", "/etc/zoneinfo"] if ("/etc/zoneinfo" not in (ro | rw) and "/etc" not in (views | ro | rw)) else []) + ["--symlink", f"/etc/zoneinfo/{zl}", "/etc/localtime"])
            else:
                args.extend(["--ro-bind", p, p])
        args.extend(["--bind", p, p] if p in rw else [])
        if p in views:
            entries = sorted(os.listdir(p)) if os.path.isdir(p) else ()
            args.extend(["--tmpfs", p, *(x for n in entries if (e := f"{p}/{n}") not in slots for x in (("--symlink", os.readlink(e), e) if os.path.islink(e) else ("--ro-bind", e, e)))])
            remount.add(p)

    for p in paths:
        par, exp = p, False
        while par and par not in masks:
            exp, par = exp or (par in granted), par.rsplit("/", 1)[0]
        deferred.add(p) if (par and exp) else mount_host(p)
    for p in paths:
        if p in masks:
            args.extend(["--tmpfs", p] if (real_dir(p) or p == rt_mask) else ["--ro-bind", "/dev/null", p])
            remount.update([p] if (real_dir(p) or p == rt_mask) else [])
        elif p in deferred:
            mount_host(p)

    args += [*([ "--ro-bind", f"{host_rt}/wayland-0", f"{sbox_xdg}/wayland-0"] if wl_sock else []), *(["--ro-bind", f"{host_rt}/bus", f"{sbox_xdg}/bus"] if dbus_on else [])]
    uid, gid = os.getuid(), os.getgid()
    for tfd, line in ((3, f"{pwd.getpwuid(uid).pw_name}:x:{uid}:{gid}::{home}:/bin/sh\n"), (4, f"{grp.getgrgid(gid).gr_name}:x:{gid}:\n")):
        r, w = os.pipe()
        os.write(w, line.encode())
        os.close(w)
        if r != tfd:
            os.dup2(r, tfd)
            os.close(r)
        os.set_inheritable(tfd, True)

    if mode in ("scoped", "rw-work") and not xwayland and os.path.isdir(tmpdir) and mounted(tmpdir, "rw"):
        sbox_tmp, cur = tmpdir, tmpdir
        while cur and cur not in granted:
            sbox_tmp, cur = ("/tmp", "") if cur in masks else (sbox_tmp, cur.rsplit("/", 1)[0])
    net_args = [*[x for p in ("/etc/resolv.conf", "/etc/hosts") for x in ("--ro-bind", p if os.path.exists(p) else policy["emptyFile"], p)], "--ro-bind", policy["ca"], "/etc/ssl/certs/ca-certificates.crt", "--setenv", "SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt"] if policy["network"] else []
    args += ["--ro-bind-data", "3", "/etc/passwd", "--ro-bind-data", "4", "/etc/group", "--ro-bind", policy["nsswitch"], "/etc/nsswitch.conf",
             "--dir", home, "--dir", cwd, "--chdir", cwd, "--setenv", "HOME", home, "--setenv", "PWD", cwd, "--setenv", "LANG", "C.UTF-8",
             "--setenv", "PATH", policy["path"], *net_args, "--setenv", "TMPDIR", sbox_tmp, "--setenv", "TERMINFO_DIRS", policy["terminfo"],
             *(x for k in policy["variables"] if k in os.environ for x in ("--setenv", k, os.environ[k])),
             *(x for k, v in policy["extraEnvironment"].items() for x in ("--setenv", k, v)),
             *(["--setenv", "XDG_RUNTIME_DIR", sbox_xdg] if (rt_mask and (not policy["audioSocket"] or not xdg_rt)) else []),
             *(["--setenv", "WAYLAND_DISPLAY", "wayland-0"] if wl_sock else []), *(["--setenv", "DBUS_SESSION_BUS_ADDRESS", f"unix:path={sbox_xdg}/bus"] if dbus_on else []),
             *(x for p in reversed(paths) if p in remount for x in ("--remount-ro", p))]
    sup = [bwrap_exec, *([] if policy["disableUserns"] else ["--allow-userns"]), *(["--cleanup-dir", host_rt] if host_rt else []),
           *(x for k in policy["secretEnvironment"] for x in ("--secret-env", k)),
           *(["--secctx-socket", f"{host_rt}/wayland-0", "--app-id", policy["appId"], *(["--instance-id", policy["instanceId"]] if policy["instanceId"] else [])] if wl_sock else []),
           *(["--dbus-proxy", policy["dbusProxy"], "--dbus-socket", f"{host_rt}/bus", *(x for a in dbus_proxy_args(dbus_cfg) for x in ("--dbus-arg", a))] if dbus_on else [])]
    cmd = [*([policy["tini"], "-g", "--"] if policy["unsharePid"] else []),
           *([policy["python"], str(Path(__file__).resolve()), "--xwayland-init", policy["xwaylandSatellite"], policy["immodulesCache"], "--"] if xwayland else []),
           policy["command"], *policy["extraArgs"], *arguments]
    return [*sup, bwrap_bin, *args, "--remount-ro", "/", "--", *cmd]

def build_tool_invocation(policy, bwrap_exec, bwrap_bin, arguments):
    help_q = bool(arguments) and arguments[0] in {"-h", "--help", "-V", "--version", "version", "help"}
    top = subprocess.run([policy["git"], "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    cwd, home, cleanup_dir = Path.cwd(), Path.home(), None
    if top.returncode == 0:
        root, in_repo = Path(top.stdout.strip()).resolve(), True
    elif not policy["project"] or help_q:
        cleanup_dir = tempfile.mkdtemp(prefix=f"nixos-config-tool-{policy['name']}-")
        root, in_repo = Path(cleanup_dir).resolve(), False
    else:
        raise RuntimeError("run this tool inside a Git checkout")

    def directory(path):
        if not path.resolve().is_relative_to(root):
            raise RuntimeError(f"tool directory must stay inside the project: {path}")
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.chmod(0o700)
        return path

    storage = directory(root / "tmp/.cache/nixos-config-tools" / policy["name"])
    cache, logs, temporary = [directory(storage / n) for n in ("cache", "logs", "tmp")]
    rules = "".join(f"e {json.dumps(str(p).replace('%', '%%'), ensure_ascii=False)} - - - {age} -\n" for p, age in ((cache, "30d"), (logs, "30d"), (temporary, "1d")))
    subprocess.run([policy["tmpfiles"], "--user", "--clean", "-"], input=rules, text=True, check=True)
    work = Path(tempfile.mkdtemp(prefix="run-", dir=temporary))
    cleanup_dir = cleanup_dir or str(work)

    args = ["--die-with-parent", "--unshare-all", "--unshare-user", "--disable-userns", "--new-session", "--cap-drop", "ALL", "--clearenv", "--tmpfs", "/", "--proc", "/proc", "--dev", "/dev", *(["--share-net"] if policy["network"] else [])]
    etc_dirs, coverage, masked, mount_start = set(), [], [], len(args)

    def mount(src, dst=None, writable=False):
        src = Path(src)
        if src.exists():
            t = Path(dst or src)
            args.extend(["--bind" if writable else "--ro-bind", str(src), str(t)])
            k = None if (src != t and cwd.is_relative_to(t) and not (src / cwd.relative_to(t)).is_dir()) else ("rw" if writable else "ro")
            coverage.append((t, k, len(args), len(masked)))
            etc_dirs.update([src] if (not policy["nix"] and src.is_relative_to("/etc") and src.is_dir()) else [])

    def mask(p):
        if p.is_dir() and not p.is_symlink():
            args.extend(["--tmpfs", str(p)])
            masked.append(str(p))
            coverage.append((p, "mask", len(args), len(masked)))
        elif p.exists() or p.is_symlink():
            args.extend(["--ro-bind", "/dev/null", str(p)])

    def mask_secrets(base):
        for p in (*(base / n for n in (*MASKED_PROJECT_DIRS, "keys.txt")), *sorted(base.glob("*.key"))):
            mask(p)

    mount(work, "/tmp", writable=True)
    args += [] if policy["nix"] else ["--dir", "/nix/store"]
    for p in (("/nix/store", "/nix/var/nix/daemon-socket", "/etc/nix", "/etc/static", home / ".config/nix") if policy["nix"] else Path(policy["closure"]).read_text().splitlines()):
        mount(p)
    (work / "passwd").write_text(f"{pwd.getpwuid(os.getuid()).pw_name}:x:{os.getuid()}:{os.getgid()}:Tool:{home}:/bin/sh\n")
    (work / "group").write_text(f"{grp.getgrgid(os.getgid()).gr_name}:x:{os.getgid()}:\n")
    for src, dst in (("/etc/resolv.conf", None), ("/etc/hosts", None), (policy["ca"], "/etc/ssl/certs/ca-certificates.crt"), (policy["nsswitch"], "/etc/nsswitch.conf"), (work / "passwd", "/etc/passwd"), (work / "group", "/etc/group")):
        mount(src, dst)
    args += ["--symlink", policy["shell"], "/bin/sh", "--symlink", policy["shell"], "/bin/bash", "--dir", str(home / ".config")]

    wroots = [directory(root / n).resolve() for n in policy["writable"]]
    if policy["project"] and in_repo:
        mount(root)
        mask_secrets(root)
    for wp in (*wroots, cache, logs):
        mount(wp, writable=True)

    env = {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "XDG_CACHE_HOME": str(cache), "XDG_STATE_HOME": "/tmp/state", "TMPDIR": "/tmp", "PATH": policy["path"], "LANG": "C.UTF-8", "PWD": str(cwd), "TERMINFO_DIRS": policy["terminfo"], "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt"}
    if policy["nix"]:
        (home / ".cache/nix").mkdir(parents=True, exist_ok=True)
        mount(home / ".cache/nix", cache / "nix", writable=True)
        env["NIX_REMOTE"] = "daemon"
    locs = dict(PROJECT=root, HOME=home, CWD=cwd, CACHE=cache, LOGS=logs)

    for plist, writable in ((policy["roPaths"], False), (policy["extraWritablePaths"] + policy["rwPaths"], True)):
        for spec in plist:
            spec = {"source": spec} if isinstance(spec, str) else spec
            src = Path(Template(spec["source"]).substitute(locs))
            directory(src) if spec.get("create") else None
            mount(src, Template(spec.get("target", spec["source"])).substitute(locs), writable=writable)
    for name in policy["maskedRelPaths"]:
        mask(root / name)

    cstate, vat, rat = next(((k, end, cnt) for t, k, end, cnt in reversed(coverage) if cwd.is_relative_to(t)), (None, mount_start, 0))
    if not (policy["project"] and in_repo) and cstate in ("ro", "rw") and cwd not in (Path("/"), Path("/tmp")):
        args, later_m, masked, later_k = args[:vat], args[vat:], masked[:rat], masked[rat:]
        mask_secrets(cwd)
        if cache.is_relative_to(cwd):
            mount(cache, writable=True)
            mount(home / ".cache/nix", cache / "nix", writable=True) if policy["nix"] else None
        mount(logs, writable=True) if logs.is_relative_to(cwd) else None
        args, masked = args + later_m, masked + later_k
    subs, marks = policy["roCwdWritableSubdirs"], policy["roCwdMarkers"]
    if cstate != "mask" and subs and (not marks or any((cwd / n).is_file() for n in marks)):
        args, later_m = args[:vat] + ["--tmpfs", str(cwd)], args[vat:]
        for e in (x for x in sorted(cwd.iterdir()) if x.name not in subs):
            args.extend(["--symlink", os.readlink(e), str(e)]) if e.is_symlink() else mount(e)
        for n in subs:
            mount(directory(work / "cwd" / n), cwd / n, writable=True)
        args.extend(later_m)
        masked.insert(rat, str(cwd))
    elif cstate in (None, "mask"):
        args += ["--dir", str(cwd)]

    agent = os.environ.get("SSH_AUTH_SOCK")
    if policy["forwardSshAgent"] and agent and Path(agent).is_absolute() and Path(agent).is_socket():
        mount(agent)
        env["SSH_AUTH_SOCK"] = agent
    for p in (sorted({dep for src in etc_dirs for dep in static_etc_mounts(src, Path("/etc/static"), Path("/nix/store"))}) if (etc_dirs and Path("/etc/static").is_dir()) else ()):
        mount(p)
    pvars = ["TERM", "COLORTERM", "NO_COLOR", "CI", *policy["passEnvironment"], *("HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy".split() if policy["network"] else [])]
    env.update({k: os.environ[k] for k in pvars if k in os.environ})
    env.update({k: Template(v).substitute(locs) for k, v in policy["extraEnvironment"].items()})
    args += [*(x for k, v in env.items() for x in ("--setenv", k, v)), *(x for p in reversed(masked) for x in ("--remount-ro", p))]
    return [bwrap_exec, "--cleanup-dir", cleanup_dir, bwrap_bin, *args, "--chdir", str(cwd), "--remount-ro", "/", "--as-pid-1", "--", policy["init"], "-g", "--", policy["command"], *arguments]

def exec_supervisor(argv):
    os.execv(argv[0], argv)

def main():
    os.umask(0o077)
    if sys.argv[1:2] == ["--xwayland-init"]:
        return xwayland_init(sys.argv[2], sys.argv[3], sys.argv[sys.argv.index("--", 4) + 1:])
    policy = json.loads(Path(sys.argv[1]).read_text())
    exec_supervisor((build_bwrap_invocation if policy.get("kind") == "bwrap" else build_tool_invocation)(policy, sys.argv[2], sys.argv[3], sys.argv[4:]))

if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, subprocess.CalledProcessError) as err:
        print(f"sandbox: {err}", file=sys.stderr)
        sys.exit(1)
