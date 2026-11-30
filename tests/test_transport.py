"""전송·보안 요구사항: 고정 메시지, 재시도 정책, TLS, 프록시, 키 로깅, Topic 검증."""

import os
import ssl
import tempfile
import time
import unittest
from unittest import mock

from helpers import SECRET_TOPIC, FakeNtfy, TempHome, an, cert_files, listening_socket

# 명세에 적힌 고정 문자열. 구현의 표와 독립적으로 하드코딩한다.
EXPECTED = {
    ("codex", "permission"): "Codex: 권한 승인 필요",
    ("codex", "input"): "Codex: 사용자 입력 필요",
    ("codex", "turn_end"): "Codex: 턴 종료 · 확인 필요",
    ("claude", "permission"): "Claude Code: 권한 승인 필요",
    ("claude", "input"): "Claude Code: 사용자 입력 필요",
    ("claude", "turn_end"): "Claude Code: 턴 종료 · 확인 필요",
    ("claude", "error"): "Claude Code: 오류 발생 · 확인 필요",
}
ALLOWED_HEADERS = {"host", "accept-encoding", "priority", "title", "content-type",
                   "user-agent", "content-length"}


class DeliverTests(unittest.TestCase):
    def setUp(self):
        self.srv = None

    def serve(self, actions=()):
        self.srv = FakeNtfy(actions)
        self.addCleanup(self.srv.close)
        return self.srv

    def test_success_is_post_with_priority3_and_no_extras(self):
        s = self.serve()
        r = s.deliver(SECRET_TOPIC, "본문".encode())
        self.assertTrue(r["ok"])
        self.assertEqual((r["status"], r["attempts"]), (200, 1))
        (req,) = s.requests
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["path"], "/" + SECRET_TOPIC)
        self.assertEqual(req["body"], "본문".encode())
        self.assertEqual(req["headers"]["priority"], "3")
        self.assertLessEqual(set(req["headers"]), ALLOWED_HEADERS)   # click/actions/attach/firebase 없음

    def test_5xx_retries_once_then_gives_up(self):
        s = self.serve([503, 502, 200])
        r = s.deliver(SECRET_TOPIC, b"x")
        self.assertFalse(r["ok"])
        self.assertEqual((r["attempts"], len(s.requests), r["error"]), (2, 2, "http_5xx"))

    def test_5xx_then_success(self):
        s = self.serve([500])
        r = s.deliver(SECRET_TOPIC, b"x")
        self.assertTrue(r["ok"])
        self.assertEqual((r["attempts"], len(s.requests)), (2, 2))

    def test_no_retry_for_3xx_4xx_429(self):
        for status, err in ((301, "http_3xx"), (302, "http_3xx"), (400, "http_4xx"),
                            (404, "http_4xx"), (429, "http_4xx")):
            with self.subTest(status=status):
                s = self.serve([status, 200])
                r = s.deliver(SECRET_TOPIC, b"x")
                self.assertFalse(r["ok"])
                self.assertEqual((r["status"], r["attempts"], r["error"]), (status, 1, err))
                self.assertEqual(len(s.requests), 1)       # 리다이렉트 미추적 포함

    def test_transient_network_error_max_two_attempts(self):
        s = self.serve(["drop", "drop", "drop"])
        r = s.deliver(SECRET_TOPIC, b"x")
        self.assertEqual((r["ok"], r["attempts"], r["error"], len(s.requests)), (False, 2, "network", 2))

    def test_network_error_then_success(self):
        s = self.serve(["drop"])
        r = s.deliver(SECRET_TOPIC, b"x")
        self.assertTrue(r["ok"])
        self.assertEqual(r["attempts"], 2)

    def test_connection_refused_is_network_error_two_attempts(self):
        sock = listening_socket()
        port = sock.getsockname()[1]
        sock.close()
        r = an.deliver(SECRET_TOPIC, b"x", host="127.0.0.1", port=port, retry_gap=0.01)
        self.assertEqual((r["ok"], r["attempts"], r["error"]), (False, 2, "network"))

    def test_no_response_times_out_and_is_bounded(self):
        s = self.serve(["hang", "hang"])
        t0 = time.monotonic()
        r = s.deliver(SECRET_TOPIC, b"x", timeout=0.3)
        self.assertFalse(r["ok"])
        self.assertEqual(r["attempts"], 2)
        self.assertLess(time.monotonic() - t0, 3)

    def test_tls_verification_failure_no_retry(self):
        s = self.serve()
        # 기본 컨텍스트(시스템 CA)는 자체 서명 인증서를 거부해야 한다. 검증 비활성화 코드는 없다.
        r = an.deliver(SECRET_TOPIC, b"x", host="localhost", port=s.port, retry_gap=0.01)
        self.assertEqual((r["ok"], r["attempts"], r["error"]), (False, 1, "tls_verify"))
        self.assertEqual(s.requests, [])

    def test_default_context_verifies(self):
        ctx = an.make_tls_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_env_proxy_is_not_used(self):
        s = self.serve()
        decoy = listening_socket()
        self.addCleanup(decoy.close)
        proxy = "http://127.0.0.1:%d" % decoy.getsockname()[1]
        env = {k: proxy for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy",
                                  "ALL_PROXY", "all_proxy")}
        with mock.patch.dict(os.environ, env):
            r = s.deliver(SECRET_TOPIC, b"x")
        self.assertTrue(r["ok"])
        self.assertEqual(len(s.requests), 1)
        with self.assertRaises(TimeoutError):          # 프록시 소켓에는 연결 시도가 없었다
            decoy.accept()

    def test_sslkeylogfile_is_ignored(self):
        s = self.serve()
        keylog = os.path.join(tempfile.mkdtemp(), "keys.log")
        self.addCleanup(lambda: os.path.exists(keylog) and os.unlink(keylog))
        with mock.patch.dict(os.environ, {"SSLKEYLOGFILE": keylog}):
            ctx = an.make_tls_context()          # -I 없이 실행해도 키 로깅이 꺼져 있어야 한다
            self.assertIsNone(ctx.keylog_filename)
            ctx.load_verify_locations(cafile=cert_files()[0])
            r = an.deliver(SECRET_TOPIC, b"x", host="localhost", port=s.port, context=ctx)
        self.assertTrue(r["ok"])
        self.assertFalse(os.path.exists(keylog))

    def test_invalid_topic_sends_nothing(self):
        s = self.serve()
        for bad in ("", "short", "../etc/passwd", SECRET_TOPIC.upper(), SECRET_TOPIC + "0",
                    SECRET_TOPIC[:-1] + "g", SECRET_TOPIC + "\n", None):
            with self.subTest(topic=bad):
                r = s.deliver(bad, b"x")
                self.assertEqual((r["ok"], r["attempts"], r["error"]), (False, 0, "bad_topic"))
        self.assertEqual(s.requests, [])


