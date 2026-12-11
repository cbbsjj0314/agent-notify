"""설치·제거: 병합, 보존, 멱등성, 백업, 동시 변경 감지, 부분 실패 복구, Topic 관리.

모든 테스트는 임시 HOME 안에서만 동작한다(실제 ~/.claude, ~/.codex를 건드리지 않는다).
"""

import copy
import json
import os
import stat
import subprocess
import sys
from unittest import mock

import unittest

from helpers import SCRIPT, SECRET_TOPIC, TempHome, an, safe_env

USER_SETTINGS = {
    "model": "sonnet",
    "permissions": {"allow": ["Bash(git status)"], "deny": ["Read(./.env)"], "defaultMode": "default"},
    "hooks": {
        "Stop": [{"hooks": [{"type": "command", "command": "echo user-stop"}]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "user-check.sh"}]}],
    },
    "theme": "auto",
}


def load(path):
    with open(path) as f:
        return json.load(f)


def raw(path):
    with open(path, "rb") as f:
        return f.read()


def strip_managed(doc):
    """우리 handler를 모두 빼고 남는 사용자 설정만 돌려준다(비교용)."""
    doc = copy.deepcopy(doc)
    for ev in list(doc.get("hooks", {})):
        for g in list(doc["hooks"][ev]):
            g["hooks"] = [h for h in g["hooks"] if an.managed_key(h) is None]
            if not g["hooks"]:
                doc["hooks"][ev].remove(g)
        if not doc["hooks"][ev]:
            del doc["hooks"][ev]
    if doc.get("hooks") == {}:
        del doc["hooks"]
    return doc


class InstallBase(TempHome):
    def write_json(self, path, obj, indent=2):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(obj, f, indent=indent, ensure_ascii=False)
            f.write("\n")

    def install(self, **kw):
        out = []
        an.install(self.paths, out=out.append, **kw)
        return out

    def uninstall(self, **kw):
        out = []
        an.uninstall(self.paths, out=out.append, **kw)
        return out

    def backups(self):
        d = os.path.join(self.paths["state_dir"], "backups")
        return sorted(os.listdir(d)) if os.path.isdir(d) else []


class FreshInstallTests(InstallBase):
    def test_creates_valid_files_with_expected_hooks(self):
        self.install()
        codex, claude = load(self.paths["codex"]), load(self.paths["claude"])
        self.assertEqual(set(codex["hooks"]), {"PermissionRequest", "Stop", "PreToolUse"})
        self.assertEqual(codex["hooks"]["PreToolUse"][0]["matcher"], "request_user_input")
        self.assertNotIn("matcher", codex["hooks"]["PermissionRequest"][0])
        self.assertEqual(set(claude["hooks"]), {"Notification", "PreToolUse", "Stop", "StopFailure"})
        matchers = [g["matcher"] for g in claude["hooks"]["Notification"]]
        self.assertEqual(matchers, ["permission_prompt", "elicitation_dialog|elicitation_url_dialog"])
        self.assertEqual(claude["hooks"]["PreToolUse"][0]["matcher"], "AskUserQuestion")
        self.assertNotIn("idle_prompt", json.dumps(claude))
        self.assertNotIn("PermissionRequest", claude["hooks"])          # Claude에는 중복 등록하지 않음
        for doc in (codex, claude):
            for groups in doc["hooks"].values():
                for g in groups:
                    for h in g["hooks"]:
                        self.assertEqual(h["type"], "command")
                        self.assertEqual((h["timeout"], h["async"]), (15, True))
                        self.assertNotIn("onFailure", h)
                        self.assertNotIn(SECRET_TOPIC, h["command"])
                        self.assertIn(self.paths["script"], h["command"])

    def test_program_is_independent_copy_and_topic_is_private(self):
        self.install()
        self.assertFalse(os.path.islink(self.paths["script"]))
        self.assertEqual(raw(self.paths["script"]), raw(SCRIPT))
        self.assertEqual(os.stat(self.paths["script"]).st_mode & 0o777, 0o755)
        cfg = os.path.join(self.paths["config_dir"], "config.json")
        self.assertEqual(os.stat(cfg).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.paths["config_dir"]).st_mode & 0o777, 0o700)
        topic = load(cfg)["topic"]
        self.assertRegex(topic, r"^[0-9a-f]{32}$")
        for p in (self.paths["codex"], self.paths["claude"]):
            self.assertNotIn(topic.encode(), raw(p))
        self.assertIsNotNone(an.load_topic(self.paths["config_dir"]))

    def test_install_output_does_not_print_topic(self):
        out = "\n".join(self.install())
        topic = load(os.path.join(self.paths["config_dir"], "config.json"))["topic"]
        self.assertNotIn(topic, out)

    def test_dry_run_changes_nothing(self):
        out = self.install(dry_run=True)
        self.assertTrue(any("dry-run" in x for x in out))
        self.assertEqual(os.listdir(self.home), [])

    def test_only_option(self):
        self.install(only="claude")
        self.assertTrue(os.path.exists(self.paths["claude"]))
        self.assertFalse(os.path.exists(self.paths["codex"]))


