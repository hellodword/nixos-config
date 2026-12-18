{ inputs }:
{ pkgs, lib, ... }:
let
  credentials = pkgs.writeText "files-test-certificate-names" ''
    files.test
    localhost
    192.168.1.2
    127.0.0.1
  '';
in
{
  name = "file-services";
  qemu.forceAccel = true;
  nodes.server = {
    imports = [
      ../../modules/core/storage.nix
      ../../modules/services/containers.nix
      ../../modules/services/files.nix
      (import ./background.nix { scenario = "files"; })
    ];
    _module.args.userName = "developer";
    users.users.developer.isNormalUser = true;
    site.containers.enable = true;
    site.files = {
      enable = true;
      user = "developer";
      adminPasswordFile = "/run/files-fixture/admin";
      userPasswordFile = "/run/files-fixture/user";
      certificateConfigFile = "/run/files-fixture/certificate.yaml";
    };
    system.activationScripts.files-fixture.text = ''
      install -d -m 0700 /run/files-fixture
      printf '%s' 'admin$test-password' > /run/files-fixture/admin
      printf '%s' 'user$test-password' > /run/files-fixture/user
      cp ${credentials} /run/files-fixture/certificate.yaml
    '';
    virtualisation.memorySize = 2048;
    virtualisation.diskSize = 4096;
    environment.systemPackages = [
      pkgs.curl
      pkgs.nssTools
    ];
    networking.firewall.allowedTCPPorts = [
      445
      8443
      8444
    ];
  };
  nodes.client = {
    networking.hosts."192.168.1.2" = [ "files.test" ];
    programs.chromium = {
      enable = true;
      extraOpts.AutoSelectCertificateForUrls = [
        (builtins.toJSON {
          pattern = "https://*:8443";
          filter.ISSUER.CN = "File service device CA";
        })
      ];
    };
    environment.systemPackages = [
      pkgs.curl
      pkgs.nssTools
      pkgs.samba
      pkgs.openssl
      pkgs.chromium
      (pkgs.python3.withPackages (p: [ p.playwright ]))
    ];
    virtualisation.memorySize = 2048;
  };
  testScript = ''
    import runpy
    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    with runtime["scenario"]([server, client], lambda: [
        (server, "files", "systemctl --failed --no-pager; journalctl -b -u 'site-files-*' -u 'site-httpserver*' -n 120 --no-pager"),
        (client, "client", "ls -l /tmp; ip address; ip route; journalctl -b -u files-enrollment -u files-connection --no-pager -n 80"),
    ]):
        import json
        import re
        import shlex
        import time
        import urllib.parse

        admin_pw = "admin$test-password"
        user_pw = "user$test-password"

        start_all()
        server.wait_for_unit("site-files-smb.service")
        server.wait_for_unit("docker.service")
        server.succeed("site-files-certificate")
        server.succeed(
            "runuser -u developer -- sh -c '"
            "install -d -m 0700 ~/.config/mozilla/firefox/default && "
            "printf \"[Profile0]\\nName=default\\nIsRelative=1\\nPath=default\\nDefault=1\\n\" > ~/.config/mozilla/firefox/profiles.ini'"
        )
        server.succeed("site-files-client install")
        server.succeed("site-files-client install")
        server.succeed("site-files-client issue workstation")
        server.wait_for_open_port(8443)
        client.succeed("cat > /tmp/ca.crt <<'CERT'\n" + server.succeed("cat /var/lib/site-files/ca.crt") + "CERT")
        for source, destination in (("certificate.crt", "device.crt"), ("key.pem", "device.key")):
            client.succeed("umask 077; cat > /tmp/" + destination + " <<'CERT'\n" + server.succeed("cat /var/lib/site-files/private/clients/devices/workstation/" + source) + "CERT")
        base = "curl --max-time 30 --fail --silent --show-error --cacert /tmp/ca.crt "
        identity = "--cert /tmp/device.crt --key /tmp/device.key "
        root = "/home/developer/Downloads/shared"

        def request(args, path="/", port=8443):
            return client.succeed(base + (identity if port == 8443 else "") + args + " " + shlex.quote(f"https://files.test:{port}{path}"))

        def wait_for_file_services(user_password):
            server.wait_for_unit("site-files-browser.service")
            server.wait_for_unit("site-files-dav.service")
            probe = base + identity + "-o /dev/null "
            page = client.wait_until_succeeds(
                probe + "-L -w '%{http_code} %{content_type}' https://files.test:8443/", timeout=90
            )
            assert page.split(";", 1)[0] == "200 text/html", page
            dav = client.wait_until_succeeds(
                probe + "-w '%{http_code}' -X PROPFIND -H 'Depth: 0' -u "
                + shlex.quote(f"user:{user_password}") + " https://files.test:8443/user/",
                timeout=90,
            )
            assert dav == "207", dav

        wait_for_file_services(user_pw)

        with subtest("HTTP redirects preserve the actual port and TLS authenticates devices"):
            for port in (8443, 8444):
                headers = client.succeed(f"curl --silent --show-error -I 'http://files.test:{port}/user/?a=1'").lower()
                assert f"location: https://files.test:{port}/user/?a=1" in headers, headers
                status = client.succeed(f"curl --silent --show-error -X POST -o /dev/null -w '%{{http_code}}' http://files.test:{port}/")
                assert status == "405", status
            client.fail(base + "https://files.test:8443/")
            # A Host header for the other port cannot select its TLS policy.
            client.fail(base + "-H 'Host: files.test:8444' https://files.test:8443/")

        def login(account, password):
            encoded = urllib.parse.quote(password, safe="")
            headers = request(
                f"-D - -o /dev/null -c /tmp/{account}.cookies -X POST -H " + shlex.quote(f"X-Password: {encoded}"),
                f"/api/auth/login?username={account}",
            ).lower()
            cookies = [line for line in headers.splitlines() if line.startswith("set-cookie:") and "filebrowser_quantum_jwt=" in line]
            assert cookies, headers
            for line in cookies:
                assert "httponly" in line and "secure" in line and "samesite=lax" in line, line
                assert "domain=" not in line and "samesite=strict" not in line, line
            client.succeed(f"test -s /tmp/{account}.cookies")

        def browser_read(account):
            return json.loads(
                request(f"-b /tmp/{account}.cookies", "/api/resources?source=files&path=/browser.txt&content=true")
            )["content"]

        with subtest("browser sessions, local client install, and WebDAV share the file tree"):
            for account, password, path in (("admin", admin_pw, "/"), ("user", user_pw, "/user/")):
                login(account, password)
                request(
                    f"-b /tmp/{account}.cookies -X POST -H 'Content-Type: text/plain' --data 'browser upload'",
                    "/api/resources?source=files&path=/browser.txt&override=true",
                )
                assert browser_read(account) == "browser upload"
                auth = "-u " + shlex.quote(f"{account}:{password}")
                assert request(auth, path + "browser.txt") == "browser upload"
                request(auth + " -X MKCOL", path + "webdav")
                request(auth + " -X PUT --data 'WebDAV upload'", path + "webdav/file.txt")
                assert request(auth, path + "webdav/file.txt") == "WebDAV upload"
                request(auth + " -X PROPFIND -H 'Depth: 1'", path + "webdav/")
                request(auth + " -X MOVE -H 'Destination: https://files.test:8443" + path + "webdav/moved.txt'", path + "webdav/file.txt")
                request(auth + " -X DELETE", path + "webdav/moved.txt")
            request(
                "-b /tmp/admin.cookies -X POST -H 'Content-Type: text/plain' --data 'admin only'",
                "/api/resources?source=files&path=/admin-only.txt&override=true",
            )
            assert "server\tenabled" in server.succeed("site-files-client list")
            for db in ("/home/developer/.pki/nssdb", "/home/developer/.config/mozilla/firefox/default"):
                certs = server.succeed(f"runuser -u developer -- certutil -L -d sql:{db}")
                assert "Private file sharing CA" in certs and "site-files (server)" in certs, certs
            local_body = server.succeed(
                "runuser -u developer -- curl --max-time 30 --fail --silent --show-error "
                "--cacert /home/developer/.config/site-files/ca.crt "
                "--cert /home/developer/.config/site-files/client.crt "
                "--key /home/developer/.config/site-files/client.key "
                "-u " + shlex.quote(f"admin:{admin_pw}") + " https://localhost:8443/admin-only.txt"
            )
            assert local_body == "admin only", local_body
            for target, allowed in (
                ("-b /tmp/user.cookies 'https://files.test:8443/api/resources?source=files&path=/admin-only.txt&content=true'", ("403", "404")),
                ("-b /tmp/user.cookies 'https://files.test:8443/api/resources?source=files&path=/..%2Fadmin-only.txt&content=true'", ("403", "404")),
                ("-u " + shlex.quote(f"user:{user_pw}") + " 'https://files.test:8443/admin-only.txt'", ("401", "403")),
                ("-u " + shlex.quote(f"user:{user_pw}") + " 'https://files.test:8443/browser.txt'", ("401", "403")),
            ):
                status = client.succeed("curl --max-time 30 --silent --show-error --cacert /tmp/ca.crt " + identity + "-o /dev/null -w '%{http_code}' " + target)
                assert status in allowed, (target, status)
            server.succeed("systemctl restart site-files-accounts")
            wait_for_file_services(user_pw)
            for account in ("admin", "user"):
                assert browser_read(account) == "browser upload"

        with subtest("a password change revokes the existing browser session"):
            server.succeed("printf '%s' 'changed$test-password' > /run/files-fixture/user; systemctl restart site-files-accounts")
            user_pw = "changed$test-password"
            wait_for_file_services(user_pw)
            assert request("-u " + shlex.quote(f"user:{user_pw}"), "/user/browser.txt") == "browser upload"
            login("admin", admin_pw)
            assert browser_read("admin") == "browser upload"
            status = client.succeed(
                "curl --max-time 30 --silent --show-error --cacert /tmp/ca.crt "
                + identity
                + "-b /tmp/user.cookies -w '%{http_code}' -o /dev/null 'https://files.test:8443/api/resources?source=files&path=/browser.txt&content=true'"
            )
            assert status in ("401", "403"), status
            login("user", user_pw)
            assert browser_read("user") == "browser upload"

        with subtest("SMB chooses the authenticated user's root"):
            client.succeed("printf 'SMB upload' > /tmp/input.txt")
            for account, password, directory in (("admin", admin_pw, root),
                                                  ("user", user_pw, root + "/user")):
                smb = "smbclient --configfile=/dev/null //server/files --client-protection=encrypt -U "
                connection = smb + shlex.quote(account + "%" + password) + " -c "
                client.succeed(connection + shlex.quote("put /tmp/input.txt smb.txt; get smb.txt /tmp/output.txt; mkdir folder"))
                client.succeed("cmp /tmp/input.txt /tmp/output.txt")
                assert server.succeed(f"cat {directory}/smb.txt") == "SMB upload"
                client.succeed(connection + shlex.quote("rename smb.txt renamed.txt; del renamed.txt; rmdir folder"))
            server.succeed(f"runuser -u developer -- sh -c 'printf local > {root}/local.txt; printf local > {root}/user/local.txt'")
            assert request("-u " + shlex.quote(f"admin:{admin_pw}"), "/local.txt") == "local"
            assert request("-u " + shlex.quote(f"user:{user_pw}"), "/user/local.txt") == "local"

        def share(argument):
            server.succeed("systemd-run --unit=files-share --property=User=developer --property=WorkingDirectory=/home/developer/share "
                           "/run/current-system/sw/bin/httpserver " + argument)
            client.wait_until_succeeds(base + "https://files.test:8444/", timeout=90)
            return server.succeed("cat /run/site-httpserver/share-*/container-id").strip()

        def stop_share(container):
            server.succeed("systemctl kill --kill-whom=main --signal=SIGINT files-share.service")
            server.wait_until_succeeds("test ! -S /run/site-httpserver/socket/backend.sock")
            server.wait_until_succeeds(f"test -z \"$(docker ps -aq --no-trunc --filter id={container})\"")
            server.wait_until_succeeds("test \"$(systemctl show -p ActiveState --value files-share)\" = inactive")

        with subtest("foreground temporary shares serve files with their MIME type"):
            server.succeed("install -d -o developer -g users /home/developer/share; printf '%%PDF-1.4 test' > /home/developer/share/report.pdf; printf image > /home/developer/share/image.png")
            for argument in ("", "/home/developer/share", "/home/developer/share/report.pdf"):
                container = share(argument)
                path = "/" if argument.endswith(".pdf") else "/report.pdf"
                checks.expect("content-type: application/pdf" in request("-I", path, 8444).lower(), "mime", path)
                assert request("", path, 8444) == "%PDF-1.4 test"
                ranged = request(r"--no-fail -H 'Range: bytes=0-3' -w '\n%{http_code}'", path, 8444)
                data, status = ranged.rsplit("\n", 1)
                assert status in ("200", "206", "416"), status
                checks.expect(status == "206" and data == "%PDF", "mime", ("PDF range", status, data))
                if not argument.endswith(".pdf"):
                    checks.expect("content-type: image/png" in request("-I", "/image.png", 8444).lower(), "mime", "image.png")
                stop_share(container)

        with subtest("browser navigation delivers a device profile and logs into 8443 via NSS mTLS"):
            server.succeed("site-files-client issue phone")
            server.succeed("printf 'export-test-password\\nexport-test-password\\n' | setsid --fork --wait env SUDO_UID=$(id -u developer) SUDO_GID=$(id -g developer) site-files-client export phone --output-dir /home/developer/share/phone", timeout=30)
            container = share("--code Enrollment-42 /home/developer/share/phone/phone.mobileconfig")
            request("-c /tmp/share.cookies -X POST -H 'X-Share-Code: " + "Enrollment-42".encode().hex() + "'", "/_share/login", 8444)
            for path in ("/", "/phone.mobileconfig"):
                headers = request("-b /tmp/share.cookies -I", path, 8444).lower()
                checks.expect("content-type: application/x-apple-aspen-config" in headers, "mime", path)
            request("-b /tmp/share.cookies -o /tmp/single.mobileconfig", "/", 8444)
            stop_share(container)
            container = share("--random-code /home/developer/share/phone")
            server.wait_until_succeeds("journalctl -u files-share --all -o cat --no-pager | grep -E 'Access code: ([A-Z2-9]{4}-){2}[A-Z2-9]{4}'")
            output = server.succeed("journalctl -u files-share --all -o cat --no-pager")
            code = re.findall(r"Access code: ([A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4})", output)[-1]
            client.succeed(
                "systemd-run --wait --unit=files-enrollment --setenv=HOME=/root --setenv=PATH=/run/current-system/sw/bin "
                "python3 ${./files-browser.py} ${pkgs.chromium}/bin/chromium "
                + shlex.quote(code) + " " + shlex.quote(admin_pw) + " " + shlex.quote(user_pw),
                timeout=120,
            )
            enrollment = json.loads(client.succeed("cat /tmp/files-enrollment.json"))
            assert set(enrollment) == {"editing", "mime", "navigation", "nss"}, enrollment
            for feature, passed in enrollment.items():
                checks.expect(passed, feature, enrollment)
            assert "https://192.168.1.2:8444/" in output, output
            fingerprint = server.succeed("${pkgs.openssl}/bin/openssl x509 -in /var/lib/site-files/server.crt -noout -sha256 -fingerprint").strip().split("=", 1)[1]
            assert fingerprint in output, output
            stop_share(container)

        def check_revoked_phone():
            assert "phone\trevoked" in server.succeed("site-files-client list")
            wait_for_file_services(user_pw)
            assert browser_read("user") == "browser upload"
            status = client.succeed(
                "curl --max-time 30 --silent --show-error --cacert /tmp/ca.crt "
                "--cert-type P12 --cert /tmp/phone.p12:export-test-password "
                "-o /dev/null -w '%{http_code}' https://files.test:8443/"
            )
            assert status == "403", status

        with subtest("revoking a device closes its live connection and survives a web restart"):
            client.succeed(
                "systemd-run --unit=files-connection --setenv=PATH=/run/current-system/sw/bin "
                "python3 ${./files-browser.py} --watch-phone " + shlex.quote(user_pw)
            )
            client.wait_until_succeeds(
                "test -s /tmp/device-connection-port || ! systemctl is-active --quiet files-connection", timeout=30
            )
            port = int(client.succeed("cat /tmp/device-connection-port"))
            client.succeed(
                f"ss -Htn state established '( sport = :{port} and dport = :8443 )' | grep -q . "
                "&& test ! -e /tmp/device-connection-closed"
            )

            # HAProxy expires idle keep-alive connections after 60 seconds.
            started = time.monotonic()
            server.succeed("site-files-client revoke phone", timeout=30)
            remaining = 30 - (time.monotonic() - started)
            assert remaining > 0, "phone revocation exceeded 30 seconds"
            client.wait_until_succeeds(
                "test -e /tmp/device-connection-closed || ! systemctl is-active --quiet files-connection",
                timeout=remaining,
            )
            elapsed = time.monotonic() - started
            client.succeed("test -e /tmp/device-connection-closed")
            assert elapsed <= 30, elapsed
            check_revoked_phone()
            server.succeed("systemctl restart site-files-web")
            check_revoked_phone()

        with subtest("HTTPS diagnostics describe the completed request"):
            body = "x" * 5000
            cursor_out = server.succeed("journalctl -u site-files-web -n 0 --show-cursor --no-pager").strip()
            cursor = next(
                (
                    line.removeprefix("-- cursor: ").strip()
                    for line in cursor_out.splitlines()
                    if line.startswith("-- cursor: ")
                ),
                "",
            )
            after_arg = (" --after-cursor=" + shlex.quote(cursor)) if cursor else ""
            request("-u " + shlex.quote(f"admin:{admin_pw}") + " -X PUT -H 'Content-Type: text/plain' -H 'X-Trace: files-vm' --data " + shlex.quote(body), "/logged.txt?probe=1")
            deadline = time.monotonic() + 10
            while True:
                journal = server.succeed("journalctl -u site-files-web --all -o json --no-pager" + after_arg)
                events = [json.loads(line)["MESSAGE"] for line in journal.splitlines()]
                records = [json.loads(message) for message in events if message.startswith('{')]
                event = next((row for row in reversed(records) if row.get("method") == "PUT"
                              and row.get("path") == "/logged.txt"), None)
                if event is not None or time.monotonic() >= deadline:
                    break
                time.sleep(0.2)
            checks.expect(
                event is not None and event.get("url", "").endswith("?probe=1")
                and str(event.get("status")) in ("200", "201")
                and "x-trace" in event.get("request_headers", "").lower() and bool(event.get("response_headers"))
                and event.get("request_body") == body[:4096],
                "diagnostics", event,
            )
  '';
}
