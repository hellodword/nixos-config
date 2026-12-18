"""Verify enrollment material and exercise the real FileBrowser UI over mTLS."""

import base64
import http.client
import json
import os
from pathlib import Path
import plistlib
import ssl
import subprocess
import sys

from playwright.sync_api import Error, TimeoutError as PlaywrightTimeout, expect, sync_playwright


def watch_phone(user_password):
    subprocess.run(["openssl", "pkcs12", "-in", "/tmp/phone.p12", "-passin", "pass:export-test-password",
                    "-noenc", "-out", "/tmp/phone.pem"], check=True)
    context = ssl.create_default_context(cafile="/tmp/ca.crt")
    context.load_cert_chain("/tmp/phone.pem")
    connection = http.client.HTTPSConnection("files.test", 8443, context=context, timeout=30)
    try:
        credentials = base64.b64encode(f"user:{user_password}".encode()).decode()
        connection.request("GET", "/user/browser.txt", headers={"Authorization": "Basic " + credentials})
        response = connection.getresponse()
        assert response.status == 200 and response.read() == b"browser upload"
        assert connection.sock is not None
        Path("/tmp/device-connection-port").write_text(str(connection.sock.getsockname()[1]))
        try:
            assert connection.sock.recv(1) == b""
        except ConnectionResetError:
            pass
        Path("/tmp/device-connection-closed").touch()
    finally:
        connection.close()


if sys.argv[1] == "--watch-phone":
    watch_phone(sys.argv[2])
    sys.exit(0)


chromium_bin, access_code, admin_password, user_password = sys.argv[1:5]

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(executable_path=chromium_bin)
    # Browser enrollment starts without an installed client identity.
    context = browser.new_context(ignore_https_errors=True, accept_downloads=True)
    page = context.new_page()
    page.goto("https://files.test:8444/")
    code = page.get_by_label("访问码")
    submit = page.get_by_role("button", name="打开分享")
    editing = code.get_attribute("type") == "text"
    code.fill("wrong-code")
    with page.expect_response("**/_share/login") as denied:
        submit.click()
    assert denied.value.status == 403 and not any(c["name"] == "site_share" for c in context.cookies())
    expect(submit).to_be_enabled()
    denial_hint = page.get_by_role("status").filter(has_text="访问码不正确").is_visible()
    code.fill(access_code.lower())
    editing &= code.input_value() == access_code
    code.fill("")
    code.press_sequentially(access_code.replace("-", "").lower())
    editing &= code.input_value() == access_code
    # Editing across a separator removes the adjacent character in one keystroke.
    code.press("Home")
    for _ in range(5):
        code.press("ArrowRight")
    code.press("Backspace")
    code.press(access_code[3])
    editing &= code.input_value() == access_code
    if editing:
        with page.expect_response("**/_share/login") as login:
            submit.click()
        assert login.value.status == 204, login.value.status
    else:
        # Use the original code even when the input reformats it incorrectly.
        response = context.request.post("https://files.test:8444/_share/login",
                                        headers={"X-Share-Code": access_code.encode().hex()})
        assert response.status == 204, response.status
        page.reload()
    cookies = [cookie for cookie in context.cookies() if cookie["name"] == "site_share"]
    assert len(cookies) == 1 and cookies[0]["secure"] and cookies[0]["httpOnly"], cookies
    profile_url = "https://files.test:8444/phone.mobileconfig"
    response = context.request.get(profile_url)
    assert response.status == 200, response.status
    mime = response.headers.get("content-type") == "application/x-apple-aspen-config"
    assert response.headers["cache-control"] == "no-store", response.headers
    navigation = "sandbox" not in response.headers.get("content-security-policy", "")
    profile_bytes = response.body()
    for filename in ("phone.p12", "server-ca.cer"):
        response = context.request.get("https://files.test:8444/" + filename)
        assert response.status == 200, response.status
        Path("/tmp", filename).write_bytes(response.body())
    # Chromium verifies the HTTP handoff. The native installation prompt belongs to iOS.
    requests = []
    page.on("request", lambda request: requests.append(request))
    try:
        with page.expect_download(timeout=10000) as transfer:
            page.get_by_role("link", name="phone.mobileconfig", exact=True).click(timeout=10000)
    except PlaywrightTimeout:
        assert page.evaluate("document.readyState") == "complete"
        navigation = False
    else:
        download = transfer.value
        navigation &= any(r.url == profile_url and r.is_navigation_request() and r.method == "GET" for r in requests)
        navigation &= download.suggested_filename == "phone.mobileconfig"
        if download.failure() is None:
            assert download.path().read_bytes() == profile_bytes
        else:
            navigation = False
    browser.close()

