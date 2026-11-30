"""JSONL 로그: 동시성, 회전, 잠금 실패, 쓰기 실패."""

import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from helpers import ROOT, SCRIPT, an, safe_env

FIELDS = {"ts", "source", "event", "result", "http_status", "attempts", "elapsed_ms"}


def rec(n=0):
    return an.log_record("codex", "turn_end", "ok", n, 1, 200)


def read_lines(path):
    with open(path, "rb") as f:
        return f.read().splitlines()


class LogTests(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(tempfile.mkdtemp(prefix="agent-notify-log-"), "state")
        self.log = os.path.join(self.dir, "events.jsonl")
        self.addCleanup(__import__("shutil").rmtree, os.path.dirname(self.dir), True)

    def test_record_fields_and_permissions(self):
        self.assertTrue(an.write_log(self.dir, rec(5)))
        (line,) = read_lines(self.log)
        self.assertEqual(set(json.loads(line)), FIELDS)
        self.assertEqual(os.stat(self.dir).st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.log).st_mode & 0o777, 0o600)

    def test_error_field_is_optional_fixed_code(self):
        r = an.log_record("claude", "error", "fail", 3, 2, 503, "http_5xx")
        self.assertEqual(r["error"], "http_5xx")

    def test_rotation_keeps_one_generation_and_bounds_size(self):
        limit = 2000
        for i in range(200):
            an.write_log(self.dir, rec(i), max_bytes=limit)
        self.assertTrue(os.path.exists(self.log + ".1"))
        self.assertFalse(os.path.exists(self.log + ".2"))
        self.assertLessEqual(os.path.getsize(self.log), limit)
        self.assertLessEqual(os.path.getsize(self.log + ".1"), limit)
        for p in (self.log, self.log + ".1"):
            for line in read_lines(p):
                self.assertEqual(set(json.loads(line)), FIELDS)

    def test_default_limit_is_about_1mb(self):
        self.assertEqual(an.LOG_MAX_BYTES, 1_000_000)

    def test_lock_held_by_other_skips_only_this_log_entry(self):
        os.makedirs(self.dir, mode=0o700)
        fd = os.open(os.path.join(self.dir, "events.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with mock.patch.object(an, "LOG_LOCK_GAP", 0.001):
            self.assertFalse(an.write_log(self.dir, rec()))
        self.assertFalse(os.path.exists(self.log))
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertTrue(an.write_log(self.dir, rec()))      # 해제 후에는 정상 기록

    def test_unwritable_state_dir_returns_false_without_raising(self):
        os.makedirs(os.path.dirname(self.dir), exist_ok=True)
        open(self.dir, "w").close()
        self.assertFalse(an.write_log(self.dir, rec()))

    def test_symlinked_log_is_not_followed(self):
        os.makedirs(self.dir, mode=0o700)
        target = os.path.join(os.path.dirname(self.dir), "victim")
        open(target, "w").close()
        os.symlink(target, self.log)
        self.assertFalse(an.write_log(self.dir, rec()))
        self.assertEqual(os.path.getsize(target), 0)

    def test_concurrent_processes_never_corrupt_records(self):
        code = (
            "import importlib.util,sys\n"
            "s=importlib.util.spec_from_file_location('an',%r);m=importlib.util.module_from_spec(s);"
            "s.loader.exec_module(m)\n"
            "for i in range(60): m.write_log(sys.argv[1], m.log_record('codex','turn_end','ok',i,1,200), max_bytes=6000)\n"
        ) % SCRIPT
        procs = [subprocess.Popen([sys.executable, "-c", code, self.dir], env=safe_env(self.dir))
                 for _ in range(8)]
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0)
        total = 0
        for p in (self.log, self.log + ".1"):
            if os.path.exists(p):
                self.assertLessEqual(os.path.getsize(p), 6000)
                for line in read_lines(p):
                    self.assertEqual(set(json.loads(line)), FIELDS)   # 깨지거나 섞인 줄 없음
                    total += 1
        self.assertGreater(total, 0)
        self.assertFalse(os.path.exists(self.log + ".2"))


if __name__ == "__main__":
    unittest.main()
