#!/usr/bin/python3 -I
"""agent-notify: Codex CLI / Claude Code Hook 이벤트를 ntfy.sh 푸시 알림으로 보내는 개인용 유틸리티.

AGENT_NOTIFY_MARKER (installer가 "우리 파일"임을 확인하는 표식)

- 표준 라이브러리만 사용한다. 운영 Hook은 `/usr/bin/python3 -I`로 실행한다
  (`install --python`으로 다른 절대 경로를 지정할 수 있으며 macOS에서는 지정이 필요하다).
- `send`는 어떤 경우에도 종료 코드 0, 출력 없음(fail-open)이다.
- 외부로는 (도구, 이벤트)에 대응하는 고정 문자열만 전송한다. Hook stdin은 읽지 않는다.
"""

import errno
import fcntl
import http.client
import json
import os
import re
import secrets
import shlex
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

# ---------------------------------------------------------------- 상수

NTFY_HOST = "ntfy.sh"
NTFY_PORT = 443
SOCKET_TIMEOUT = 3.0        # 소켓 타임아웃(초). DNS·전체 요청 시간은 보장하지 않는다.
WATCHDOG_SECONDS = 12.0     # send 내부 종료 목표
RETRY_BUDGET = 8.0          # 이 시간이 지나면 재시도하지 않는다
RETRY_GAP = 1.0
MAX_ATTEMPTS = 2            # 최초 1회 + 재시도 1회

HOOK_TERM_SECONDS = 13      # GNU timeout TERM
HOOK_KILL_AFTER = 1         # 이후 KILL (약 14초)
HOOK_TIMEOUT_FIELD = 15     # Hook 설정의 timeout 필드(초)
PYTHON_BIN = "/usr/bin/python3"
TIMEOUT_BIN = "/usr/bin/timeout"
PY_MIN_VERSION = (3, 10)    # --python 검증 하한. 테스트 스위트가 3.10 이상을 전제한다
PY_CHECK_TIMEOUT = 10.0     # --python 검증 실행 제한(초). install/status에서만 사용

LOG_MAX_BYTES = 1_000_000
LOG_LOCK_TRIES = 5
LOG_LOCK_GAP = 0.02

TOPIC_RE = re.compile(r"[0-9a-f]{32}")
MANAGED_RE = re.compile(r"# agent-notify:([a-z]+):([A-Za-z]+):([a-z_]+)\s*$")
MARKER = "AGENT_NOTIFY_MARKER"

# 화이트리스트: 이 표에 없는 (도구, 이벤트)는 아무것도 전송하지 않는다.
MESSAGES = {
    ("codex", "permission"): "Codex: 권한 승인 필요",
    ("codex", "input"): "Codex: 사용자 입력 필요",
    ("codex", "turn_end"): "Codex: 턴 종료 · 확인 필요",
    ("claude", "permission"): "Claude Code: 권한 승인 필요",
    ("claude", "input"): "Claude Code: 사용자 입력 필요",
    ("claude", "turn_end"): "Claude Code: 턴 종료 · 확인 필요",
    ("claude", "error"): "Claude Code: 오류 발생 · 확인 필요",
}

# (Hook 이벤트, matcher 또는 None, 알림 이벤트)
HOOKS = {
    "codex": [
        ("PermissionRequest", None, "permission"),
        ("Stop", None, "turn_end"),
        # 발생 여부 미확정(실측용). 감지되지 않으면 이 줄을 지우고 재설치한다.
        ("PreToolUse", "request_user_input", "input"),
    ],
    "claude": [
        ("Notification", "permission_prompt", "permission"),
        ("Notification", "elicitation_dialog|elicitation_url_dialog", "input"),
        # Notification과 중복되면 실측 후 이 줄을 지우고 재설치한다.
        ("PreToolUse", "AskUserQuestion", "input"),
        ("Stop", None, "turn_end"),
        ("StopFailure", None, "error"),
    ],
}

POST_HEADERS = {
    "Priority": "3",
    "Title": "agent-notify",
    "Content-Type": "text/plain; charset=utf-8",
    "User-Agent": "agent-notify",
}


class ConfigError(Exception):
    """설정 오류. 메시지에는 고정된 코드만 담는다(Topic 금지)."""


class InstallError(Exception):
    """설치·제거 중단 사유(사용자에게 그대로 보여줄 수 있는 메시지)."""


# ---------------------------------------------------------------- 경로

