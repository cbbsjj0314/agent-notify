"""Hook 실행 계약: fail-open, 출력 없음, 시간 제한, stdin 비사용.

외부 네트워크는 사용하지 않는다. 실제 스크립트는 하니스(runpy)로 실행하며 네트워크 계층을
가짜로 바꾼다. DNS/연결이 막히는 상황은 getaddrinfo를 멈춰서 재현한다.
"""

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from helpers import SCRIPT, SECRET_TOPIC, TempHome, an, safe_env

SENSITIVE = "SUPER-SECRET-PROMPT-sk-abc123 /home/user/private/project"

# 실제 스크립트를 __main__으로 실행하되 네트워크는 가짜로 대체하는 하니스.
HARNESS = textwrap.dedent('''
    import http.client, json, os, runpy, socket, sys, time
    mode, rec_path, script = sys.argv[1], sys.argv[2], sys.argv[3]

    def no_network(*a, **k):
        raise AssertionError("실제 네트워크 접근 시도")

    class Fake:
        def __init__(self, host, port=None, **kw):
            self.host, self.port = host, port
            self.kw = kw
        def request(self, method, path, body=None, headers=None):
            with open(rec_path, "a") as f:
                f.write(json.dumps({"host": self.host, "port": self.port, "method": method,
                                    "path": path, "body": body.decode(), "headers": headers,
                                    "verify": self.kw["context"].check_hostname}) + "\\n")
        def getresponse(self):
            class R: status = 200
            return R()
        def close(self): pass

    def refused(*a, **k):
        raise ConnectionRefusedError("blocked by test")

    if mode != "dns-hang":      # dns-hang은 getaddrinfo에서 멈추므로 실제 연결 단계에 도달하지 않는다
        socket.create_connection = refused if mode == "blocked" else no_network
    if mode == "fake":
        http.client.HTTPSConnection = Fake
    elif mode == "dns-hang":
        socket.getaddrinfo = lambda *a, **k: time.sleep(600)
    sys.argv = [script] + sys.argv[4:]
    runpy.run_path(script, run_name="__main__")
''')


def run_script(home, mode, rec_path, args, stdin=b"", timeout=60):
    p = subprocess.run([sys.executable, "-I", "-c", HARNESS, mode, rec_path, SCRIPT, *args],
                       input=stdin, capture_output=True, env=safe_env(home), timeout=timeout)
    return p


class SendProcessTests(TempHome):
    def setUp(self):
        super().setUp()
        self.rec = os.path.join(self.home, "requests.jsonl")

    def requests(self):
        if not os.path.exists(self.rec):
            return []
        with open(self.rec) as f:
            return [json.loads(x) for x in f]

    def test_sensitive_stdin_is_never_read_sent_or_logged(self):
        self.make_config()
        p = run_script(self.home, "fake", self.rec, ["send", "codex", "turn_end"],
                       stdin=SENSITIVE.encode() * 1000)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        (req,) = self.requests()
        self.assertEqual(req["body"], "Codex: 턴 종료 · 확인 필요")
        self.assertEqual(req["host"], "ntfy.sh")
        self.assertEqual(req["path"], "/" + SECRET_TOPIC)
        self.assertTrue(req["verify"])
        with open(os.path.join(self.paths["state_dir"], "events.jsonl")) as f:
            blob = json.dumps(req) + f.read()
        self.assertNotIn("SECRET", blob)
        self.assertNotIn("/home/user/private", blob)

    def test_send_does_not_wait_for_stdin(self):
        self.make_config()
        t0 = time.monotonic()
        p = subprocess.Popen([sys.executable, "-I", "-c", HARNESS, "fake", self.rec, SCRIPT,
                              "send", "claude", "turn_end"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env=safe_env(self.home))        # stdin을 열어 둔 채 닫지 않는다
        try:
            p.wait(timeout=10)
        finally:
            p.kill()
            p.communicate()
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(len(self.requests()), 1)

    def test_missing_config_exits_zero_silently_and_sends_nothing(self):
        p = run_script(self.home, "fake", self.rec, ["send", "codex", "permission"])
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        self.assertEqual(self.requests(), [])
        with open(os.path.join(self.paths["state_dir"], "events.jsonl")) as f:
            self.assertEqual(json.loads(f.read())["error"], "no_config")

    def test_bad_arguments_exit_zero_silently(self):
        self.make_config()
        for args in (["send"], ["send", "codex"], ["send", "codex", "bogus"], ["send", "a", "b", "c"],
                     ["send", "--help"], ["send", "claude", "../../etc"]):
            with self.subTest(args=args):
                p = run_script(self.home, "fake", self.rec, args)
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        self.assertEqual(self.requests(), [])

    def test_network_failure_exits_zero_with_empty_output(self):
        self.make_config()
        # 'fake'가 아닌 모드: socket.create_connection이 즉시 예외 → 실제 연결 없이 네트워크 오류 경로
        p = run_script(self.home, "blocked", self.rec, ["send", "codex", "turn_end"])
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        with open(os.path.join(self.paths["state_dir"], "events.jsonl")) as f:
            r = json.loads(f.readline())
        self.assertEqual((r["result"], r["error"], r["attempts"]), ("fail", "network", 2))

    def test_watchdog_exits_zero_even_when_main_thread_is_stuck(self):
        code = ("import importlib.util,sys,time\n"
                "s=importlib.util.spec_from_file_location('an',%r);m=importlib.util.module_from_spec(s);"
                "s.loader.exec_module(m)\nm.start_watchdog(1)\ntime.sleep(60)\nsys.exit(7)\n") % SCRIPT
        t0 = time.monotonic()
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, timeout=30)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        self.assertLess(time.monotonic() - t0, 5)

    def test_production_watchdog_ends_dns_hang_at_about_12_seconds(self):
        """실제 운영 제한(12초)을 그대로 사용한다. DNS 조회가 멈춘 상황."""
        self.make_config()
        t0 = time.monotonic()
        p = run_script(self.home, "dns-hang", self.rec, ["send", "codex", "turn_end"], timeout=40)
        elapsed = time.monotonic() - t0
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        self.assertGreater(elapsed, 11)
        self.assertLess(elapsed, 16)


