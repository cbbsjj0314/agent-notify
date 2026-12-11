"""Hook 정의 회귀(golden)와 --python 인터프리터 선택·검증.

기본 Hook 정의는 기준 revision 7a724a6과 바이트 단위로 같아야 한다.
모든 테스트는 임시 HOME에서만 동작하며 외부 네트워크를 쓰지 않는다.
"""

import contextlib
import io
import json
import os
import select
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import SCRIPT, TempHome, an, safe_env

# 7a724a6의 desired_entries()로 생성한 값(make_paths("/home/u")). 기본 경로의 Hook 정의를 고정한다.
_TAIL = " </dev/null || : ; exit 0 ) >/dev/null 2>&1 # agent-notify:"
_HEAD = "( /usr/bin/timeout -k 1 13 /usr/bin/python3 -I /home/u/.local/bin/agent_notify.py send "
GOLDEN = [
    [["codex", "PermissionRequest", "permission"], "PermissionRequest", None,
     _HEAD + "codex permission" + _TAIL + "codex:PermissionRequest:permission"],
    [["codex", "Stop", "turn_end"], "Stop", None,
     _HEAD + "codex turn_end" + _TAIL + "codex:Stop:turn_end"],
    [["codex", "PreToolUse", "input"], "PreToolUse", "request_user_input",
     _HEAD + "codex input" + _TAIL + "codex:PreToolUse:input"],
    [["claude", "Notification", "permission"], "Notification", "permission_prompt",
     _HEAD + "claude permission" + _TAIL + "claude:Notification:permission"],
    [["claude", "Notification", "input"], "Notification", "elicitation_dialog|elicitation_url_dialog",
     _HEAD + "claude input" + _TAIL + "claude:Notification:input"],
    [["claude", "PreToolUse", "input"], "PreToolUse", "AskUserQuestion",
     _HEAD + "claude input" + _TAIL + "claude:PreToolUse:input"],
    [["claude", "Stop", "turn_end"], "Stop", None,
     _HEAD + "claude turn_end" + _TAIL + "claude:Stop:turn_end"],
    [["claude", "StopFailure", "error"], "StopFailure", None,
     _HEAD + "claude error" + _TAIL + "claude:StopFailure:error"],
]
GOLDEN_AWKWARD = ("( /usr/bin/timeout -k 1 13 /usr/bin/python3 -I '/home/o'\"'\"'brien x/.local/bin/"
                  "agent_notify.py' send codex turn_end </dev/null || : ; exit 0 ) >/dev/null 2>&1 "
                  "# agent-notify:codex:Stop:turn_end")


def entries_json(paths):
    return [json.dumps([list(k), ev, m, h], ensure_ascii=False)
            for t in ("codex", "claude") for k, ev, m, h in an.desired_entries(t, paths)]


class GoldenHookDefinitionTests(TempHome):
    def test_default_hook_definitions_are_byte_identical_to_baseline(self):
        expected = [json.dumps([k, ev, m, {"type": "command", "command": c, "timeout": 15, "async": True}],
                               ensure_ascii=False) for k, ev, m, c in GOLDEN]
        self.assertEqual(entries_json(an.make_paths("/home/u")), expected)

    def test_default_quoting_is_unchanged(self):
        (cmd,) = [h["command"] for k, _, _, h in an.desired_entries("codex", an.make_paths("/home/o'brien x"))
                  if k == ("codex", "Stop", "turn_end")]
        self.assertEqual(cmd, GOLDEN_AWKWARD)

    def test_hook_python_roundtrip(self):
        paths = an.make_paths(self.home)
        for py in (an.PYTHON_BIN, "/opt/some where/bin/python3", "/x/it's/python3"):
            cmd = an.build_hook_command(paths["script"], "claude", "Stop", "turn_end", python=py)
            self.assertEqual(an.hook_python(cmd), py)
        cmd = an.build_hook_command(paths["script"], "claude", "Stop", "turn_end")
        # 스크립트 경로가 바뀐 Hook에서도 인터프리터는 판별한다
        self.assertEqual(an.hook_python(cmd.replace("agent_notify.py", "old.py")), an.PYTHON_BIN)
        for other in ("echo hi", "", cmd.replace(" -I ", " "), cmd.replace(an.PYTHON_BIN, "python3"),
                      cmd.replace("/usr/bin/timeout", "/opt/timeout"), cmd.replace("-k 1 13", "-k 2 20"),
                      cmd.replace(an.PYTHON_BIN, "'/unterminated")):
            self.assertIsNone(an.hook_python(other))


