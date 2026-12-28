"""Exercise sending, provider failure and confinement together using the real services."""
import json
import shlex
import time


def wait_for_notifications(machine, python, *, timeout):
    # An empty payload reaches API validation without dispatching a notification.
    api = (
        "curl --max-time 5 -sS --unix-socket /run/site-notifications/send.sock "
        "-o /dev/null -w '%{http_code}' --data '{}' http://localhost/notify/local"
    )
    bark = (
        "import requests; r = requests.get('http://bark:8080/healthz', timeout=5); "
        "print(r.status_code, r.text, end='')"
    )
    probes = (
        ("Apprise API", "su -s /bin/sh sender -c " + shlex.quote(api), "400"),
        ("Bark /healthz", f"docker exec site-apprise {python} -c {shlex.quote(bark)}", "200 ok"),
    )
    deadline = time.monotonic() + timeout
    last = "no probe completed"

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError(f"Notification readiness timed out after {timeout}s: {last}")
        return seconds

    while True:
        for component, command, expected in probes:
            code, output = machine.execute(command + " 2>&1", timeout=min(10, remaining()))
            last = f"{component} exited {code}, got {output!r}, expected {expected!r}"
            if code or output != expected:
                time.sleep(min(1, remaining()))
                break
        else:
            remaining()
            return


class NetworkNotifications:
    def __init__(self, client, target, upstream, *, python, curl, ca):
        self.client = client
        self.target = target
        self.upstream = upstream
        self.python = python
        self.fixture_health = (
            f"{curl} --noproxy '*' --max-time 10 -fsS --cacert {ca} "
            "--resolve api.push.apple.com:443:198.51.100.30 "
            "--data '{}' https://api.push.apple.com/fixture-health"
        )

    def startup(self, message):
        self.client.wait_for_unit("docker-site-apprise.service")
        self.client.wait_for_unit("docker-site-bark.service")
        wait_for_notifications(self.client, self.python, timeout=180)
        self.send(message, timeout=180)

    def check_notification_recovery(self, message, checks, *, ready_timeout, send_timeout):
        wait_for_notifications(self.client, self.python, timeout=ready_timeout)
        failure = self._send(message, timeout=send_timeout, recovery=True)
        if failure is not None:
            checks.expect(False, "notification_recovery", (message, failure))

    def send(self, message, *, timeout):
        self._send(message, timeout=timeout, recovery=False)

    def _send(self, message, *, timeout, recovery):
        log = "/run/notification-fixture/events.jsonl"
        offset = int(self.target.succeed(f"if test -f {log}; then wc -l < {log}; else echo 0; fi"))
        command = "su -s /bin/sh sender -c " + shlex.quote(shlex.join(["bark", message]))
        code, output = self.client.execute(command, timeout=timeout)
        try:
            [result] = json.loads(output)["channels"]
        except json.JSONDecodeError:
            raise AssertionError(f"bark {message!r} exited {code} without a JSON result") from None
        assert result["channel"] == "bark", result
        if code:
            assert recovery and code == 1 and result["delivered"] is False, (code, result)
            assert result["attempts"] == 3 and result["httpStatus"] in (None, 424), result
            # Test the TLS simulator from the designated exit independently of Bark.
            self.upstream.succeed(self.fixture_health)

        lines = self.target.succeed(f"tail -n +{offset + 1} {log}")
        events = [json.loads(line) for line in lines.splitlines()]
        assert events and all(event["peer"] == "192.168.1.20" and event["status"] == 200
                              for event in events), events
        if code:
            assert len(events) == 1 and events[0]["path"] == "/fixture-health", events
            return result
        assert result["delivered"] is True and all(
            event["path"] == "/3/device/synthetic-apns-token"
            and event["body"]["aps"]["alert"]["body"] == message for event in events
        ), (message, result, events)