class PreserveTests(InstallBase):
    def test_existing_settings_and_hooks_preserved_with_key_order(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        self.write_json(self.paths["codex"], {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}})
        self.install()
        after = load(self.paths["claude"])
        self.assertEqual(strip_managed(after), USER_SETTINGS)
        self.assertEqual(after["permissions"], USER_SETTINGS["permissions"])      # 권한 정책 불변
        self.assertEqual(list(after)[:4], list(USER_SETTINGS))                    # 키 순서 유지
        self.assertEqual(after["hooks"]["Stop"][0], USER_SETTINGS["hooks"]["Stop"][0])
        self.assertEqual(len(after["hooks"]["Stop"]), 2)
        self.assertEqual(after["hooks"]["PreToolUse"][0], USER_SETTINGS["hooks"]["PreToolUse"][0])
        codex = load(self.paths["codex"])
        self.assertEqual(codex["hooks"]["Stop"][0]["hooks"][0]["command"], "mine")

    def test_indentation_and_trailing_newline_style_preserved(self):
        os.makedirs(os.path.dirname(self.paths["claude"]))
        with open(self.paths["claude"], "w") as f:
            f.write('{\n    "theme": "auto"\n}')
        self.install(only="claude")
        text = raw(self.paths["claude"]).decode()
        self.assertTrue(text.startswith('{\n    "theme": "auto",\n    "hooks"'))
        self.assertFalse(text.endswith("\n"))

    def test_symlinked_settings_stay_symlink(self):
        real = os.path.join(self.home, "dotfiles", "settings.json")
        self.write_json(real, USER_SETTINGS)
        os.makedirs(os.path.dirname(self.paths["claude"]))
        os.symlink(real, self.paths["claude"])
        self.install(only="claude")
        self.assertTrue(os.path.islink(self.paths["claude"]))
        self.assertIn("StopFailure", load(real)["hooks"])

    def test_file_mode_preserved(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        os.chmod(self.paths["claude"], 0o640)
        self.install(only="claude")
        self.assertEqual(os.stat(self.paths["claude"]).st_mode & 0o777, 0o640)

    def test_backup_is_private_exact_copy(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        before = raw(self.paths["claude"])
        self.install(only="claude")
        (name,) = self.backups()
        p = os.path.join(self.paths["state_dir"], "backups", name)
        self.assertEqual(raw(p), before)
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)


class IdempotenceTests(InstallBase):
    def test_repeat_install_is_byte_identical_and_makes_no_new_backup(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        self.install()
        first = (raw(self.paths["claude"]), raw(self.paths["codex"]), self.backups())
        out = self.install()
        self.assertEqual((raw(self.paths["claude"]), raw(self.paths["codex"]), self.backups()), first)
        self.assertTrue(any("추가 0 / 갱신 0 / 제거 0" in x for x in out))
        n = sum(len(g["hooks"]) for gs in load(self.paths["claude"])["hooks"].values() for g in gs
                if any(an.managed_key(h) for h in g["hooks"]))
        self.assertEqual(n, len(an.HOOKS["claude"]))

    def test_stale_or_duplicate_managed_entries_are_repaired(self):
        self.install()
        doc = load(self.paths["claude"])
        dup = copy.deepcopy(doc["hooks"]["Stop"][0])
        doc["hooks"]["Stop"].append(dup)                                  # 중복
        doc["hooks"]["Stop"][0]["hooks"][0]["command"] = doc["hooks"]["Stop"][0]["hooks"][0]["command"].replace(
            "/agent_notify.py", "/old_location.py")                       # 오래된 경로
        self.write_json(self.paths["claude"], doc)
        self.install()
        stops = load(self.paths["claude"])["hooks"]["Stop"]
        self.assertEqual(len(stops), 1)
        self.assertIn(self.paths["script"], stops[0]["hooks"][0]["command"])

    def test_user_hook_that_mentions_agent_notify_is_not_managed(self):
        doc = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo agent-notify agent_notify.py"}]}]}}
        self.write_json(self.paths["claude"], doc)
        self.install(only="claude")
        self.uninstall(only="claude")
        self.assertEqual(load(self.paths["claude"]), doc)


class FailureTests(InstallBase):
    def test_invalid_json_aborts_without_any_change(self):
        os.makedirs(os.path.dirname(self.paths["claude"]))
        with open(self.paths["claude"], "w") as f:
            f.write('{"theme": "auto",,}')
        before = raw(self.paths["claude"])
        with self.assertRaises(an.InstallError):
            self.install()
        self.assertEqual(raw(self.paths["claude"]), before)
        self.assertFalse(os.path.exists(self.paths["script"]))
        self.assertFalse(os.path.exists(self.paths["codex"]))
        self.assertFalse(os.path.exists(self.paths["config_dir"]))
        self.assertEqual(self.backups(), [])

    def test_non_object_json_and_bad_hooks_shape_abort(self):
        for content in ("[]", '{"hooks": []}', '{"hooks": {"Stop": {}}}'):
            with self.subTest(content=content):
                os.makedirs(os.path.dirname(self.paths["claude"]), exist_ok=True)
                with open(self.paths["claude"], "w") as f:
                    f.write(content)
                with self.assertRaises(an.InstallError):
                    self.install(only="claude")
                self.assertEqual(raw(self.paths["claude"]).decode(), content)

    def test_file_changed_just_before_replace_aborts_without_overwriting(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        real_backup = an.make_backup
        changed = {"text": '{"changed": "by another session"}\n'}

        def backup_then_concurrent_edit(*a, **k):
            r = real_backup(*a, **k)
            with open(self.paths["claude"], "w") as f:
                f.write(changed["text"])
            return r

        with mock.patch.object(an, "make_backup", side_effect=backup_then_concurrent_edit):
            with self.assertRaises(an.InstallError):
                self.install(only="claude")
        self.assertEqual(raw(self.paths["claude"]).decode(), changed["text"])
        leftovers = [n for n in os.listdir(os.path.dirname(self.paths["claude"])) if n.startswith(".agent-notify-")]
        self.assertEqual(leftovers, [])

    def test_partial_failure_rolls_back_files_already_replaced(self):
        codex_orig = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "mine"}]}]}}
        self.write_json(self.paths["codex"], codex_orig)
        self.write_json(self.paths["claude"], USER_SETTINGS)
        codex_bytes, claude_bytes = raw(self.paths["codex"]), raw(self.paths["claude"])
        real_replace = os.replace

        def failing_replace(src, dst, *a, **k):
            if os.path.realpath(dst) == os.path.realpath(self.paths["claude"]):
                raise OSError(28, "No space left on device")
            return real_replace(src, dst, *a, **k)

        with mock.patch("os.replace", side_effect=failing_replace):
            with self.assertRaises(OSError):
                self.install()
        self.assertEqual(raw(self.paths["codex"]), codex_bytes)         # 먼저 바뀐 파일도 원복
        self.assertEqual(raw(self.paths["claude"]), claude_bytes)
        self.assertEqual(len(self.backups()), 2)                       # 백업은 남아 있다
        self.install()                                                   # 재시도하면 정상 설치
        self.assertIn("Stop", load(self.paths["claude"])["hooks"])

    def test_partial_failure_removes_files_that_did_not_exist_before(self):
        real_replace = os.replace

        def failing_replace(src, dst, *a, **k):
            if os.path.realpath(dst) == os.path.realpath(self.paths["claude"]):
                raise OSError(5, "I/O error")
            return real_replace(src, dst, *a, **k)

        with mock.patch("os.replace", side_effect=failing_replace):
            with self.assertRaises(OSError):
                self.install()
        self.assertFalse(os.path.exists(self.paths["codex"]))
        self.assertFalse(os.path.exists(self.paths["claude"]))

    def test_refuses_to_overwrite_foreign_program_file(self):
        os.makedirs(os.path.dirname(self.paths["script"]))
        with open(self.paths["script"], "w") as f:
            f.write("#!/bin/sh\necho mine\n")
        with self.assertRaises(an.InstallError):
            self.install()
        self.assertEqual(raw(self.paths["script"]), b"#!/bin/sh\necho mine\n")

    def test_refuses_windows_mount_paths(self):
        paths = an.make_paths("/mnt/c/Users/nobody-agent-notify-test")
        with self.assertRaises(an.InstallError):
            an.install(paths, out=lambda *_: None)
        self.assertFalse(os.path.exists("/mnt/c/Users/nobody-agent-notify-test"))


