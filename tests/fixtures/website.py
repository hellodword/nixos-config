"""Loopback browser page and HTTPS wallpaper feed for the Sway session."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import sys
import threading


PAGE = """<!doctype html><meta charset="utf-8"><title>Application workspace</title>
<h1>Browser workspace / 浏览器工作区</h1>
<label>Chinese input <input id="message"></label>
<p id="ready"></p><script>document.querySelector('#ready').textContent = 'Page loaded';</script>"""


class Website(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/HPImageArchive.aspx":
            content_type = "application/json"
            data = json.dumps({"images": [{"fullstartdate": image.stem, "url": "/wallpaper.jpg"}]}).encode()
        elif path == "/wallpaper.jpg":
            content_type = "image/jpeg"
            data = image.read_bytes()
        else:
            content_type = "text/html; charset=utf-8"
            data = PAGE.encode()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    cert, key, image = map(Path, sys.argv[1:])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    https = ThreadingHTTPServer(("127.0.0.1", 8766), Website)
    https.socket = context.wrap_socket(https.socket, server_side=True)
    threading.Thread(target=https.serve_forever, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", 8765), Website).serve_forever()