class CheckPythonTests(TempHome):
    def fake(self, name, body, mode=0o755):
        p = os.path.join(self.home, name)
        with open(p, "w") as f:
            f.write(body)
        os.chmod(p, mode)
        return p

    def test_rejections_use_fixed_codes(self):
        cases = {
            "python3": "not_absolute",
            "/tmp/a\nb": "not_absolute",
            os.path.join(self.home, "missing"): "not_executable",
            self.home: "not_executable",
            self.fake("noexec", "#!/bin/sh\nexit 0\n", 0o644): "not_executable",
            self.fake("junk", "\x7fnot-a-program\n"): "launch_failed",
            self.fake("fails", "#!/bin/sh\nexit 1\n"): "check_failed",
            self.fake("garbage", "#!/bin/sh\necho hello\n"): "check_failed",
            self.fake("old", "#!/bin/sh\necho '3.9.6|LibreSSL 2.8.3'\n"): "too_old:3.9.6",
        }
        for path, code in cases.items():
            with self.subTest(path=path):
                self.assertEqual(an.check_python(path), (False, code))

    def test_hung_interpreter_and_its_children_are_killed_on_timeout(self):
        # 자손이 살아 있는 동안에는 FIFO 쓰기 끝이 열려 있다. 종료(좀비 포함)되면 fd가 닫혀 EOF가 된다.
        # PID 존재 여부는 좀비가 남는 환경에서 종료를 판정할 수 없으므로 쓰지 않는다.
        fifo = os.path.join(self.home, "alive.fifo")
        os.mkfifo(fifo, 0o600)
        rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, rfd)
        py = self.fake("hang", "#!/bin/sh\nexec 3>'%s'\nsleep 300 </dev/null >/dev/null 2>&1 &\n"
                               "printf x >&3\nwait\n" % fifo)
        t0 = time.monotonic()
        self.assertEqual(an.check_python(py, timeout=0.5), (False, "timeout"))
        self.assertLess(time.monotonic() - t0, 5)
        seen, eof, deadline = b"", False, time.monotonic() + 10
        while not eof and time.monotonic() < deadline:
            select.select([rfd], [], [], 0.2)
            try:
                chunk = os.read(rfd, 64)
            except BlockingIOError:     # 쓰기 끝이 아직 열려 있음 = 자손 생존
                continue
            seen += chunk
            eof = chunk == b""
        self.assertEqual(seen, b"x")    # 자손이 실제로 시작되어 쓰기 끝을 열었음
        self.assertTrue(eof, "timeout 후에도 자손 프로세스가 남아 있다")

    @unittest.skipIf(sys.version_info[:2] < an.PY_MIN_VERSION, "실행 중인 Python이 검증 하한 미만")
    def test_current_interpreter_passes(self):
        ok, info = an.check_python(sys.executable)
        self.assertTrue(ok, info)
        self.assertTrue(info.startswith("%d.%d.%d, " % sys.version_info[:3]))

    def test_macos_install_requires_explicit_python(self):
        for platform, args, rc in (("darwin", ["install"], 1), ("darwin", ["install", "--dry-run"], 1),
                                   ("linux", ["install", "--dry-run"], 0)):
            with self.subTest(platform=platform, args=args):
                err = io.StringIO()
                with mock.patch.dict(os.environ, {"HOME": self.home}), \
                        mock.patch.object(an.sys, "platform", platform), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(an.cli(args), rc)
                self.assertEqual(os.listdir(self.home), [])
                if rc:
                    self.assertIn("--python", err.getvalue())

    def test_install_aborts_before_any_change_when_validation_fails(self):
        bad = self.fake("fails", "#!/bin/sh\nexit 1\n")
        before = sorted(os.listdir(self.home))
        for py in ("python3", bad, os.path.join(self.home, "missing")):
            with self.subTest(py=py):
                paths = dict(self.paths, python=py)
                with self.assertRaises(an.InstallError):
                    an.install(paths, out=lambda *_: None, python_explicit=True)
                self.assertEqual(sorted(os.listdir(self.home)), before)