class UninstallTests(InstallBase):
    def test_removes_only_managed_and_keeps_changes_made_after_install(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        self.install()
        doc = load(self.paths["claude"])
        doc["env"] = {"FOO": "bar"}                                        # 설치 후 사용자가 추가
        doc["hooks"]["SessionStart"] = [{"hooks": [{"type": "command", "command": "later"}]}]
        doc["permissions"]["allow"].append("Bash(ls)")
        self.write_json(self.paths["claude"], doc)
        expected = strip_managed(doc)
        self.uninstall()
        self.assertEqual(load(self.paths["claude"]), expected)
        self.assertFalse(os.path.exists(self.paths["script"]))
        self.assertEqual(load(self.paths["codex"]), {})                     # 우리가 만든 파일은 빈 객체로

    def test_repeat_uninstall_makes_no_change(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        self.install()
        self.uninstall()
        snap = (raw(self.paths["claude"]), raw(self.paths["codex"]), self.backups())
        out = self.uninstall()
        self.assertEqual((raw(self.paths["claude"]), raw(self.paths["codex"]), self.backups()), snap)
        self.assertEqual(load(self.paths["claude"]), USER_SETTINGS)
        self.assertTrue(any("제거 0" in x for x in out))

    def test_uninstall_without_install_is_harmless(self):
        out = self.uninstall()
        self.assertEqual(os.listdir(self.home), [])
        self.assertTrue(out)

    def test_uninstall_detects_concurrent_change(self):
        self.install()
        real_backup = an.make_backup

        def edit_after_backup(*a, **k):
            r = real_backup(*a, **k)
            with open(self.paths["codex"], "w") as f:
                f.write('{"other": true}')
            return r
        with mock.patch.object(an, "make_backup", side_effect=edit_after_backup):
            with self.assertRaises(an.InstallError):
                self.uninstall()
        self.assertEqual(load(self.paths["codex"]), {"other": True})

    def test_purge_removes_topic_and_logs_but_keeps_backups(self):
        self.write_json(self.paths["claude"], USER_SETTINGS)
        self.install()
        an.write_log(self.paths["state_dir"], an.log_record("codex", "turn_end", "ok", 1, 1, 200))
        self.uninstall(purge=True)
        self.assertFalse(os.path.exists(self.paths["config_dir"]))
        self.assertFalse(os.path.exists(os.path.join(self.paths["state_dir"], "events.jsonl")))
        self.assertTrue(self.backups())

    def test_dry_run_changes_nothing(self):
        self.install()
        snap = (raw(self.paths["claude"]), raw(self.paths["codex"]))
        self.uninstall(dry_run=True)
        self.assertEqual((raw(self.paths["claude"]), raw(self.paths["codex"])), snap)


class TopicTests(TempHome):
    def run_cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, "-I", SCRIPT, *args], capture_output=True, text=True,
                              env=safe_env(self.home), input=stdin, timeout=30)

    def test_init_creates_private_random_topic_without_printing_it(self):
        p = self.run_cli("init")
        self.assertEqual(p.returncode, 0)
        cfg = os.path.join(self.paths["config_dir"], "config.json")
        topic = load(cfg)["topic"]
        self.assertRegex(topic, r"^[0-9a-f]{32}$")
        self.assertNotIn(topic, p.stdout + p.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(cfg).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.paths["config_dir"]).st_mode), 0o700)

    def test_init_refuses_to_replace_but_rotate_does(self):
        self.run_cli("init")
        cfg = os.path.join(self.paths["config_dir"], "config.json")
        t1 = load(cfg)["topic"]
        self.assertEqual(self.run_cli("init").returncode, 1)
        self.assertEqual(load(cfg)["topic"], t1)
        p = self.run_cli("init", "--rotate")
        self.assertEqual(p.returncode, 0)
        t2 = load(cfg)["topic"]
        self.assertNotEqual(t1, t2)
        self.assertNotIn(t2, p.stdout + p.stderr)

    def test_show_topic_refuses_when_output_is_captured(self):
        self.run_cli("init")
        topic = load(os.path.join(self.paths["config_dir"], "config.json"))["topic"]
        p = self.run_cli("show-topic")
        self.assertEqual(p.returncode, 1)
        self.assertNotIn(topic, p.stdout + p.stderr)

    def test_topics_are_unique_and_use_secrets(self):
        with mock.patch.object(an.secrets, "token_hex", return_value="a" * 32) as m:
            self.assertEqual(an.new_topic(), "a" * 32)
        m.assert_called_once_with(16)

    def test_cli_install_status_uninstall_roundtrip_in_temp_home(self):
        # macOS는 --python이 필수이므로 실행 중인 인터프리터를 지정한다(Linux에서는 기존 호출 그대로).
        py = ["--python", sys.executable] if sys.platform == "darwin" else []
        self.assertEqual(self.run_cli("install", "--dry-run", *py).returncode, 0)
        self.assertEqual(os.listdir(self.home), [])
        p = self.run_cli("install", *py)
        self.assertEqual(p.returncode, 0, p.stderr)
        s = self.run_cli("status", *py)
        self.assertIn("Hook 3/3 등록됨", s.stdout)
        self.assertIn("Hook 5/5 등록됨", s.stdout)
        topic = load(os.path.join(self.paths["config_dir"], "config.json"))["topic"]
        self.assertNotIn(topic, s.stdout + p.stdout)
        self.assertEqual(self.run_cli("uninstall").returncode, 0)
        self.assertIn("Hook 0/3", self.run_cli("status", *py).stdout)


if __name__ == "__main__":
    unittest.main()