class WrapperTests(TempHome):
    """GNU timeout + 셸 래퍼가 어떤 실패에서도 출력 없이 0으로 끝나는지."""

    def fake_python(self, body):
        p = os.path.join(self.home, "fakepython")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, 0o755)
        return p

    def command(self, python=None, term=13, kill=1, script=None):
        return an.build_hook_command(script or SCRIPT, "codex", "Stop", "turn_end",
                                     python=python or an.PYTHON_BIN, term=term, kill_after=kill)

    def run_cmd(self, cmd, shell="/bin/sh", timeout=60, cwd="/"):
        t0 = time.monotonic()
        p = subprocess.run([shell, "-c", cmd], capture_output=True, timeout=timeout, cwd=cwd,
                           env=safe_env(self.home))
        return p, time.monotonic() - t0

    def assert_failopen(self, p):
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))

    def test_command_shape_is_fixed_and_contains_no_topic(self):
        cmd = self.command()
        self.assertIn("/usr/bin/timeout -k 1 13 /usr/bin/python3 -I", cmd)
        self.assertIn("send codex turn_end </dev/null || :", cmd)
        self.assertIn(">/dev/null 2>&1", cmd)
        self.assertNotIn("--foreground", cmd)
        self.assertNotIn(SECRET_TOPIC, cmd)
        self.assertNotIn("\n", cmd)

    def test_works_in_sh_bash_and_zsh(self):
        py = self.fake_python('exit 3')
        for shell in ("/bin/sh", "/bin/bash", "/usr/bin/zsh", "/bin/zsh"):
            if not os.path.exists(shell):
                continue
            with self.subTest(shell=shell):
                p, _ = self.run_cmd(self.command(python=py), shell=shell)
                self.assert_failopen(p)

    def test_python_missing(self):
        p, _ = self.run_cmd(self.command(python="/nonexistent/python3"))
        self.assert_failopen(p)

    def test_python_crash_and_odd_exit_codes(self):
        for code in (1, 2, 124, 125, 126, 127, 137, 255):
            with self.subTest(code=code):
                p, _ = self.run_cmd(self.command(python=self.fake_python(f"echo out; echo err >&2; exit {code}")))
                self.assert_failopen(p)

    def test_script_syntax_error_is_silent(self):
        bad = os.path.join(self.home, "bad.py")
        with open(bad, "w") as f:
            f.write("def (:\n")
        p, _ = self.run_cmd(self.command(script=bad))
        self.assert_failopen(p)

    def test_timeout_missing_is_failopen(self):
        cmd = self.command().replace("/usr/bin/timeout", "/nonexistent/timeout")
        p, _ = self.run_cmd(cmd)
        self.assert_failopen(p)

    def test_short_timeout_kills_hung_python_even_if_it_ignores_term(self):
        py = self.fake_python("trap '' TERM\nwhile :; do sleep 1; done")
        p, elapsed = self.run_cmd(self.command(python=py, term=1, kill=1))
        self.assert_failopen(p)
        self.assertLess(elapsed, 6)

    def test_production_limits_term13_kill14(self):
        """운영 값(13초 TERM, 1초 후 KILL) 그대로: TERM을 무시하는 프로세스가 약 14초에 정리된다."""
        py = self.fake_python("trap '' TERM\nwhile :; do sleep 1; done")
        p, elapsed = self.run_cmd(self.command(python=py))
        self.assert_failopen(p)
        self.assertGreater(elapsed, 13)
        self.assertLess(elapsed, 18)

    def test_independent_of_cwd_and_quotes_awkward_paths(self):
        weird = os.path.join(self.home, "it's a dir")
        os.makedirs(weird)
        script = os.path.join(weird, "agent_notify.py")
        rec = os.path.join(self.home, "argv.txt")
        py = self.fake_python('for a in "$@"; do printf "%s\\n" "$a" >> ' + rec + '; done')
        shutil.copy(SCRIPT, script)
        p, _ = self.run_cmd(self.command(python=py, script=script), cwd="/tmp")
        self.assert_failopen(p)
        with open(rec) as f:
            self.assertEqual(f.read().split("\n")[:-1], ["-I", script, "send", "codex", "turn_end"])

    def test_stdin_is_devnull(self):
        py = self.fake_python('cat > ' + os.path.join(self.home, "stdin.txt"))
        p = subprocess.run(["/bin/sh", "-c", self.command(python=py)], input=SENSITIVE.encode(),
                           capture_output=True, timeout=20, env=safe_env(self.home))
        self.assert_failopen(p)
        with open(os.path.join(self.home, "stdin.txt")) as f:
            self.assertEqual(f.read(), "")

    def test_relative_or_multiline_paths_rejected(self):
        for bad in ("relative.py", "/tmp/a\nb.py"):
            with self.assertRaises(an.InstallError):
                an.build_hook_command(bad, "codex", "Stop", "turn_end")


if __name__ == "__main__":
    unittest.main()