@unittest.skipIf(sys.version_info[:2] < an.PY_MIN_VERSION, "실행 중인 Python이 검증 하한 미만")
class CliPythonOptionTests(TempHome):
    def setUp(self):
        super().setUp()
        d = os.path.join(self.home, "py bin")      # 기본값과 다른 경로(공백 포함), 같은 인터프리터
        os.makedirs(d)
        self.py = os.path.join(d, "python3")
        os.symlink(sys.executable, self.py)

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-I", SCRIPT, *args], capture_output=True, text=True,
                              env=safe_env(self.home), timeout=60)

    def raw(self):
        out = []
        for p in (self.paths["codex"], self.paths["claude"]):
            with open(p, "rb") as f:
                out.append(f.read())
        return out

    def test_install_and_status_with_explicit_python(self):
        p = self.run_cli("install", "--python", self.py)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Python: %s (실행 확인 통과" % self.py, p.stdout)
        for tool in ("codex", "claude"):
            with open(self.paths[tool]) as f:
                doc = json.load(f)
            for groups in doc["hooks"].values():
                for g in groups:
                    for h in g["hooks"]:
                        self.assertEqual(an.hook_python(h["command"]), self.py)
        s = self.run_cli("status", "--python", self.py)
        self.assertIn("Hook 3/3 등록됨", s.stdout)
        self.assertIn("Hook 5/5 등록됨", s.stdout)
        self.assertIn("Python(비교 기준): %s (실행 확인 통과" % self.py, s.stdout)
        self.assertNotIn("비교 기준과 다름", s.stdout)
        # 비교 기준(기본값)과 등록된 Hook의 Python이 다르면 둘을 구분해 보여 준다
        s = self.run_cli("status")
        self.assertIn("Hook 0/3 등록됨", s.stdout)
        self.assertIn("Python(비교 기준): %s" % an.PYTHON_BIN, s.stdout)
        self.assertEqual(s.stdout.count("비교 기준과 다름: %s" % self.py), 2)

    def test_reinstall_without_python_does_not_revert_silently(self):
        # CLI는 macOS에서 --python 없는 install을 먼저 거부하므로, 플랫폼과 무관하게 API로 확인한다.
        quiet = lambda *_: None
        explicit = dict(self.paths, python=self.py)
        an.install(explicit, out=quiet, python_explicit=True)
        before = self.raw()
        for kw in ({}, {"dry_run": True}, {"only": "claude"}):
            with self.subTest(**kw):
                with self.assertRaisesRegex(an.InstallError, "다른 Python"):
                    an.install(self.paths, out=quiet, **kw)
                self.assertEqual(self.raw(), before)
        out = []
        an.install(explicit, out=out.append, python_explicit=True)      # 같은 경로 명시: 변경 없음
        self.assertTrue(any("추가 0 / 갱신 0 / 제거 0" in x for x in out), out)
        self.assertEqual(self.raw(), before)

    def test_unknown_interpreter_in_managed_hook_is_not_replaced_silently(self):
        # CLI는 macOS에서 --python 없는 install을 먼저 거부하므로, 플랫폼과 무관하게 API로 확인한다.
        quiet = lambda *_: None
        an.install(self.paths, out=quiet)                     # 기본 인터프리터로 설치
        with open(self.paths["claude"]) as f:
            doc = json.load(f)
        h = doc["hooks"]["Stop"][0]["hooks"][0]
        h["command"] = h["command"].replace("/usr/bin/timeout", "/old/timeout")   # 형식이 달라 판별 불가
        with open(self.paths["claude"], "w") as f:
            json.dump(doc, f, indent=2)
        before = self.raw()
        for kw in ({}, {"dry_run": True}, {"only": "claude"}):
            with self.subTest(**kw):
                with self.assertRaisesRegex(an.InstallError, "확인할 수 없습니다"):
                    an.install(self.paths, out=quiet, **kw)
                self.assertEqual(self.raw(), before)
        out = []
        an.status(self.paths, out=out.append)
        self.assertIn("  Python을 확인할 수 없는 agent-notify Hook: 1개", out)
        an.install(dict(self.paths, python=self.py), out=quiet, python_explicit=True)   # 명시하면 교체
        out = []
        an.status(dict(self.paths, python=self.py), out=out.append)
        self.assertTrue(any("Hook 5/5 등록됨" in x for x in out), out)

    def test_explicit_change_of_python_is_allowed(self):
        self.assertEqual(self.run_cli("install", "--python", self.py).returncode, 0)
        other = os.path.join(self.home, "other", "python3")
        os.makedirs(os.path.dirname(other))
        os.symlink(sys.executable, other)
        p = self.run_cli("install", "--python", other)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("갱신 3", p.stdout)
        self.assertIn("갱신 5", p.stdout)
        self.assertIn("Hook 5/5 등록됨", self.run_cli("status", "--python", other).stdout)

    def test_invalid_python_option_changes_nothing(self):
        for py in ("python3", os.path.join(self.home, "missing")):
            with self.subTest(py=py):
                p = self.run_cli("install", "--python", py)
                self.assertEqual(p.returncode, 1)
                self.assertIn("--python", p.stderr)
                self.assertEqual(sorted(os.listdir(self.home)), ["py bin"])

    def test_uninstall_removes_hooks_installed_with_explicit_python(self):
        self.assertEqual(self.run_cli("install", "--python", self.py).returncode, 0)
        self.assertEqual(self.run_cli("uninstall").returncode, 0)
        self.assertIn("Hook 0/3", self.run_cli("status", "--python", self.py).stdout)
        self.assertFalse(os.path.exists(self.paths["script"]))


if __name__ == "__main__":
    unittest.main()