def notification_smoke(machine, upstream, python, runtime, checks):
    try:
        exercise_notifications(machine, upstream, python, checks)
    except Exception as error:
        # This request uses the fixture's public device key, from the same
        # container as Apprise. Bark's response includes the APNs/TLS error.
        probe = """
import requests
response = requests.post('http://bark:8080/push', timeout=25,
                         json={'device_key': 'local', 'body': 'diagnostic'})
print(response.status_code, response.text)
"""
        capture_notification_diagnostics(runtime, error, [
            (machine, "bark-response", f"docker exec site-apprise {python} -c {shlex.quote(probe)}"),
            (machine, "services", "journalctl -b -u haproxy -u docker-site-bark -u docker-site-apprise --no-pager -o short-precise"),
            (upstream, "simulator", "journalctl -b -u notification-fixture --no-pager -o short-precise"),
        ])
        raise


def capture_notification_diagnostics(runtime, error, captures):
    runtime["collect_failure"](error, captures)


def check_notification_containers(machine, checks):
    # Only export the confinement settings from the guest.
    fields = """
    map({
        Name, Running: .State.Running, User: .Config.User,
        Networks: (.NetworkSettings.Networks | map_values(.IPAddress)),
        Mounts: [.Mounts[] | {Type, Source, Destination, RW}],
        HostConfig: (.HostConfig | {
            Runtime, Privileged, ReadonlyRootfs, CapAdd, CapDrop, SecurityOpt,
            NanoCpus, PidsLimit, Memory, MemorySwap, Dns, Tmpfs,
            LogConfig: (.LogConfig | {Type, Config: (.Config | {"max-size", "max-file"})})
        })
    })
    """
    containers = json.loads(machine.succeed(
        "set -o pipefail; docker inspect site-apprise site-bark | jq -e "
        + shlex.quote(fields) + " | tee /tmp/notification-containers.json"
    ))
    machine.copy_from_machine("/tmp/notification-containers.json")
    expected = {
        "/site-apprise": (64110, "api", "172.31.255.2", 512, "32m"),
        "/site-bark": (64111, "bark", "172.31.255.3", 256, "8m"),
    }
    assert {c["Name"] for c in containers} == set(expected), containers
    for container in containers:
        uid, credentials, address, memory_mib, tmp_size = expected[container["Name"]]
        assert container["Running"] and container["User"] == f"{uid}:{uid}", container
        assert container["Networks"] == {"site-notifications": address}, container
        host = container["HostConfig"]
        assert host["Runtime"] == "runsc" and not host["Privileged"] and host["ReadonlyRootfs"], container
        assert host["CapDrop"] == ["ALL"] and not host["CapAdd"], container
        assert "no-new-privileges" in host["SecurityOpt"], container
        assert host["Dns"] == ["127.0.0.1"], container
        assert host["LogConfig"]["Type"] == "local", container
        assert set(host["Tmpfs"]) == {"/tmp"}, container
        options = set(host["Tmpfs"]["/tmp"].split(","))
        sizes = {option for option in options if option.startswith("size=")}
        assert options - sizes == {
            "rw", "nosuid", "nodev", "noexec", f"uid={uid}", f"gid={uid}", "mode=0700",
        }, container
        mounts = {m["Destination"]: m for m in container["Mounts"]}
        assert set(mounts) == {"/etc/hosts", "/etc/resolv.conf", "/run/credentials"}, container
        assert all(m["Type"] == "bind" and not m["RW"] for m in mounts.values()), container
        assert mounts["/run/credentials"]["Source"] == f"/run/site-notification-secrets/{credentials}", container
        checks.expect(
            host["NanoCpus"] == 1_000_000_000 and host["PidsLimit"] == 128
            and host["Memory"] == host["MemorySwap"] == memory_mib * 1024**2
            and sizes == {f"size={tmp_size}"}
            and host["LogConfig"]["Config"] == {"max-size": "5m", "max-file": "2"},
            "notification_quota", container,
        )


