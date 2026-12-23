"""Synthetic DNS/egress fixtures; loopback by default, explicit VM LAN optional."""
import contextlib
import errno
import ipaddress
import select
import socket
import socketserver
import ssl
import struct
import subprocess
import time
import threading


TCP, UDP = socket.SOCK_STREAM, socket.SOCK_DGRAM


class PortReservations(contextlib.ExitStack):
    """Keep a configuration's listeners reserved until the child can bind them."""

    def __init__(self):
        super().__init__()
        self.ports = set()

    def reserve(self, *protocols, address="127.0.0.1", ipv6=False):
        addresses = [address, "::1"] if ipv6 else [address]
        for _ in range(32):
            with contextlib.ExitStack() as candidate:
                port = 0
                try:
                    for host in addresses:
                        for kind in protocols or (TCP,):
                            family = socket.AF_INET6 if ":" in host else socket.AF_INET
                            sock = candidate.enter_context(socket.socket(family, kind))
                            sock.bind((host, port))
                            port = sock.getsockname()[1]
                except OSError as error:
                    if error.errno != errno.EADDRINUSE:
                        raise
                    continue
                if port not in self.ports:
                    self.enter_context(candidate.pop_all())
                    self.ports.add(port)
                    return port
        raise OSError(errno.EADDRINUSE, f"cannot reserve a distinct port for {addresses} {protocols}")


def read_exact(sock, size):
    result = b""
    while len(result) < size:
        block = sock.recv(size - len(result))
        if not block:
            raise EOFError("short socket read")
        result += block
    return result


def dns_question(data):
    offset, labels = 12, []
    while data[offset]:
        size = data[offset]
        labels.append(data[offset + 1:offset + 1 + size].decode("ascii"))
        offset += size + 1
    offset += 1
    kind = struct.unpack("!H", data[offset:offset + 2])[0]
    return ".".join(labels), kind, offset + 4


class TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class UDPServer(socketserver.ThreadingUDPServer):
    allow_reuse_address = True
    daemon_threads = True


