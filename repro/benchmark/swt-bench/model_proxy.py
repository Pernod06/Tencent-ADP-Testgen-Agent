"""经 Unix socket 把隔离网络中的模型请求送到允许的服务。"""

import select
import socket
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import BaseRequestHandler, ThreadingTCPServer, ThreadingUnixStreamServer
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from urllib.parse import urlsplit


PROXY_SOCKET = "/tmp/model.sock"
PROXY_PORT = 18782
PROXY_URL = f"http://127.0.0.1:{PROXY_PORT}"


def relay(first, second):
    peers = {first: second, second: first}
    # 允许客户端半关闭写端后继续接收流式输出。
    while peers:
        ready, _, _ = select.select(list(peers), [], [], 900)
        if not ready:
            return
        for source in ready:
            target = peers[source]
            chunk = source.recv(65536)
            if chunk:
                target.sendall(chunk)
            else:
                target.shutdown(socket.SHUT_WR)
                del peers[source]


def endpoint_address(url):
    port = url.port
    if not url.hostname or port == 0:
        raise ValueError("Invalid model endpoint")
    if port is None:
        port = 80 if url.scheme == "http" else 443
    return url.hostname, port


def configured_targets(base_url):
    if not base_url:
        # 未显式配置 CODEBUDDY_BASE_URL 时只放行公开产品端点，
        # 内网网关请通过 CODEBUDDY_BASE_URL 显式传入。
        return {("www.codebuddy.ai", 443)}
    try:
        parsed = urlsplit(base_url)
        if (parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username
                and not parsed.password):
            return {endpoint_address(parsed)}
    except ValueError:
        pass
    raise ValueError("CODEBUDDY_BASE_URL 需要有效的 HTTP 或 HTTPS 服务地址")


class ModelRequest(BaseHTTPRequestHandler):
    # CONNECT 的首部后直接进入 TLS。禁止预读首部之后的数据。
    rbufsize = 0

    def log_message(self, *_):
        pass

    def handle(self):
        with self.server.track(self.connection):
            super().handle()

    def connect(self, destination):
        try:
            target = endpoint_address(destination)
        except ValueError:
            self.send_error(400, "Invalid model endpoint")
            return None
        if target not in self.server.allowed_targets:
            self.send_error(403, "Destination is not an allowed model endpoint")
            return None
        try:
            upstream = socket.create_connection(target, timeout=15)
        except OSError:
            self.send_error(502, "Model endpoint connection failed")
            return None
        upstream.settimeout(None)
        return upstream

    def do_CONNECT(self):
        try:
            upstream = self.connect(urlsplit("//" + self.path))
        except ValueError:
            self.send_error(400, "Invalid model endpoint")
            return
        if upstream is not None:
            with upstream, self.server.track(upstream):
                self.send_response_only(200, "Connection established")
                self.end_headers()
                relay(self.connection, upstream)

    def forward_http(self):
        try:
            destination = urlsplit(self.path)
        except ValueError:
            self.send_error(400, "Invalid model endpoint")
            return
        if destination.scheme != "http":
            self.send_error(400, "Use CONNECT for HTTPS")
            return
        upstream = self.connect(destination)
        if upstream is not None:
            with upstream, self.server.track(upstream):
                path = destination.path or "/"
                if destination.query:
                    path += "?" + destination.query
                headers = [
                    f"{name}: {value}\r\n" for name, value in self.headers.items()
                    if name.lower() not in {"host", "connection", "proxy-connection", "proxy-authorization"}
                ]
                request = (f"{self.command} {path} HTTP/1.1\r\nHost: {destination.netloc}\r\n"
                           "Connection: close\r\n" + "".join(headers) + "\r\n")
                upstream.sendall(request.encode("latin-1"))
                relay(self.connection, upstream)

    do_GET = do_HEAD = do_POST = forward_http


class SandboxProxy(ThreadingUnixStreamServer):
    def __init__(self, path, allowed_targets):
        self.allowed_targets = allowed_targets
        self.connections = set()
        self.lock = Lock()
        self.closing = False
        super().__init__(path, ModelRequest)

    @contextmanager
    def track(self, connection):
        with self.lock:
            if self.closing:
                raise ConnectionAbortedError("Model proxy is shutting down")
            self.connections.add(connection)
        try:
            yield
        finally:
            with self.lock:
                self.connections.discard(connection)

    def server_close(self):
        with self.lock:
            self.closing = True
            for connection in self.connections:
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()

    def handle_error(self, request, client_address):
        # 超时终止模型进程时，已有连接会被关闭。
        pass


@contextmanager
def model_proxy(base_url):
    targets = configured_targets(base_url)
    with TemporaryDirectory(prefix="swt-model-") as directory:
        path = Path(directory) / "proxy.sock"
        with SandboxProxy(str(path), targets) as server:
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            worker.start()
            try:
                yield path
            finally:
                server.shutdown()
                worker.join()


class BridgeRequest(BaseRequestHandler):
    def handle(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as upstream:
            upstream.connect(PROXY_SOCKET)
            relay(self.request, upstream)


def run_cli(command):
    import subprocess

    with ThreadingTCPServer(("127.0.0.1", PROXY_PORT), BridgeRequest) as bridge:
        bridge.daemon_threads = True
        Thread(target=bridge.serve_forever, daemon=True).start()
        return subprocess.call(command)


if __name__ == "__main__":
    sys.exit(run_cli(sys.argv[1:]))