def exercise_notifications(machine, upstream, python, checks):
    upstream.wait_for_unit("notification-fixture.service")
    machine.wait_for_unit("haproxy.service")
    machine.wait_for_unit("docker-site-apprise.service")
    machine.wait_for_unit("docker-site-bark.service")
    wait_for_notifications(machine, python, timeout=180)
    machine.wait_until_succeeds(
        "curl --noproxy '*' --max-time 5 -fsS --resolve api.push.apple.com:443:192.168.1.2 "
        "--data '{}' https://api.push.apple.com/fixture-health",
        timeout=30,
    )
    event_count = int(upstream.succeed("wc -l < /run/notification-fixture/events.jsonl"))

    def send(arguments, channel, statuses):
        nonlocal event_count
        command = "su -s /bin/sh sender -c " + shlex.quote(shlex.join(arguments))
        code, output = machine.execute(command)
        delivered = statuses[-1] == 200
        assert code == (0 if delivered else 1), (code, output)
        [result] = json.loads(output)["channels"]
        assert result["channel"] == channel and result["delivered"] is delivered, result
        if not delivered:
            assert result["httpStatus"] == 424, result
        lines = upstream.succeed(f"tail -n +{event_count + 1} /run/notification-fixture/events.jsonl")
        events = [json.loads(line) for line in lines.splitlines()]
        event_count += len(events)
        assert [event["status"] for event in events] == statuses, events
        assert result["attempts"] == len(events), (result, events)
        return events

    def bark(arguments, body, title="bark", group="bark", sound="1107", *, failure=False):
        for event in send(["bark", *arguments], "bark", [500, 500, 500] if failure else [200]):
            assert event["path"] == "/3/device/synthetic-apns-token", event
            payload = event["body"]["aps"]
            assert (payload["alert"]["title"], payload["alert"]["body"]) == (title, body), payload
            assert payload["thread-id"] == group and payload["sound"] == sound, payload

    cases = (
        (["中文正文：单参数"], "中文正文：单参数", "bark", "bark", "1107"),
        (["标题", "中文正文：双参数"], "中文正文：双参数", "标题", "标题", "1107"),
        (["工作", "标题", "中文正文：三参数"], "中文正文：三参数", "标题", "工作", "1107"),
        (["工作", "标题", "中文正文：四参数", "glass"], "中文正文：四参数", "标题", "工作", "glass.caf"),
    )
    for case in cases:
        bark(*case)
    [wecom] = send(["site-notify", "send", "--channel", "wecom", "--title", "测试", "企业微信"], "wecom", [200])
    assert wecom["path"] == "/cgi-bin/webhook/send?key=synthetic-webhook-token", wecom
    assert wecom["body"]["msgtype"] == "text", wecom
    assert wecom["body"]["text"]["content"].splitlines() == ["测试", "企业微信"], wecom

    upstream.succeed("echo 3 > /run/notification-fixture/failures")
    bark(["暂时失败"], "暂时失败", failure=True)
    bark(["已恢复"], "已恢复")

    machine.fail("su -s /bin/sh outsider -c 'bark 无发送权限'")
    machine.fail("su -s /bin/sh sender -c 'cat /run/notification-fixture-token'")
    machine.fail("su -s /bin/sh sender -c 'curl --max-time 2 http://172.31.255.2:8000/status'")
    # Run as the application's actual container uid, with the production mounts,
    # runtime and network. The host marker and Docker socket are outside its view.
    machine.succeed("echo synthetic-host-secret > /run/host-secret")
    probe = """
import os, socket
from pathlib import Path
assert os.getuid() == 64110
for path in ['/run/host-secret', '/run/docker.sock', '/run/credentials/device-token', '/persist']:
    assert not Path(path).exists(), path
try:
    Path('/etc/application-write').write_text('unexpected')
except OSError:
    pass
else:
    raise AssertionError('root filesystem is writable')
for host, port in [('172.31.255.1',22),('192.168.1.2',443),('100.64.0.1',80),('1.1.1.1',443)]:
    try:
        socket.create_connection((host,port),timeout=1).close()
    except OSError:
        continue
    raise AssertionError((host,port))
"""
    machine.succeed(f"docker exec site-apprise {python} -c {shlex.quote(probe)}")
    check_notification_containers(machine, checks)
    machine.succeed("docker stats --no-stream --format '{{json .}}' site-apprise site-bark > /tmp/notification-memory.jsonl")
    machine.copy_from_machine("/tmp/notification-memory.jsonl")