class TCPServer6(TCPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()


@contextlib.contextmanager
def serve(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@contextlib.contextmanager
def serve_pair(handler, companion, address="127.0.0.1", port=0):
    """Bind both servers to one port before starting either."""
    for attempt in range(32):
        tcp = TCPServer((address, port), handler)
        number = tcp.server_address[1]
        try:
            other = companion(number)
        except OSError as error:
            tcp.server_close()
            if port or error.errno != errno.EADDRINUSE or attempt == 31:
                raise
            continue
        with serve(tcp), serve(other):
            yield number
            return


@contextlib.contextmanager
def dns_server(ipv4, ipv6="fd00::11", address="127.0.0.1", port=0):
    calls = []
    def response(data):
        name, kind, end = dns_question(data)
        calls.append((name, kind))
        address = ipaddress.ip_address(ipv4 if kind == 1 else ipv6).packed
        header = data[:2] + struct.pack("!5H", 0x8180, 1, 1, 0, 0)
        return header + data[12:end] + b"\xc0\x0c" + struct.pack("!HHIH", kind, 1, 0, len(address)) + address
    class UDP(socketserver.BaseRequestHandler):
        def handle(self):
            data, sock = self.request
            sock.sendto(response(data), self.client_address)
    class TCP(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            try:
                while True:
                    size = struct.unpack("!H", read_exact(self.request, 2))[0]
                    result = response(read_exact(self.request, size))
                    self.request.sendall(struct.pack("!H", len(result)) + result)
            except (EOFError, OSError):
                return
    with serve_pair(TCP, lambda number: UDPServer((address, number), UDP), address, port) as number:
        yield number, calls


@contextlib.contextmanager
def http_server(address="127.0.0.1", port=0):
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.settimeout(3)
            self.request.recv(8192)
            self.request.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 6\r\n\r\ndirect")
    with serve((TCPServer6 if ":" in address else TCPServer)((address, port), Handler)) as server:
        yield server.server_address[1]


@contextlib.contextmanager
def socks_server(dns_port, http_port, address="127.0.0.1", port=0, *, source_address=None):
    calls = []
    connections = []
    dns_ports = [dns_port] if isinstance(dns_port, int) else list(dns_port)
    http_ports = [http_port] if isinstance(http_port, int) else list(http_port)
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            connections.append(sock)
            sock.settimeout(4)
            try:
                version, methods = read_exact(sock, 2)
                if version != 5:
                    return
                read_exact(sock, methods)
                sock.sendall(b"\x05\x00")
                version, command, reserved, kind = read_exact(sock, 4)
                if command != 1:
                    return
                if kind == 1:
                    host = socket.inet_ntop(socket.AF_INET, read_exact(sock, 4))
                elif kind == 4:
                    host = socket.inet_ntop(socket.AF_INET6, read_exact(sock, 16))
                elif kind == 3:
                    host = read_exact(sock, read_exact(sock, 1)[0]).decode("ascii")
                else:
                    return
                port = struct.unpack("!H", read_exact(sock, 2))[0]
                calls.append((host, port))
                # Fixture cannot make any external connection, even if misconfigured.
                if port not in [*dns_ports, *http_ports]:
                    sock.sendall(b"\x05\x02\x00\x01" + b"\0" * 6)
                    return
                sock.sendall(b"\x05\x00\x00\x01" + b"\0" * 6)
                if port in http_ports:
                    sock.recv(8192)
                    sock.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 5\r\n\r\nproxy")
                    return
                with socket.create_connection(("127.0.0.1", port), timeout=3, source_address=source_address) as upstream:
                    while True:
                        ready, _, _ = select.select([sock, upstream], [], [], 3)
                        if not ready:
                            return
                        for source in ready:
                            block = source.recv(65535)
                            if not block:
                                return
                            (upstream if source is sock else sock).sendall(block)
            except (OSError, EOFError):
                return
    server = TCPServer((address, port), Handler)
    with serve(server):
        try:
            yield server.server_address[1], calls
        finally:
            for connection in connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def socks_handshake(sock):
    sock.sendall(b"\x05\x01\x00")
    if read_exact(sock, 2) != b"\x05\x00":
        raise OSError("SOCKS authentication rejected")


def socks_http(port, domain, destination, payload=None):
    with socket.create_connection(("127.0.0.1", port), timeout=4) as sock:
        sock.settimeout(4)
        socks_handshake(sock)
        try:
            address = ipaddress.ip_address(domain)
            host = bytes([1 if address.version == 4 else 4]) + address.packed
        except ValueError:
            name = domain.encode("ascii")
            host = b"\x03" + bytes([len(name)]) + name
        sock.sendall(b"\x05\x01\x00" + host + struct.pack("!H", destination))
        version, code, reserved, kind = read_exact(sock, 4)
        if version != 5 or reserved != 0 or kind not in (1, 3, 4) or code not in (0, 1):
            raise ValueError("unexpected SOCKS CONNECT reply")
        size = read_exact(sock, 1)[0] if kind == 3 else {1: 4, 4: 16}[kind]
        if not size:
            raise ValueError("empty SOCKS address")
        read_exact(sock, size + 2)
        if code == 1:
            raise OSError("SOCKS connection rejected")
        sock.sendall(payload if payload is not None else f"GET / HTTP/1.0\r\nHost: {domain}\r\n\r\n".encode())
        data = b""
        while block := sock.recv(8192):
            data += block
        if not data:
            raise EOFError("connection closed without an HTTP response")
        header, separator, body = data.partition(b"\r\n\r\n")
        if not separator or f"Content-Length: {len(body)}".encode() not in header.splitlines():
            raise ValueError("incomplete HTTP fixture response")
        return body.decode()


def wait_for_proxy(process, root, port, *, tls_cert=None):
    tls = ssl.create_default_context(cafile=str(tls_cert)) if tls_cert else None
    log = root / "sing-box.log"

    def check_running():
        if (status := process.poll()) is not None:
            raise AssertionError(f"proxy exited with status {status} on port {port}\n{log.read_text()}")

    deadline = time.monotonic() + 30
    while True:
        check_running()
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1) as sock:
                if tls:
                    with tls.wrap_socket(sock, server_hostname="resolver.test"):
                        pass
                else:
                    socks_handshake(sock)
        except (OSError, EOFError) as error:
            if time.monotonic() >= deadline:
                raise AssertionError(f"proxy listener {port} not ready: {error}\n{log.read_text()}") from error
            time.sleep(0.05)
        else:
            check_running()
            return


@contextlib.contextmanager
def proxy_process(executable, root, log, port, *, tls_cert=None):
    process = subprocess.Popen([executable, "run", "-D", str(root), "-c", str(root / "network.json")], stdout=log, stderr=log)
    try:
        wait_for_proxy(process, root, port, tls_cert=tls_cert)
        yield
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
