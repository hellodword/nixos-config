{ inputs }:
{ pkgs, lib, ... }:
let
  notification = import ../fixtures/notifications.nix { inherit pkgs; };
  notificationPackages = import ../../nix/notifications.nix {
    inherit pkgs;
    caBundle = notification.ca;
  };
  targets = [
    "first"
    "second"
    "third"
  ];
in
{
  name = "restic-recovery";
  globalTimeout = 900;
  qemu.forceAccel = true;
  node.pkgsReadOnly = false;
  node.specialArgs = {
    inherit inputs;
    userName = "developer";
  };
  nodes.upstream = {
    imports = [ notification.server ];
    networking.firewall.enable = false;
    services.restic.server = {
      enable = true;
      listenAddress = "127.0.0.1:8001";
      extraFlags = [ "--no-auth" ];
    };
    systemd.services.restic-upload-gate = {
      wantedBy = [ "multi-user.target" ];
      after = [ "restic-rest-server.service" ];
      serviceConfig.ExecStart = "${pkgs.python3}/bin/python3 ${../fixtures/restic_gate.py}";
    };
    services.dnsmasq = {
      enable = true;
      settings = {
        address = [ "/#/192.168.1.2" ];
        no-resolv = true;
      };
    };
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [
      {
        address = "192.168.1.2";
        prefixLength = 24;
      }
    ];
  };
  nodes.machine = { pkgs, ... }: {
    users.users.developer.isNormalUser = true;
    users.users.outsider.isNormalUser = true;
    site.containers.enable = true;
    security.pki.certificateFiles = [ notification.ca ];
    networking.nameservers = [ "192.168.1.2" ];
    networking.useDHCP = false;
    time.timeZone = "America/New_York";
    services.timesyncd.enable = false;
    virtualisation = {
      memorySize = 3072;
      cores = 2;
      emptyDiskImages = [ 2048 ];
      fileSystems."/persist" = {
        device = "/dev/vdb";
        fsType = "ext4";
        autoFormat = true;
        neededForBoot = true;
      };
    };
    imports = [
      (import ./background.nix { scenario = "backup"; })
      ../fixtures/vm-sops.nix
      ../../profiles/laptop/persistence.nix
      ../../modules/services/containers.nix
      ../../modules/services/notifications.nix
      notification.credentials
      ../../modules/services/backup.nix
    ];
    environment.systemPackages = [
      pkgs.curl
      pkgs.restic
      pkgs.python3
      pkgs.jq
    ];
    environment.etc = {
      "backup-test/password" = {
        text = "synthetic-password";
        mode = "0600";
      };
      "backup-test/environment".text = "";
    }
    // lib.genAttrs (map (name: "backup-test/${name}") targets) (name: {
      text = "rest:http://192.168.1.2:8000/${builtins.baseNameOf name}/";
    });
    site.backup = {
      enable = true;
      source = "/persist";
      roots = [
        {
          path = "data";
          required = true;
          excludeNames = [ "Cache" ];
        }
      ];
      targets = lib.genAttrs targets (name: {
        repositoryFile = "/etc/backup-test/${name}";
        passwordFile = "/etc/backup-test/password";
        environmentFile = "/etc/backup-test/environment";
        recoverStaleLocks = true;
        automatic = lib.mkIf (name == "first") {
          backupAttemptsPerWindow = 1;
          heavySpacingSeconds = 86400;
        };
        minimumIntervalSeconds.check = lib.mkIf (name == "first") 0;
      });
    };
  };
  testScript = builtins.readFile ./notifications.py + ''
    import runpy
    runtime = runpy.run_path("${inputs.infra.lib.testing.runtimePy}")
    with runtime["scenario"]([machine, upstream], lambda: [
        (machine, "backup-state", "find /var/lib/site-backup-* -maxdepth 1 -name '*.json' -print -exec cat {} +"),
        (machine, "backup-journal", "journalctl -b -u 'site-backup-*' -n 160 --no-pager"),
        (upstream, "repository", "find /var/lib/restic -path '*/locks/*' -type f; cat /run/restic-held; journalctl -b -u restic-upload-gate -u restic-rest-server -n 100 --no-pager"),
    ]):
        from datetime import timedelta
        import re
        import time

        upstream.start()
        machine.start()
        upstream.wait_for_unit("restic-rest-server.service")
        machine.wait_for_unit("multi-user.target")
        machine.succeed(
            "test \"$(cat /proc/sys/kernel/io_uring_disabled)\" = 1 && "
            "test \"$(cat /run/secrets/vm-smoke)\" = synthetic-sops-ready && "
            "/run/wrappers/bin/sudo --version | grep -qi sudo-rs"
        )
        notification_smoke(machine, upstream, "${notificationPackages.python}/bin/python3", runtime, checks)
        machine.succeed("mkdir -p /persist/data/Cache; echo important > /persist/data/document; echo disposable > /persist/data/Cache/blob; systemd-tmpfiles --create")
        # The uninitialized repository has no config. Exercise the gate and REST server together.
        machine.wait_until_succeeds(
            "test \"$(curl -sS --max-time 5 -o /dev/null -w '%{http_code}' http://192.168.1.2:8000/first/config)\" = 404",
            timeout=60,
        )
        for target in ("first", "second", "third"):
            machine.succeed(f"RESTIC_PASSWORD_FILE=/etc/backup-test/password restic -r rest:http://192.168.1.2:8000/{target}/ init")

        def record(target, name):
            return json.loads(machine.succeed(f"cat /var/lib/site-backup-{target}/{name}.json"))

        def restore(target, destination):
            machine.succeed(f"RESTIC_PASSWORD_FILE=/etc/backup-test/password restic -r rest:http://192.168.1.2:8000/{target}/ restore latest --target {destination} --verify")
            machine.succeed(f"cmp /persist/data/document {destination}/data/document && test ! -e {destination}/data/Cache")

        def health():
            machine.succeed("systemctl start site-backup-status")
            machine.succeed("backup-status >/dev/null")
            return json.loads(machine.succeed("backup-status --json"))["repositories"]

        initial = health()
        assert all(value["backup"]["state"] == "pending" for value in initial.values()), initial
        deadline = initial["first"]["backup"]["dueAt"]
        machine.succeed(f"date -s @{deadline + 1}")
        overdue = health()
        assert overdue["first"]["backup"]["state"] == "stale", overdue
        assert overdue["first"]["check"]["state"] == "pending", overdue

        # At 13:00 Shanghai, activation leaves the next backup for the evening.
        machine.succeed("date -s '2027-03-15 05:00:00 UTC'; systemctl start site-backup-first-automatic")
        machine.succeed("RESTIC_PASSWORD_FILE=/etc/backup-test/password restic -r rest:http://192.168.1.2:8000/first/ snapshots --json | jq -e 'length == 0'")
        # A missed timer catches up inside the morning window, using Shanghai time
        # while the system clock is displayed in Virginia's timezone.
        machine.succeed("date -s '2027-03-16 03:00:00 UTC'; mkdir -p /var/lib/systemd/timers; touch -d '2027-03-15 00:00:00 UTC' /var/lib/systemd/timers/stamp-site-backup-first-automatic.timer; systemctl start site-backup-first-automatic.timer")
        machine.wait_until_succeeds("test -s /var/lib/site-backup-first/backup-success.json", timeout=90)
        machine.wait_until_succeeds("test $(systemctl show site-backup-first-automatic -p SubState --value) = dead", timeout=90)
        morning = record("first", "backup-success")
        machine.succeed("systemctl stop site-backup-first-automatic.timer; systemctl start site-backup-first-automatic")
        assert record("first", "backup-success") == morning
        restore("first", "/restore-morning")

        # Results remain local while the external notification channel is unavailable.
        upstream.succeed("echo 10000 > /run/notification-fixture/failures")
        upstream.succeed("mv /var/lib/restic/second /var/lib/restic/second-offline")
        machine.fail("systemctl start site-backup-second-backup")
        assert record("second", "backup-result")["result"] == "failure"
        assert health()["second"]["backup"]["state"] == "failed"
        upstream.succeed("mv /var/lib/restic/second-offline /var/lib/restic/second")
        machine.succeed("systemctl reset-failed site-backup-second-backup")
        for target in ("first", "second", "third"):
            machine.succeed(f"systemctl start site-backup-{target}-backup")
            assert record(target, "backup-success")["files"] == 2
        for operation in ("check", "restore-test", "maintenance"):
            machine.succeed(f"systemctl start site-backup-first-{operation}")
            assert record("first", operation + "-result")["result"] == "success"
        restore("first", "/restore-maintained")
        assert all(value["backup"]["state"] == "fresh" for value in health().values())

        # A second daily window gets its own recovery point, even less than 12h later.
        machine.succeed("date -s '2027-03-16 13:30:00 UTC'; echo evening > /persist/data/document; systemctl start site-backup-first-automatic")
        evening = record("first", "backup-success")
        assert evening["window"] != morning["window"]
        restore("first", "/restore-evening")

        # A selected nested mount reports a failure while preserving the last success.
        before = record("third", "backup-success")
        machine.succeed("mkdir -p /persist/data/mounted; mount -t tmpfs tmpfs /persist/data/mounted; echo external > /persist/data/mounted/document")
        machine.fail("systemctl start site-backup-third-backup")
        assert record("third", "backup-success") == before
        machine.succeed("umount /persist/data/mounted; systemctl reset-failed site-backup-third-backup; systemctl start site-backup-third-backup")
        restore("third", "/restore-retry")

        locks = "find /var/lib/restic/first/locks -type f -print -quit"

        def hold_upload(marker):
            assert not upstream.succeed(locks).strip()
            upstream.succeed(f"printf %s {marker} > /run/restic-hold")
            machine.succeed("systemctl start --no-block site-backup-first-backup")
            upstream.wait_until_succeeds(f"grep -Fx {marker} /run/restic-held", timeout=60)
            lock = upstream.succeed(locks).strip()
            upstream.succeed(f"test -s {shlex.quote(lock)}")
            job = record("first", "current")
            assert job["operation"] == "backup" and job["result"] == "running", job
            return job["id"], lock

        def assert_interrupted(job_id):
            result = record("first", "backup-result")
            assert result["id"] == job_id and result["result"] == "interrupted", result
            assert record("first", "backup-success") == evening

        machine.succeed("dd if=/dev/urandom of=/persist/data/inflight bs=1M count=8 status=none")
        stopped_id, _ = hold_upload("stop-upload")
        stopped_at = time.monotonic()
        machine.succeed("systemctl stop site-backup-first-backup", timeout=35)
        elapsed = time.monotonic() - stopped_at
        upstream.succeed("rm /run/restic-hold")
        assert not upstream.succeed(locks).strip()
        assert_interrupted(stopped_id)
        checks.expect(elapsed < 30, "stop", elapsed)

        # Disconnect the backend after acquiring a lock. A paused server would still
        # receive a queued DELETE and process it on resume, hiding the stale lock.
        # Another operation for the same repository skips immediately instead of queuing.
        poweroff_id, stale_lock = hold_upload("poweroff-upload")
        assert poweroff_id != stopped_id
        upstream.succeed("ip link set eth1 down")
        machine.succeed("systemctl start site-backup-first-check", timeout=10)
        assert record("first", "check-result")["result"] == "skipped"
        machine.execute("systemctl poweroff --no-block", check_return=False, check_output=False)
        shutdown_at = time.monotonic()
        machine.wait_for_shutdown(timeout=timedelta(seconds=120))
        shutdown_seconds = time.monotonic() - shutdown_at
        checks.expect(shutdown_seconds <= 60, "shutdown", shutdown_seconds)
        event_offset = int(upstream.succeed("wc -l < /run/notification-fixture/events.jsonl"))
        upstream.succeed("rm /run/restic-hold; ip link set eth1 up; echo 0 > /run/notification-fixture/failures")
        upstream.succeed(f"test -s {shlex.quote(stale_lock)}")
        machine.start()
        machine.wait_for_unit("multi-user.target")
        machine.succeed("date -s '2027-03-16 13:40:00 UTC'")
        assert_interrupted(poweroff_id)
        assert health()["first"]["backup"]["state"] == "fresh"
        try:
            machine.succeed("systemctl start site-backup-first-backup")
            # A leftover shared backup lock permits another backup. The next exclusive
            # check exercises exit-11 recovery and removes that dead owner's lock.
            machine.succeed("systemctl start site-backup-first-check")
            assert not upstream.succeed(locks).strip()
            restore("first", "/restore-after-reboot")
            machine.succeed("cmp /persist/data/inflight /restore-after-reboot/data/inflight")
            notification_checks = []
            expected = {}
            for operation in ("backup", "check", "restore-test", "maintenance"):
                result = record("first", operation + "-result")
                assert result["operation"] == operation and result["result"] == "success", result
                expected[operation] = f"host={result['host']}; target=first; operation={operation}; result=success"
                notification_checks.append(
                    f"jq -e --arg id {shlex.quote(result['id'])} "
                    "'.id == $id and (.deliveredChannels | index(\"bark\") != null)' "
                    f"/var/lib/site-backup-first/{operation}-notification.json"
                )
            for target in ("first", "second", "third"):
                notification_checks.append(f"test -z \"$(find /var/lib/site-backup-{target} -name '*-pending.json' -print -quit)\"")
            # One deadline covers the retry timer, its scheduling accuracy
            # and the bounded delivery attempts for the latest persisted results.
            machine.wait_until_succeeds(" && ".join(notification_checks), timeout=180)
            events = upstream.succeed(f"tail -n +{event_offset + 1} /run/notification-fixture/events.jsonl")
            # A successful receipt identifies one target, operation and outcome.
            delivered = {}
            for event in map(json.loads, events.splitlines()):
                if event["status"] != 200:
                    continue
                text = event["body"]["aps"]["alert"]["body"]
                fields = re.findall(r"(?:^|[;,\s])(target|operation|result)\s*[:=]\s*([^;,\s]+)", text)
                values = dict(fields)
                if len(fields) == len(values) == 3:
                    key = (values["target"], values["operation"], values["result"])
                    delivered.setdefault(key, set()).add(text)
            for operation, body in expected.items():
                receipts = delivered.get(("first", operation, "success"))
                assert receipts, (operation, delivered)
                checks.expect(body in receipts, "delivery", (body, receipts))
            machine.succeed("su -s /bin/sh sender -c 'bark 重启后就绪'")
        except Exception as error:
            capture_notification_diagnostics(runtime, error, [
                (machine, "backup-state", "find /var/lib/site-backup-* -maxdepth 1 -name '*.json' -print -exec cat {} +"),
                (machine, "backup-timers", "systemctl list-timers --all 'site-backup-*-notify.timer' --no-pager"),
                (machine, "services", "journalctl -b -u 'site-backup-*-notify.service' -u haproxy -u docker-site-bark -u docker-site-apprise --no-pager -o short-precise"),
                (upstream, "simulator", "journalctl -b -u notification-fixture --no-pager -o short-precise"),
            ])
            raise
        for target in ("first", "second", "third"):
            machine.succeed(f"test $(stat -c %a /var/lib/site-backup-{target}) = 700")
        machine.succeed("systemctl start site-backup-status; backup-status --json > /tmp/backup-status.json")
        machine.copy_from_machine("/tmp/backup-status.json")
  '';
}