assert profile_bytes == Path("/tmp/single.mobileconfig").read_bytes()
profile = plistlib.loads(profile_bytes)
identities = [item for item in profile["PayloadContent"] if item["PayloadType"] == "com.apple.security.pkcs12"]
roots = [item for item in profile["PayloadContent"] if item["PayloadType"] == "com.apple.security.root"]
assert len(identities) == 1 and "Password" not in identities[0]
assert Path("/tmp/phone.p12").read_bytes() == identities[0]["PayloadContent"]
ca = subprocess.check_output(["openssl", "x509", "-in", "/tmp/ca.crt", "-outform", "DER"])
assert len(roots) == 1 and roots[0]["PayloadContent"] == ca
assert Path("/tmp/server-ca.cer").read_bytes() == ca

nssdb = Path.home() / ".pki/nssdb"
nssdb.mkdir(mode=0o700, parents=True, exist_ok=True)
Path("/tmp/empty-pw").write_text("\n")
Path("/tmp/export-pw").write_text("export-test-password\n")
subprocess.run(["certutil", "-N", "-d", f"sql:{nssdb}", "--empty-password"], check=True)
subprocess.run(
    ["certutil", "-A", "-d", f"sql:{nssdb}", "-n", "Private file sharing CA", "-t", "CT,,", "-i", "/tmp/server-ca.cer"],
    check=True,
)
imported = subprocess.run(
    ["pk12util", "-i", "/tmp/phone.p12", "-d", f"sql:{nssdb}", "-k", "/tmp/empty-pw", "-w", "/tmp/export-pw"],
)
# NSS decoding, verification and bag import errors. Database and tool failures are fatal.
if imported.returncode not in (16, 17, 18, 19):
    imported.check_returncode()
nss = imported.returncode == 0

os.environ["NODE_EXTRA_CA_CERTS"] = "/tmp/ca.crt"
with sync_playwright() as playwright:
    browser = playwright.chromium.launch(executable_path=chromium_bin)
    origin = "https://files.test:8443"
    if nss:
        context = browser.new_context()
        page = context.new_page()
        failed = []
        page.on("requestfailed", lambda r: failed.append(r.failure) if r.url == origin + "/" else None)
        try:
            page.goto(origin + "/")
        except Error:
            if failed not in (["net::ERR_BAD_SSL_CLIENT_AUTH_CERT"], ["net::ERR_SSL_CLIENT_AUTH_CERT_NEEDED"]):
                raise
            nss = False
            context.close()
    if not nss:
        context = browser.new_context(client_certificates=[
            {"origin": origin, "pfxPath": "/tmp/phone.p12", "passphrase": "export-test-password"},
        ])
        page = context.new_page()
        page.goto(origin + "/")
    page.locator("form.login-card input[type='text']").fill("admin")
    page.locator("form.login-card input[type='password']").fill(admin_password)
    page.locator("form.login-card input[type='submit']").click()
    page.get_by_text("admin-only.txt").first.wait_for(timeout=30000)
    session_cookies = [cookie for cookie in context.cookies() if cookie["name"] == "filebrowser_quantum_jwt"]
    assert len(session_cookies) == 1, session_cookies
    cookie = session_cookies[0]
    assert cookie["secure"] and cookie["httpOnly"] and cookie["sameSite"] == "Lax", cookie
    assert cookie["domain"] == "files.test", cookie
    page.locator("#upload-input").set_input_files(
        {"name": "via-ui.txt", "mimeType": "text/plain", "buffer": b"FileBrowser upload"}
    )
    item = page.locator('[data-name="via-ui.txt"]')
    item.wait_for()
    page.keyboard.press("Escape")
    item.click(button="right")
    with page.expect_download() as transfer:
        page.locator("#context-menu").get_by_text("Download", exact=True).click()
    assert transfer.value.path().read_bytes() == b"FileBrowser upload"
    browser.close()

result = subprocess.check_output([
    "curl", "--fail", "--silent", "--show-error", "--cacert", "/tmp/ca.crt",
    "--cert-type", "P12", "--cert", "/tmp/phone.p12:export-test-password",
    "--user", f"user:{user_password}", "https://files.test:8443/user/browser.txt",
])
assert result == b"browser upload", result
with open("/tmp/files-enrollment.json", "x") as report:
    json.dump({"editing": editing and denial_hint, "mime": mime, "navigation": navigation, "nss": nss}, report)