def make_paths(home=None):
    home = home or os.path.expanduser("~")
    codex_home = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
    claude_dir = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(home, ".claude")
    return {
        "script": os.path.join(home, ".local", "bin", "agent_notify.py"),
        "config_dir": os.path.join(home, ".config", "agent-notify"),
        "state_dir": os.path.join(home, ".local", "state", "agent-notify"),
        "codex": os.path.join(codex_home, "hooks.json"),
        "claude": os.path.join(claude_dir, "settings.json"),
        "python": PYTHON_BIN,
        "timeout": TIMEOUT_BIN,
    }


def check_not_windows_mount(path):
    real = os.path.realpath(path)
    if real == "/mnt" or real.startswith("/mnt/"):
        raise ConfigError("windows_mount")


# ---------------------------------------------------------------- Topic / 설정

def new_topic():
    return secrets.token_hex(16)


def load_topic(config_dir):
    """config.json에서 Topic을 데이터로 읽는다. 실패 시 ConfigError(고정 코드)."""
    check_not_windows_mount(config_dir)
    try:
        dst = os.lstat(config_dir)
    except FileNotFoundError:
        raise ConfigError("no_config")
    except OSError:
        raise ConfigError("bad_config")
    if not os.path.isdir(config_dir) or os.path.islink(config_dir):
        raise ConfigError("bad_config")
    if dst.st_uid != os.geteuid() or dst.st_mode & 0o077:
        raise ConfigError("bad_config_perm")
    path = os.path.join(config_dir, "config.json")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise ConfigError("no_config")
    except OSError:
        raise ConfigError("bad_config")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() \
                or st.st_mode & 0o077 or st.st_size > 4096:
            raise ConfigError("bad_config_perm")
        raw = os.read(fd, 4097)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ConfigError("bad_config")
    topic = data.get("topic") if isinstance(data, dict) else None
    if not isinstance(topic, str) or not TOPIC_RE.fullmatch(topic):
        raise ConfigError("bad_topic")
    return topic