class RunSendTests(TempHome):
    def setUp(self):
        super().setUp()
        self.srv = FakeNtfy()
        self.addCleanup(self.srv.close)
        real = an.deliver

        def to_local(topic, body, **kw):
            return real(topic, body, host="localhost", port=self.srv.port,
                        context=self.srv.client_ctx, retry_gap=0.01)
        p = mock.patch.object(an, "deliver", side_effect=to_local)
        p.start()
        self.addCleanup(p.stop)

    def test_each_allowed_event_sends_exact_fixed_string(self):
        self.make_config()
        for (tool, event), text in EXPECTED.items():
            with self.subTest(tool=tool, event=event):
                self.srv.requests.clear()
                res = an.run_send(tool, event, self.paths)
                self.assertTrue(res["ok"])
                (req,) = self.srv.requests
                self.assertEqual(req["body"].decode(), text)
                self.assertEqual(req["path"], "/" + SECRET_TOPIC)
        self.assertEqual(set(an.MESSAGES.values()), set(EXPECTED.values()))

    def test_disallowed_events_send_nothing(self):
        self.make_config()
        for tool, event in (("codex", "error"), ("evil", "turn_end"), ("claude", "bogus"),
                            ("", ""), ("codex", "Stop"), ("codex", "turn_end\n"), ("claude", "test")):
            with self.subTest(tool=tool, event=event):
                self.assertIsNone(an.run_send(tool, event, self.paths))
        self.assertEqual(self.srv.requests, [])
        self.assertFalse(os.path.exists(self.paths["state_dir"]))   # 로그에도 임의 문자열을 남기지 않는다

    def test_missing_secret_file_fails_safely(self):
        res = an.run_send("codex", "turn_end", self.paths)
        self.assertEqual((res["ok"], res["error"]), (False, "no_config"))
        self.assertEqual(self.srv.requests, [])

    def test_bad_config_variants_send_nothing(self):
        for name, content, mode in (("not json", "{oops", 0o600),
                                    ("bad topic", '{"topic": "abc"}', 0o600),
                                    ("group readable", '{"topic": "%s"}' % SECRET_TOPIC, 0o640),
                                    ("shell code", '{"topic": "$(touch /tmp/pwned)"}', 0o600)):
            with self.subTest(name):
                p = self.make_config()
                with open(p, "w") as f:
                    f.write(content)
                os.chmod(p, mode)
                res = an.run_send("claude", "turn_end", self.paths)
                self.assertFalse(res["ok"])
        self.assertEqual(self.srv.requests, [])
        self.assertFalse(os.path.exists("/tmp/pwned"))

    def test_symlinked_config_rejected(self):
        self.make_config()
        real = os.path.join(self.paths["config_dir"], "config.json")
        other = os.path.join(self.home, "elsewhere.json")
        os.rename(real, other)
        os.symlink(other, real)
        self.assertEqual(an.run_send("codex", "turn_end", self.paths)["error"], "bad_config")

    def test_windows_mount_config_rejected(self):
        with self.assertRaises(an.ConfigError):
            an.load_topic("/mnt/c/Users/x/agent-notify")

    def test_log_has_only_safe_fields_and_no_topic(self):
        self.make_config()
        an.run_send("codex", "turn_end", self.paths)
        with open(os.path.join(self.paths["state_dir"], "events.jsonl")) as f:
            raw = f.read()
        self.assertNotIn(SECRET_TOPIC, raw)
        self.assertNotIn("ntfy", raw)
        import json
        rec = json.loads(raw)
        self.assertEqual(set(rec), {"ts", "source", "event", "result", "http_status", "attempts", "elapsed_ms"})
        self.assertEqual((rec["source"], rec["event"], rec["result"], rec["http_status"]),
                         ("codex", "turn_end", "ok", 200))

    def test_log_write_failure_does_not_affect_delivery(self):
        self.make_config()
        os.makedirs(os.path.dirname(self.paths["state_dir"]))
        open(self.paths["state_dir"], "w").close()      # 디렉터리 자리에 일반 파일 → 로그 불가
        res = an.run_send("codex", "turn_end", self.paths)
        self.assertTrue(res["ok"])
        self.assertEqual(len(self.srv.requests), 1)

    def test_cmd_send_never_raises_and_returns_zero(self):
        with mock.patch.object(an, "run_send", side_effect=RuntimeError("boom")):
            self.assertEqual(an.cmd_send(["codex", "turn_end"]), 0)
        with mock.patch.object(an, "run_send", side_effect=KeyboardInterrupt):
            self.assertEqual(an.cmd_send(["codex", "turn_end"]), 0)
        for argv in ([], ["codex"], ["a", "b", "c"]):
            self.assertEqual(an.cmd_send(argv), 0)
        self.assertEqual(self.srv.requests, [])


if __name__ == "__main__":
    unittest.main()
