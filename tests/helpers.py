"""테스트 공용 도구. 외부 네트워크와 실제 사용자 설정을 절대 건드리지 않는다."""

import http.server
import importlib.util
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "agent_notify.py")

spec = importlib.util.spec_from_file_location("agent_notify", SCRIPT)
an = importlib.util.module_from_spec(spec)
spec.loader.exec_module(an)

SECRET_TOPIC = "0123456789abcdef0123456789abcdef"


def safe_env(home, **extra):
    """실제 홈/설정으로 새지 않는 환경변수. HOME은 반드시 임시 디렉터리."""
    env = {"PATH": "/usr/bin:/bin", "HOME": home, "LANG": "C.UTF-8"}
    env.update(extra)
    return env


class TempHome(unittest.TestCase):
    """임시 HOME을 제공한다. CODEX_HOME/CLAUDE_CONFIG_DIR 영향도 제거한다."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="agent-notify-test-")
        self.addCleanup(shutil.rmtree, self.home, True)
        self._saved = {k: os.environ.pop(k, None) for k in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")}
        self.addCleanup(self._restore_env)
        self.paths = an.make_paths(self.home)
        assert self.paths["codex"].startswith(self.home)
        assert self.paths["claude"].startswith(self.home)

    def _restore_env(self):
        for k, v in self._saved.items():
            if v is not None:
                os.environ[k] = v

    def make_config(self, topic=SECRET_TOPIC, mode=0o600):
        os.makedirs(self.paths["config_dir"], mode=0o700, exist_ok=True)
        os.chmod(self.paths["config_dir"], 0o700)
        p = os.path.join(self.paths["config_dir"], "config.json")
        with open(p, "w") as f:
            f.write('{"version": 1, "topic": "%s"}\n' % topic)
        os.chmod(p, mode)
        return p


_cert_dir = None


def cert_files():
    """localhost용 자체 서명 인증서를 한 번만 생성한다(테스트 전용)."""
    global _cert_dir
    if _cert_dir is None:
        _cert_dir = tempfile.mkdtemp(prefix="agent-notify-cert-")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
             "-nodes", "-keyout", "k.pem", "-out", "c.pem", "-days", "2", "-subj", "/CN=localhost",
             "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
            cwd=_cert_dir, check=True, capture_output=True)
    return os.path.join(_cert_dir, "c.pem"), os.path.join(_cert_dir, "k.pem")


class FakeNtfy:
    """로컬 HTTPS 서버. actions: 요청마다 소비되는 응답 큐(status|'drop'|'hang'), 비면 200."""

    def __init__(self, actions=()):
        self.requests = []
        self.actions = list(actions)
        self.release = threading.Event()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                outer.requests.append({"method": "POST", "path": self.path,
                                       "headers": {k.lower(): v for k, v in self.headers.items()},
                                       "body": body})
                action = outer.actions.pop(0) if outer.actions else 200
                if action == "drop":
                    self.connection.close()
                    return
                if action == "hang":
                    outer.release.wait(30)
                    return
                self.send_response(action)
                if 300 <= action < 400:
                    self.send_header("Location", "/redirected")
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            do_GET = do_POST

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        cert, key = cert_files()
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sctx.load_cert_chain(cert, key)
        self.server = Server(("127.0.0.1", 0), Handler)
        self.server.socket = sctx.wrap_socket(self.server.socket, server_side=True,
                                              do_handshake_on_connect=False)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.client_ctx = ssl.create_default_context(cafile=cert)

    def deliver(self, topic, body, **kw):
        kw.setdefault("retry_gap", 0.01)
        return an.deliver(topic, body, host="localhost", port=self.port, context=self.client_ctx, **kw)

    def close(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


def listening_socket():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(5)
    s.settimeout(0.2)
    return s