def _atomic_write_new(path, data, mode):
    """같은 디렉터리의 임시 파일에 쓰고 fsync 후 os.replace."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".agent-notify-", suffix=".tmp", dir=d)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(d)


def _fsync_dir(d):
    try:
        fd = os.open(d, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _ensure_private_dir(path):
    os.makedirs(path, mode=0o700, exist_ok=True)
    os.chmod(path, 0o700)


def write_config(config_dir, rotate=False):
    """새 Topic으로 config.json(0600)을 만든다. Topic은 반환하지 않는다."""
    check_not_windows_mount(config_dir)
    path = os.path.join(config_dir, "config.json")
    if os.path.lexists(path) and not rotate:
        raise ConfigError("exists")
    _ensure_private_dir(config_dir)
    body = json.dumps({"version": 1, "topic": new_topic()}, indent=2) + "\n"
    _atomic_write_new(path, body.encode("utf-8"), 0o600)


# ---------------------------------------------------------------- 로그

def write_log(state_dir, record, max_bytes=None):
    """JSONL 한 줄을 안전하게 기록한다. 어떤 실패도 호출자에게 전파하지 않는다."""
    max_bytes = LOG_MAX_BYTES if max_bytes is None else max_bytes
    lock_fd = None
    try:
        _ensure_private_dir(state_dir)
        lock_fd = os.open(os.path.join(state_dir, "events.lock"),
                          os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        for i in range(LOG_LOCK_TRIES):
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES):
                    return False
                if i == LOG_LOCK_TRIES - 1:
                    return False        # 잠금 실패: 이번 기록만 생략
                time.sleep(LOG_LOCK_GAP)
        line = (json.dumps(record, separators=(",", ":")) + "\n").encode("ascii")
        log = os.path.join(state_dir, "events.jsonl")
        try:
            size = os.stat(log).st_size
        except FileNotFoundError:
            size = 0
        if size and size + len(line) > max_bytes:
            os.replace(log, log + ".1")
        fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, line)          # 레코드 1개 = write 1회
        finally:
            os.close(fd)
        return True
    except Exception:
        return False
    finally:
        if lock_fd is not None:
            try:
                os.close(lock_fd)       # 닫으면 flock도 해제된다
            except OSError:
                pass


def log_record(source, event, result, elapsed_ms, attempts=0, http_status=None, error=None):
    rec = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "event": event,
        "result": result,
        "http_status": http_status,
        "attempts": attempts,
        "elapsed_ms": elapsed_ms,
    }
    if error:
        rec["error"] = error
    return rec


# ---------------------------------------------------------------- HTTP 전송

def make_tls_context():
    # create_default_context()는 SSLKEYLOGFILE을 읽어 파일을 즉시 열므로, 생성 동안만 변수를 숨긴다.
    saved = os.environ.pop("SSLKEYLOGFILE", None)
    try:
        ctx = ssl.create_default_context()  # 인증서·호스트명 검증 유지
    finally:
        if saved is not None:
            os.environ["SSLKEYLOGFILE"] = saved
    ctx.keylog_filename = None              # 키 로깅 비활성(이중 방어)
    return ctx


def deliver(topic, body, host=NTFY_HOST, port=NTFY_PORT, context=None,
            timeout=SOCKET_TIMEOUT, retry_gap=RETRY_GAP, retry_budget=RETRY_BUDGET):
    """ntfy에 HTTPS POST. 반환: {ok, status, attempts, error}. 예외를 던지지 않는다.

    성공(2xx)은 "서버가 받았다"는 뜻일 뿐 스마트폰 수신을 뜻하지 않는다.
    http.client는 환경변수 프록시를 쓰지 않고 리다이렉트도 따르지 않는다.
    """
    if not isinstance(topic, str) or not TOPIC_RE.fullmatch(topic):
        return {"ok": False, "status": None, "attempts": 0, "error": "bad_topic"}
    ctx = context if context is not None else make_tls_context()
    start = time.monotonic()
    attempts = 0
    while True:
        attempts += 1
        status = None
        retryable = False
        error = None
        conn = None
        try:
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
            conn.request("POST", "/" + topic, body=body, headers=POST_HEADERS)
            status = conn.getresponse().status     # 응답 본문은 읽지 않는다
        except ssl.SSLCertVerificationError:
            error = "tls_verify"
        except (OSError, http.client.HTTPException):
            error, retryable = "network", True
        except Exception:
            error = "internal"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        if status is not None:
            if 200 <= status < 300:
                return {"ok": True, "status": status, "attempts": attempts, "error": None}
            if 500 <= status < 600:
                error, retryable = "http_5xx", True
            elif 400 <= status < 500:
                error = "http_4xx"
            elif 300 <= status < 400:
                error = "http_3xx"
            else:
                error = "http_other"
        if retryable and attempts < MAX_ATTEMPTS and time.monotonic() - start < retry_budget:
            time.sleep(retry_gap)
            continue
        return {"ok": False, "status": status, "attempts": attempts, "error": error}


# ---------------------------------------------------------------- send

def start_watchdog(seconds):
    """seconds 후 프로세스를 조용히 종료(exit 0)하는 감시 스레드."""
    def _expire():
        time.sleep(seconds)
        os._exit(0)
    threading.Thread(target=_expire, name="watchdog", daemon=True).start()


def silence_stdio():
    """stdin/stdout/stderr를 /dev/null로 돌린다(Hook 출력 계약)."""
    fd = os.open(os.devnull, os.O_RDWR)
    for target in (0, 1, 2):
        os.dup2(fd, target)
    if fd > 2:
        os.close(fd)


def run_send(tool, event, paths=None):
    """고정 메시지 하나를 전송하고 로그를 남긴다. 허용되지 않은 조합은 아무 일도 하지 않는다."""
    message = MESSAGES.get((tool, event))
    if message is None:
        return None
    paths = paths or make_paths()
    start = time.monotonic()
    try:
        topic = load_topic(paths["config_dir"])
    except ConfigError as e:
        res = {"ok": False, "status": None, "attempts": 0, "error": str(e) or "bad_config"}
    else:
        res = deliver(topic, message.encode("utf-8"))
    elapsed = int((time.monotonic() - start) * 1000)
    write_log(paths["state_dir"], log_record(
        tool, event, "ok" if res["ok"] else "fail", elapsed,
        res["attempts"], res["status"], res["error"]))
    return res


def cmd_send(argv):
    """Hook 진입점. 무슨 일이 있어도 0을 반환한다."""
    try:
        if len(argv) == 2:
            run_send(argv[0], argv[1])
    except BaseException:
        pass
    return 0


# ---------------------------------------------------------------- 설치: 명령 문자열

def _check_abs(path):
    if not os.path.isabs(path) or any(c in path for c in "\n\r\0"):
        raise InstallError("경로가 올바른 절대 경로가 아닙니다.")
    return path


def build_hook_command(script, tool, hook_event, event, python=PYTHON_BIN, timeout_bin=TIMEOUT_BIN,
                       term=HOOK_TERM_SECONDS, kill_after=HOOK_KILL_AFTER):
    """Fail-open 래퍼 명령. 고정 인자만 사용하며 Topic은 포함하지 않는다."""
    for p in (script, python, timeout_bin):
        _check_abs(p)
    q = shlex.quote
    return (f"( {q(timeout_bin)} -k {kill_after} {term} {q(python)} -I {q(script)} "
            f"send {tool} {event} </dev/null || : ; exit 0 ) >/dev/null 2>&1 "
            f"# agent-notify:{tool}:{hook_event}:{event}")


def hook_python(command, timeout_bin=TIMEOUT_BIN):
    """우리 래퍼 형식의 Hook 명령에서 Python 절대 경로를 꺼낸다. 판별할 수 없으면 None.

    스크립트 경로는 비교하지 않는다(설치 경로가 바뀐 Hook에서도 인터프리터를 알아내기 위해).
    """
    sentinel = "/AGENT_NOTIFY_PYTHON"
    pre = build_hook_command("/s", "t", "E", "e", sentinel, timeout_bin).partition(sentinel)[0]
    if not isinstance(command, str) or not command.startswith(pre):
        return None
    try:
        parts = shlex.split(command[len(pre):])
    except ValueError:
        return None
    if len(parts) < 2 or parts[1] != "-I" or not os.path.isabs(parts[0]):
        return None
    return parts[0]


def check_python(path, timeout=PY_CHECK_TIMEOUT, min_version=PY_MIN_VERSION):
    """인터프리터를 -I로 한 번 실행해 사용 가능 여부를 확인한다. 반환: (ok, 정보 또는 고정 코드)."""
    import signal
    import subprocess
    if not isinstance(path, str) or not os.path.isabs(path) or any(c in path for c in "\n\r\0"):
        return False, "not_absolute"
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        return False, "not_executable"
    code = ("import errno, fcntl, http.client, json, os, re, secrets, shlex, socket, ssl, stat, sys, "
            "tempfile, threading, time, datetime\n"
            "c = ssl.create_default_context()\n"
            "assert c.verify_mode == ssl.CERT_REQUIRED and c.check_hostname\n"
            "print('%d.%d.%d|%s' % (sys.version_info[:3] + (ssl.OPENSSL_VERSION,)))\n")
    try:
        p = subprocess.Popen([path, "-I", "-c", code], stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/",
                             start_new_session=True)
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "launch_failed"
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)      # 자손까지 정리
        except OSError:
            pass
        p.communicate()
        return False, "timeout"
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)\|([^\n]{1,200})\n?", out.decode("utf-8", "replace"))
    if p.returncode != 0 or not m:
        return False, "check_failed"
    version = tuple(int(x) for x in m.groups()[:3])
    if version[:2] < tuple(min_version):
        return False, "too_old:%d.%d.%d" % version
    return True, "%d.%d.%d, %s" % (version + (m.group(4),))


def _managed_pythons(orig, tool, paths):
    """설정 파일 원문(bytes|None)에서 해당 도구의 우리 Hook이 쓰는 Python 경로 집합과
    Python을 판별할 수 없는 우리 Hook의 개수를 돌려준다."""
    found, unknown = set(), 0
    try:
        doc = json.loads(orig.decode("utf-8")) if orig is not None else {}
    except (UnicodeDecodeError, ValueError):
        return found, unknown
    hooks = doc.get("hooks") if isinstance(doc, dict) else None
    for groups in (hooks.values() if isinstance(hooks, dict) else ()):
        for g in (groups if isinstance(groups, list) else ()):
            hs = g.get("hooks") if isinstance(g, dict) else None
            for h in (hs if isinstance(hs, list) else ()):
                key = managed_key(h)
                if key and key[0] == tool:
                    py = hook_python(h["command"], paths["timeout"])
                    if py:
                        found.add(py)
                    else:
                        unknown += 1
    return found, unknown


def managed_key(handler):
    """우리가 관리하는 handler면 (tool, hook_event, event), 아니면 None."""
    if isinstance(handler, dict) and isinstance(handler.get("command"), str):
        m = MANAGED_RE.search(handler["command"])
        if m:
            return m.groups()
    return None


def desired_entries(tool, paths):
    out = []
    for hook_event, matcher, event in HOOKS[tool]:
        cmd = build_hook_command(paths["script"], tool, hook_event, event,
                                 paths["python"], paths["timeout"])
        handler = {"type": "command", "command": cmd, "timeout": HOOK_TIMEOUT_FIELD, "async": True}
        out.append(((tool, hook_event, event), hook_event, matcher, handler))
    return out


# ---------------------------------------------------------------- 설치: JSON 병합

def merge_hooks(doc, entries):
    """doc(dict)를 제자리에서 수정한다. entries가 비면 제거. 반환: 요약 dict.

    우리 handler(표식 주석)만 추가/갱신/제거하고 나머지는 건드리지 않는다.
    """
    summary = {"added": 0, "updated": 0, "removed": 0, "unchanged": 0}
    hooks = doc.get("hooks")
    if "hooks" in doc and not isinstance(hooks, dict):
        raise InstallError("'hooks' 값이 객체가 아니어서 변경하지 않고 중단합니다.")
    wanted = {key: (ev, matcher, handler) for key, ev, matcher, handler in entries}
    found = set()
    for ev in list((hooks or {}).keys()):
        groups = hooks[ev]
        if not isinstance(groups, list):
            continue
        emptied_by_us = False
        for g in list(groups):
            hs = g.get("hooks") if isinstance(g, dict) else None
            if not isinstance(hs, list):
                continue
            touched = False
            for h in list(hs):
                key = managed_key(h)
                if key is None:
                    continue
                want = wanted.get(key)
                if want and key not in found and want[0] == ev and want[1] == g.get("matcher"):
                    found.add(key)
                    if h == want[2]:
                        summary["unchanged"] += 1
                    else:
                        hs[hs.index(h)] = want[2]
                        summary["updated"] += 1
                else:
                    hs.remove(h)
                    summary["removed"] += 1
                    touched = True
            if touched and not hs:
                groups.remove(g)
                emptied_by_us = True
        if emptied_by_us and not groups:
            del hooks[ev]
    for key, ev, matcher, handler in entries:
        if key in found:
            continue
        if not isinstance(doc.get("hooks"), dict):
            doc["hooks"] = {}
        groups = doc["hooks"].setdefault(ev, [])
        if not isinstance(groups, list):
            raise InstallError(f"hooks.{ev} 값이 배열이 아니어서 변경하지 않고 중단합니다.")
        group = {"hooks": [handler]}
        if matcher is not None:
            group = {"matcher": matcher, "hooks": [handler]}
        groups.append(group)
        summary["added"] += 1
    if not entries and "hooks" in doc and doc["hooks"] == {} and summary["removed"]:
        del doc["hooks"]
    return summary


def _detect_indent(text):
    m = re.search(r"\n([ \t]+)\S", text)
    return m.group(1) if m else "  "


def plan_edit(path, entries):
    """파일을 읽어 (실제경로, 원본 bytes|None, 새 bytes|None, 요약)을 계산한다. 쓰지 않는다."""
    real = os.path.realpath(path)
    try:
        with open(real, "rb") as f:
            orig = f.read()
    except FileNotFoundError:
        orig = None
    except OSError as e:
        raise InstallError(f"{path} 를 읽을 수 없습니다: {e.strerror}")
    if orig is None:
        if not entries:
            return real, None, None, {"added": 0, "updated": 0, "removed": 0, "unchanged": 0}
        doc, text, indent = {}, "", "  "
    else:
        try:
            text = orig.decode("utf-8")
            doc = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            raise InstallError(f"{path} 가 올바른 JSON이 아닙니다. 파일을 변경하지 않고 중단합니다.")
        if not isinstance(doc, dict):
            raise InstallError(f"{path} 의 최상위 값이 객체가 아닙니다. 변경하지 않고 중단합니다.")
        indent = _detect_indent(text)
    before = json.loads(json.dumps(doc))
    summary = merge_hooks(doc, entries)
    if orig is not None and doc == before:
        return real, orig, orig, summary
    new_text = json.dumps(doc, indent=indent, ensure_ascii=False)
    if orig is None or text.endswith("\n"):
        new_text += "\n"
    return real, orig, new_text.encode("utf-8"), summary


def _read_or_none(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except FileNotFoundError:
        return None


def replace_checked(path, expected, data):
    """현재 내용이 expected와 같을 때만 data로 원자 교체한다. data=None이면 삭제."""
    if _read_or_none(path) != expected:
        raise InstallError(f"{path} 가 작업 중 다른 곳에서 변경되었습니다. 덮어쓰지 않고 중단합니다.")
    if data is None:
        os.unlink(path)
        _fsync_dir(os.path.dirname(path))
        return
    try:
        mode = os.stat(path).st_mode & 0o777
    except FileNotFoundError:
        mode = 0o600
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    _atomic_write_new(path, data, mode)


def make_backup(state_dir, label, data):
    d = os.path.join(state_dir, "backups")
    _ensure_private_dir(state_dir)
    _ensure_private_dir(d)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for n in range(100):
        name = os.path.join(d, f"{label}-{stamp}{'' if n == 0 else '-' + str(n)}.bak")
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            continue
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        return name
    raise InstallError("백업 파일을 만들 수 없습니다.")


def commit_edits(edits, state_dir):
    """edits: [(label, path, orig, new)]. 일부 실패 시 먼저 적용한 파일을 되돌린다."""
    applied = []
    backups = []
    try:
        for label, path, orig, new in edits:
            if orig == new:
                continue
            if orig is not None:
                backups.append(make_backup(state_dir, label, orig))
            replace_checked(path, orig, new)
            applied.append((path, orig, new))
    except BaseException:
        for path, orig, new in reversed(applied):
            try:
                replace_checked(path, new, orig)
            except Exception:
                print(f"경고: {path} 를 자동 복구하지 못했습니다(다른 변경 감지). 백업에서 수동 복구하세요.",
                      file=sys.stderr)
        raise
    return backups


# ---------------------------------------------------------------- install / uninstall / status

def _tools(only):
    return [only] if only else ["codex", "claude"]


def _is_ours(path):
    data = _read_or_none(path)
    return data is not None and MARKER.encode() in data


def install(paths, only=None, dry_run=False, out=print, python_explicit=False):
    """python_explicit: paths["python"]을 사용자가 --python으로 지정했는지 여부."""
    if python_explicit:
        ok, info = check_python(paths["python"])
        if not ok:
            raise InstallError(f"--python 인터프리터를 사용할 수 없습니다({info}): {paths['python']}")
    for p in (paths["python"], paths["timeout"]):
        if not os.access(p, os.X_OK):
            raise InstallError(f"{p} 를 실행할 수 없습니다.")
    for key in ("script", "config_dir", "state_dir"):
        try:
            check_not_windows_mount(paths[key])
        except ConfigError:
            raise InstallError("Windows 마운트(/mnt/...) 경로에는 설치하지 않습니다.")
    src = os.path.realpath(__file__)
    dst = paths["script"]
    if os.path.lexists(dst) and not _is_ours(dst):
        raise InstallError(f"{dst} 가 이미 존재하며 agent-notify 파일이 아닙니다. 덮어쓰지 않고 중단합니다.")
    plans = []
    for tool in _tools(only):
        real, orig, new, summary = plan_edit(paths[tool], desired_entries(tool, paths))
        found, unknown = _managed_pythons(orig, tool, paths)
        others = sorted(found - {paths["python"]})
        if not python_explicit and others:
            raise InstallError(f"{paths[tool]} 의 기존 Hook이 다른 Python({', '.join(others)})을 사용합니다. "
                               "기본값으로 되돌리지 않고 중단합니다. 사용할 경로를 --python 으로 명시하세요.")
        if not python_explicit and unknown:
            raise InstallError(f"{paths[tool]} 의 기존 agent-notify Hook {unknown}개는 사용하는 Python을 "
                               "확인할 수 없습니다. 기본값으로 바꾸지 않고 중단합니다. 사용할 경로를 "
                               "--python 으로 명시하세요.")
        plans.append((tool, real, orig, new, summary))
        out(f"[{tool}] {paths[tool]}: 추가 {summary['added']} / 갱신 {summary['updated']} / "
            f"제거 {summary['removed']} / 변경없음 {summary['unchanged']}")
    if python_explicit:
        out(f"Python: {paths['python']} (실행 확인 통과: {info})")
    out(f"프로그램: {dst}")
    out(f"설정/Topic: {os.path.join(paths['config_dir'], 'config.json')} "
        f"({'기존 유지' if os.path.exists(os.path.join(paths['config_dir'], 'config.json')) else '새로 생성'})")
    if dry_run:
        out("--dry-run: 아무것도 변경하지 않았습니다.")
        return
    # 1) 프로그램 복사(독립 복사본), 2) Topic 설정, 3) Hook 설정(원자 교체 + 롤백)
    if src != os.path.realpath(dst):
        with open(src, "rb") as f:
            data = f.read()
        if _read_or_none(dst) != data:
            os.makedirs(os.path.dirname(dst), mode=0o755, exist_ok=True)
            _atomic_write_new(dst, data, 0o755)
    try:
        write_config(paths["config_dir"])
    except ConfigError as e:
        if str(e) != "exists":
            raise InstallError("Topic 설정을 만들 수 없습니다.")
    backups = commit_edits([(f"{t}-{os.path.basename(real)}", real, orig, new)
                            for t, real, orig, new, _ in plans], paths["state_dir"])
    for b in backups:
        out(f"백업: {b}")
    out("설치 완료. Codex는 /hooks 에서 새 Hook을 검토·신뢰해야 동작합니다.")


def uninstall(paths, only=None, dry_run=False, purge=False, out=print):
    plans = []
    for tool in _tools(only):
        real, orig, new, summary = plan_edit(paths[tool], [])
        plans.append((tool, real, orig, new, summary))
        out(f"[{tool}] {paths[tool]}: 제거 {summary['removed']}")
    if dry_run:
        out("--dry-run: 아무것도 변경하지 않았습니다.")
        return
    backups = commit_edits([(f"{t}-{os.path.basename(real)}", real, orig, new)
                            for t, real, orig, new, _ in plans], paths["state_dir"])
    for b in backups:
        out(f"백업: {b}")
    if only is None:
        if _is_ours(paths["script"]):
            os.unlink(paths["script"])
            out(f"프로그램 삭제: {paths['script']}")
        if purge:
            for p in (os.path.join(paths["config_dir"], "config.json"),
                      os.path.join(paths["state_dir"], "events.jsonl"),
                      os.path.join(paths["state_dir"], "events.jsonl.1"),
                      os.path.join(paths["state_dir"], "events.lock")):
                try:
                    os.unlink(p)
                except FileNotFoundError:
                    pass
            for d in (paths["config_dir"], paths["state_dir"]):
                try:
                    os.rmdir(d)
                except OSError:
                    pass
            out("설정(Topic)과 로그를 삭제했습니다(backups/ 는 유지).")
    out("제거 완료.")


def status(paths, out=print):
    out(f"프로그램: {paths['script']} ({'설치됨' if _is_ours(paths['script']) else '없음'})")
    try:
        load_topic(paths["config_dir"])
        out(f"Topic 설정: 유효 ({os.path.join(paths['config_dir'], 'config.json')})")
    except ConfigError as e:
        out(f"Topic 설정: 문제 있음 ({e})")
    py_ok, py_info = check_python(paths["python"])
    out(f"Python(비교 기준): {paths['python']} "
        f"({'실행 확인 통과' if py_ok else '실행 확인 실패'}: {py_info})")
    for tool in ("codex", "claude"):
        try:
            _, orig, _, summary = plan_edit(paths[tool], desired_entries(tool, paths))
            n = len(HOOKS[tool])
            ok = summary["unchanged"] == n and not summary["added"] and not summary["updated"] \
                and not summary["removed"]
            out(f"[{tool}] {paths[tool]}: Hook {summary['unchanged']}/{n} 등록됨"
                f"{'' if ok else ' (설치/갱신 필요 또는 오래된 항목 있음)'}")
            found, unknown = _managed_pythons(orig, tool, paths)
            others = sorted(found - {paths["python"]})
            if others:
                out(f"  등록된 Hook의 Python이 비교 기준과 다름: {', '.join(others)} "
                    "(해당 경로를 --python 으로 지정해 다시 확인)")
            if unknown:
                out(f"  Python을 확인할 수 없는 agent-notify Hook: {unknown}개")
        except InstallError as e:
            out(f"[{tool}] 확인 실패: {e}")
    log = os.path.join(paths["state_dir"], "events.jsonl")
    try:
        with open(log, "rb") as f:
            lines = f.read().splitlines()
        out(f"로그: {log} ({len(lines)}줄). 마지막: {lines[-1].decode('ascii', 'replace') if lines else '-'}")
    except OSError:
        out(f"로그: {log} (아직 없음)")


# ---------------------------------------------------------------- CLI

def cmd_test(args, paths):
    if args.temp:
        topic = new_topic()
        print(f"임시 Topic(이번 테스트 전용, 운영 Topic 아님): {topic}")
        if sys.stdin.isatty():
            input("ntfy 앱에서 이 Topic을 구독한 뒤 Enter를 누르세요... ")
    else:
        topic = load_topic(paths["config_dir"])
    body = f"agent-notify 테스트 · {datetime.now().strftime('%H:%M:%S')} · #{args.seq}"
    start = time.monotonic()
    res = deliver(topic, body.encode("utf-8"))
    elapsed = int((time.monotonic() - start) * 1000)
    write_log(paths["state_dir"], log_record("test", "test", "ok" if res["ok"] else "fail", elapsed,
                                             res["attempts"], res["status"], res["error"]))
    if res["ok"]:
        print(f"ntfy.sh 서버가 메시지를 수락했습니다(HTTP {res['status']}). 스마트폰 수신은 별도로 확인하세요.")
        return 0
    print(f"전송 실패: {res['error']} (HTTP {res['status']}, 시도 {res['attempts']}회)")
    return 1


def cli(argv):
    import argparse
    p = argparse.ArgumentParser(prog="agent_notify.py", description="Codex/Claude Code Hook → ntfy 알림")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("send", help="(Hook 전용) send <codex|claude> <event>")
    pi = sub.add_parser("init", help="Topic 생성(이미 있으면 거부)")
    pi.add_argument("--rotate", action="store_true", help="새 Topic으로 교체")
    sub.add_parser("show-topic", help="터미널에서만 Topic 출력")
    pt = sub.add_parser("test", help="테스트 알림 전송")
    pt.add_argument("--temp", action="store_true", help="임시 난수 Topic 사용")
    pt.add_argument("--seq", type=int, default=1, help="지연 측정용 순번")
    for name in ("install", "uninstall"):
        q = sub.add_parser(name)
        q.add_argument("--dry-run", action="store_true")
        q.add_argument("--only", choices=("codex", "claude"))
        if name == "uninstall":
            q.add_argument("--purge", action="store_true", help="Topic 설정과 로그도 삭제")
    ps = sub.add_parser("status", help="설치/설정 상태(비밀 미출력)")
    for q in (sub.choices["install"], ps):
        q.add_argument("--python", metavar="ABS_PATH",
                       help=f"Hook이 사용할 Python 절대 경로(기본 {PYTHON_BIN}, macOS에서는 지정 필요)")
    args = p.parse_args(argv)
    paths = make_paths()
    explicit = getattr(args, "python", None) is not None
    if explicit:
        paths["python"] = args.python
    if args.cmd == "install" and not explicit and sys.platform == "darwin":
        print(f"중단: macOS에서는 {PYTHON_BIN} 를 지원하지 않습니다. 유지보수되는 Python의 절대 경로를 "
              "--python 으로 지정하세요.", file=sys.stderr)
        return 1
    try:
        if args.cmd == "init":
            write_config(paths["config_dir"], rotate=args.rotate)
            print("Topic을 생성했습니다. 확인: 터미널에서 `show-topic` 실행. "
                  + ("앱의 이전 구독을 삭제하고 새 Topic을 구독하세요." if args.rotate else ""))
        elif args.cmd == "show-topic":
            if not (sys.stdout.isatty() and sys.stdin.isatty()):
                print("터미널(TTY)에서 직접 실행해야 합니다. 출력이 캡처되는 환경에서는 거부합니다.", file=sys.stderr)
                return 1
            print(load_topic(paths["config_dir"]))
        elif args.cmd == "test":
            return cmd_test(args, paths)
        elif args.cmd == "install":
            install(paths, args.only, args.dry_run, python_explicit=explicit)
        elif args.cmd == "uninstall":
            uninstall(paths, args.only, args.dry_run, args.purge)
        elif args.cmd == "status":
            status(paths)
        elif args.cmd == "send":
            return 0
    except ConfigError as e:
        msg = {"exists": "이미 Topic이 있습니다. 교체하려면 `init --rotate`.",
               "no_config": "설정이 없습니다. `init` 또는 `install`을 먼저 실행하세요."}.get(
            str(e), f"설정 오류: {e}")
        print(msg, file=sys.stderr)
        return 1
    except InstallError as e:
        print(f"중단: {e}", file=sys.stderr)
        return 1
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["send"]:
        return cmd_send(argv[1:])
    return cli(argv)


if __name__ == "__main__":
    if sys.argv[1:2] == ["send"]:
        start_watchdog(WATCHDOG_SECONDS)    # 가능한 한 가장 먼저
        try:
            silence_stdio()
        except Exception:
            pass
    sys.exit(main())
