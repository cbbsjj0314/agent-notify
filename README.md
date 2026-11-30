# agent-notify

Codex CLI / Claude Code가 **사용자 입력을 기다리거나 응답 턴을 끝내면 스마트폰(ntfy 앱)으로 알림**을 보내는 개인용 CLI 유틸리티입니다.
에이전트에게 작업을 맡기고 자리를 비웠을 때, 사용자의 확인이 필요한 순간만 알려 주는 **단방향 신호**입니다. 알림에서 AI에게 응답·승인할 수는 없습니다.

> 전달이 보장되는 안전 경보 시스템이 아닙니다. 지연·누락·중복이 있을 수 있습니다([한계](#한계와-알려진-위험)).

## 프로젝트 상태

**초기 버전**입니다.

- **검증된 범위**: 실제 설치, Hook 등록 확인, ntfy.sh 실제 서버 전송, Android 스마트폰 알림 수신 확인
- **미검증 범위**: 실제 AI 이벤트별 Hook 실행, Codex `request_user_input`, Claude Code `AskUserQuestion` 알림 중복 여부, Claude Code `ExitPlanMode` 감지 여부, Doze 상태에서의 알림 수신, 배터리 영향

Hook 등록을 확인했다는 것이 Hook 신뢰 처리 완료나 실제 이벤트에서의 실행을 뜻하지는 않습니다. 자세한 내용은 [검증 문서](docs/verification.md)를 참고하세요.

## 데이터 흐름

```text
Codex CLI ──────┐
                ├─ 사용자 전역 Hook ─ sh 래퍼 ─ GNU timeout ─ /usr/bin/python3 -I agent_notify.py send <도구> <이벤트>
Claude Code ────┘                                                │ HTTPS POST (고정 문자열만)
                                                                 ▼
                                                    ntfy.sh ─ FCM ─ Android ntfy 앱
```

- 프로그램은 Hook이 발생할 때만 실행되고 바로 종료됩니다(상시 프로세스 없음).
- 서버로 가는 것은 `Codex: 권한 승인 필요` 같은 **고정 문자열**뿐입니다. Hook 입력(stdin)은 읽지도 않습니다.
- HTTP 2xx는 "ntfy.sh 서버가 받았다"는 뜻일 뿐, **스마트폰 수신을 의미하지 않습니다.**

## 요구 사항

### 필수 요구 사항

- Linux 또는 WSL
- `/usr/bin/python3` (표준 라이브러리만 사용, pyenv 등 불필요)
- GNU coreutils의 `/usr/bin/timeout` (`-k` 지원)
- POSIX 계열 셸
- ntfy 메시지를 수신할 수 있는 클라이언트

### 권장 수신 환경

- Google Play 버전 Android ntfy 앱과 `ntfy.sh`의 조합

이 문서의 배터리 효율 우선 기본 정책은 해당 조합의 FCM 기반 수신 방식을 전제로 합니다.

### 테스트한 환경

| 항목 | 값 |
|---|---|
| OS | WSL2 Ubuntu 24.04 |
| Python | 3.12.3 |
| GNU coreutils | 9.4 |
| Codex CLI | 0.172.0 (`hooks` 기능 stable/기본 켜짐) |
| Claude Code | 2.1.332 |

그 밖의 플랫폼과 버전은 검증하지 않았습니다. 최소 지원 버전은 정하지 않았습니다.

## 파일 위치

| 용도 | 경로 |
|---|---|
| 소스 저장소 | 저장소를 clone한 경로 (`agent_notify.py`, `tests/`, `docs/`) |
| 운영 프로그램(독립 복사본) | `~/.local/bin/agent_notify.py` |
| Topic 설정 (700 / 600) | `~/.config/agent-notify/config.json` |
| 로그 | `~/.local/state/agent-notify/events.jsonl` (+ `.1`, `events.lock`) |
| 설정 백업 (700 / 600) | `~/.local/state/agent-notify/backups/` |
| Codex 전역 Hook | `$CODEX_HOME/hooks.json` (기본 `~/.codex/hooks.json`) |
| Claude Code 전역 설정 | `$CLAUDE_CONFIG_DIR/settings.json` (기본 `~/.claude/settings.json`) |

운영 파일은 심볼릭 링크가 아니라 **복사본**이므로 저장소를 옮기거나 고쳐도 기존 알림에 즉시 영향이 없습니다. `/mnt/c` 등 Windows 마운트 경로에는 설치하지 않습니다.

## 설치

> 설치는 사용자의 **전역 설정을 변경**합니다. 실행 중인 Claude Code 세션에도 즉시 적용될 수 있습니다(설정 파일 감시). 설치·제거하는 동안 다른 세션에서 같은 설정 파일을 수정하지 마세요.

```sh
# 저장소를 clone한 디렉터리에서 실행
/usr/bin/python3 agent_notify.py install --dry-run   # 변경 내용 미리 보기(아무것도 쓰지 않음)
/usr/bin/python3 agent_notify.py install             # 실제 설치
/usr/bin/python3 agent_notify.py status              # 설치 상태 확인(비밀 미출력)
```

`install`이 하는 일: ① 프로그램을 `~/.local/bin`에 복사 ② Topic이 없으면 생성(화면에 출력하지 않음) ③ Codex/Claude 설정에 Hook 병합. 기존 설정이 있으면 `backups/`에 먼저 백업합니다. 한쪽만 설치하려면 `--only codex|claude`.

설치 직후 필요한 일:

1. **Codex**: Codex를 실행해 `/hooks`에서 새 Hook 3개를 검토하고 **신뢰(trust)** 합니다. 신뢰 전에는 실행되지 않습니다.
2. **Claude Code**: 해당 폴더의 workspace trust를 수락한 상태여야 합니다(수락 전에는 `~/.claude/settings.json`의 Hook도 실행되지 않음). `/hooks`(읽기 전용)로 등록 여부를 볼 수 있습니다.

### Topic 생성·확인·교체 (사용자 터미널에서)

Topic은 `secrets.token_hex(16)`으로 만든 32자리 16진수이며, 이것이 사실상 비밀번호입니다. **AI 에이전트 대화에 출력하지 마세요.**

```sh
/usr/bin/python3 ~/.local/bin/agent_notify.py show-topic    # 직접 연 터미널(TTY)에서만 출력. 출력이 캡처되는 환경에서는 거부
/usr/bin/python3 ~/.local/bin/agent_notify.py init --rotate # 유출 의심 시 새 Topic으로 교체
```

교체 후에는 앱에서 **이전 구독을 삭제**하고 새 Topic을 구독합니다. Hook 설정에는 Topic이 없으므로 재설치·재신뢰가 필요 없습니다.

### ntfy 앱 구독

1. ntfy 앱 → 우측 아래 **+** → Topic name에 `show-topic` 출력값 입력, 서버는 기본값 `ntfy.sh` → Subscribe.
2. 임시 Topic으로 먼저 점검하려면: `/usr/bin/python3 ~/.local/bin/agent_notify.py test --temp` (임시 난수 Topic을 출력하고, 구독 후 Enter를 누르면 전송). 운영 Topic으로 전송 테스트: `... test`.

### Samsung One UI 기기

배터리 효율 우선 기본 정책입니다. **처음에는 아래 "하지 않을 것"을 적용하지 마세요.**

- ntfy 앱: Google Play 버전(FCM 사용)이며, 구독의 **Instant delivery는 OFF**로 둡니다(켜져 있다면 끕니다. 이 옵션은 FCM 대신 상시 연결을 쓰므로 배터리를 더 씁니다). 모든 메시지는 Priority 3(기본)입니다.
- ntfy 앱 설정에서 첨부파일 **자동 다운로드를 끕니다**(해당 항목이 보이는 경우). 이 프로그램은 첨부파일을 보내지 않습니다.
- 모든 Android 환경에서 ntfy 앱의 알림이 허용되어 있는지 확인합니다(설정 → 앱 → ntfy → 알림). Android 13 이상에서는 알림 권한이 필요합니다.
- Samsung 절전 확인: 설정 → 배터리 및 디바이스 케어 → 배터리 → 백그라운드 사용 제한 → **절전 앱 / 심층 절전 앱 목록에 ntfy가 들어 있지 않은지** 확인합니다. "사용하지 않는 앱 절전"이 켜져 있어도 ntfy를 의도적으로 목록에 넣지 않습니다. (메뉴 이름은 기기 표시와 약간 다를 수 있습니다.)
- 하지 않을 것(문제가 생기기 전까지): 배터리 최적화 예외, Instant delivery 켜기, 높은 우선순위.

## 제거·업데이트·복구

```sh
/usr/bin/python3 ~/.local/bin/agent_notify.py uninstall --dry-run
/usr/bin/python3 ~/.local/bin/agent_notify.py uninstall            # 우리 Hook과 ~/.local/bin 복사본만 제거(Topic·로그 유지)
/usr/bin/python3 ~/.local/bin/agent_notify.py uninstall --purge    # Topic 설정과 로그까지 삭제(backups/ 는 유지)
```

- **업데이트**: 저장소의 코드를 고친 뒤 `/usr/bin/python3 agent_notify.py install`을 다시 실행하면 복사본과 Hook이 갱신됩니다(반복 실행해도 중복 등록되지 않음). Hook 목록을 바꾸고 싶으면 `agent_notify.py`의 `HOOKS` 표를 고쳐 재설치합니다. 표에서 빠진 옛 항목은 자동 제거됩니다.
- **우리 항목 식별**: Hook 명령 끝의 `# agent-notify:<도구>:<Hook>:<이벤트>` 주석입니다. 이 표식이 있는 항목만 추가·갱신·제거하며 다른 Hook·권한·설정은 건드리지 않습니다. 제거는 설치 후 사용자가 추가한 설정도 보존합니다.
- **복구**: 변경 전 원본은 `~/.local/state/agent-notify/backups/<도구>-<파일명>-<시각>.bak`에 있습니다. 복원: `cp -p <백업> ~/.claude/settings.json`. 설치 도중 일부만 실패하면 먼저 바꾼 Hook 설정 파일을 자동으로 되돌립니다(되돌릴 수 없으면 경고 후 백업으로 수동 복구). 롤백 대상은 Hook 설정 파일뿐이므로, 이미 교체한 운영 스크립트와 새로 생성한 Topic 파일은 남을 수 있습니다.
- 설정 JSON을 파싱할 수 없거나 `hooks` 구조가 예상과 다르면 **아무것도 바꾸지 않고 중단**합니다. 교체 직전에 원본이 바뀐 것이 확인되면 덮어쓰지 않고 중단합니다. 다만 원본 확인과 실제 교체(`os.replace`) 사이에 임시 파일을 작성하는 구간이 있으므로 동시 수정에 대한 완전한 보호는 아닙니다.
- 백업에는 설정 원문이 들어 있으므로 외부에 공유하지 마세요.

## Hook 매핑과 감지 한계

모든 Hook은 `async: true`, `timeout: 15`(초)입니다. 명령 구조는 다음과 같습니다(경로는 설치 시 절대 경로로 인용 처리).

```sh
( /usr/bin/timeout -k 1 13 /usr/bin/python3 -I '/home/…/.local/bin/agent_notify.py' send codex turn_end </dev/null || : ; exit 0 ) >/dev/null 2>&1 # agent-notify:codex:Stop:turn_end
```

### Claude Code (`settings.json`)

| Hook (matcher) | 알림 |
|---|---|
| `Notification` (`permission_prompt`) | Claude Code: 권한 승인 필요 |
| `Notification` (`elicitation_dialog\|elicitation_url_dialog`) | Claude Code: 사용자 입력 필요 |
| `PreToolUse` (`AskUserQuestion`) | Claude Code: 사용자 입력 필요 |
| `Stop` | Claude Code: 턴 종료 · 확인 필요 |
| `StopFailure` | Claude Code: 오류 발생 · 확인 필요 |

`PermissionRequest`, `idle_prompt`, `ExitPlanMode` 전용 Hook은 등록하지 않습니다. `StopFailure`는 API 오류 등으로 턴이 끝난 경우만 해당하며 개별 명령·테스트 실패는 알리지 않습니다.

### Codex CLI (`hooks.json`)

| Hook | 알림 |
|---|---|
| `PermissionRequest` | Codex: 권한 승인 필요 |
| `Stop` | Codex: 턴 종료 · 확인 필요 |
| `PreToolUse` (`request_user_input`) | Codex: 사용자 입력 필요 (발생 여부 **미확정**, 실측용) |

Codex에는 턴 실패 전용 Hook이 없어 **API 오류 등으로 인한 실패는 감지하지 못합니다.** 구조화된 질문(Plan mode)이 실제로 표시되었는데 알림이 없다면, 질문 미발생이나 로그 유실 가능성을 먼저 배제하세요(실측 방법은 [검증 문서](docs/verification.md)). 반복해서 검증해도 감지되지 않는 경우에만 해당 항목을 `HOOKS` 표에서 지우고 재설치할지 판단합니다. 별도 감시 프로그램은 만들지 않으며, 자리를 비우는 동안은 Codex Plan mode를 피하세요.

### 공통 의미

`Stop`은 **현재 응답 턴의 종료**이지 프로젝트 전체 완료가 아닙니다. 일반 텍스트 질문도 `Stop`으로 간접 감지됩니다. 응답 내용 분석이나 완료 여부 분류는 하지 않습니다.

### 호환성 메모 (Codex 0.172.0 소스 기준, 다른 버전 미확인)

- 별도 셸 설정이 없으면 기본 셸을 `-lc`로 실행합니다. 로그인 셸 초기화의 출력이나 지연은 무출력 계약과 실행 시간에 영향을 줄 수 있으므로 `"$SHELL" -lc true`로 확인하길 권장합니다(출력이 있다고 Hook이 반드시 실패하는 것은 아닙니다).
- Hook은 stdin을 읽지 않아도 됩니다. Codex는 BrokenPipe를 무시하며, stdin 쓰기 시간도 Hook timeout에 포함됩니다.
- `async` 설정이 동기 실행으로 전환되는 예외는 SessionEnd뿐입니다. 이벤트별 실제 비동기 실행 여부는 아직 검증하지 않았습니다.
- 외부 스크립트의 내용만 바꾸면 재신뢰가 필요하지 않고, Hook 정의(명령, matcher, timeout, async)를 바꾸면 재신뢰가 필요합니다.

## 실행 계약 (Fail-open)과 시간 제한

- 정상적인 POSIX 셸 환경에서 래퍼가 종료 코드 0과 무출력(stdout/stderr 비어 있음)을 유지하도록 설계되었습니다. 로그인 셸 초기화 출력, OS 정지·강제 종료는 이 계약의 범위 밖입니다. 승인·거부·차단·추가 작업 지시를 반환하지 않으며 빈 JSON도 출력하지 않습니다. stdin은 `/dev/null`입니다.
- 외부 자식 프로세스를 만들지 않습니다. 현재 작업 디렉터리에 의존하지 않습니다(절대 경로 사용).

| 구분 | 값 | 역할 |
|---|---|---|
| 소켓 타임아웃 | 3초 | 개별 소켓 작업 제한. DNS·전체 요청 시간까지 보장하지는 않음 |
| 최대 전송 시도 | 최초 1회 + 재시도 1회 | 네트워크 오류·HTTP 5xx만 재시도 |
| 내부 감시 스레드(`os._exit(0)`) | 12초 | `send` 시작 직후 가동하는 프로그램 자체의 시간 제한 |
| GNU timeout TERM | 13초 | 프로그램이 끝나지 않을 때 종료를 요청하는 바깥쪽 안전장치(기본 프로세스 그룹 모드) |
| GNU timeout KILL | 약 14초 | TERM 후에도 남은 프로세스를 강제 종료 |
| Hook `timeout` 필드 | 15초 | AI 도구 쪽 설정값 |

13초 이내 종료를 보장하는 것은 아닙니다. Claude Code의 비동기 Hook에는 `timeout` 필드가 적용되지 않을 수 있으므로, 시간 제한은 프로그램 자체의 내부 감시 스레드와 GNU timeout이 담당합니다.

3xx(리다이렉트 미추적)·4xx(429 포함)·잘못된 설정·TLS 인증서 검증 실패는 재시도하지 않습니다. 정상적인 OS 스케줄링을 전제로 한 값이며 OS 정지·강제 종료까지 보장한다는 뜻이 아닙니다. 강제 종료 시 마지막 로그가 유실될 수 있습니다.

## 보안

- **전송 내용**: (도구, 이벤트) 화이트리스트에 대응하는 고정 문자열 + 고정 제목 `agent-notify`. 프롬프트·응답·코드·경로·세션 ID·환경변수·Hook 입력·링크·액션·첨부는 보내지 않습니다.
- **Topic**: 파일(600, 디렉터리 700, Linux 홈)에서 JSON 데이터로만 읽습니다. 환경변수·명령행·Hook 정의·로그·Git·예외 메시지에 넣지 않습니다. 권한이 느슨하거나 심볼릭 링크이거나 `/mnt/...` 아래이면 거부합니다.
- **TLS/HTTP**: `ntfy.sh:443` 고정, `ssl.create_default_context()`(인증서·호스트명 검증), `SSLKEYLOGFILE` 무시, 환경변수 프록시 미사용(`http.client`), 리다이렉트 미추적, 응답 본문 미사용. 기본 메시지 캐싱 유지, FCM 비활성 헤더 없음, 모든 메시지 Priority 3.
- **수용한 한계**: 무료 공개 Topic은 접근 제어가 없습니다. 유출되면 제3자가 알림을 읽거나 가짜 알림을 보내고 기존 알림을 바꾸거나 지울 수 있습니다(데스크톱 제어 권한이 생기는 것은 아님). 유출 의심 시 `init --rotate`, 알림 속 링크·버튼은 쓰지 말고 직접 원격 제어 환경을 열어 확인하세요. 같은 WSL 사용자 권한의 프로세스는 설정 파일을 읽을 수 있습니다.

## 로그와 문제 해결

로그(JSONL, 민감 정보 없음): `ts, source, event, result, http_status, attempts, elapsed_ms` (+ 실패 시 고정 코드 `error`). 1MB 초과 시 `events.jsonl.1`로 1세대만 회전합니다. 잠금 획득에 실패하면 그 기록만 생략됩니다.

```sh
tail -n 20 ~/.local/state/agent-notify/events.jsonl
/usr/bin/python3 ~/.local/bin/agent_notify.py status
```

`error` 값: `no_config`/`bad_config`/`bad_config_perm`/`bad_topic`(설정), `network`, `tls_verify`, `http_3xx`/`http_4xx`/`http_5xx`.

알림이 안 올 때 **이 순서로** 확인합니다.

1. **Hook 실행 여부** — `events.jsonl`에 해당 이벤트 줄이 생겼다면 Hook이 실행되었다는 관찰 근거입니다. 줄이 없다는 사실만으로 Hook이 실행되지 않았다고 단정할 수는 없습니다. 로그 잠금 실패, 로그 쓰기 실패, 강제 종료, TLS 초기화 실패 등의 경우에는 Hook이 실행되어도 기록이 남지 않을 수 있습니다. 줄이 없으면 Codex `/hooks` 신뢰, Claude workspace trust, `status`의 등록 수를 확인합니다.
2. **ntfy.sh 전송 성공** — 줄의 `result`가 `ok`/`http_status` 200인지. 실패면 `error` 확인.
3. **스마트폰 구독·알림 설정** — Topic 철자, 앱 알림 허용.
4. **Samsung 절전/심층 절전 목록** — ntfy가 들어 있으면 제외.
5. 필요하면 **최소한의** 절전 설정 변경(배터리 최적화 예외 등).
6. 지속되면 해당 이벤트만 Priority 4 검토(`POST_HEADERS`).
7. 최후에 Instant delivery 또는 다른 서비스 검토.

우선순위·전송 방식의 자동 전환 기능은 없습니다. 배터리 효율을 우선하는 정책이므로 알림 지연이나 누락이 발생할 수 있으며, 특정 시간 이내의 전달을 보장하지 않습니다. Doze·FCM·네트워크 상태에 따라 더 늦어질 수 있습니다. 배터리 절감량이나 전달 시간은 측정하지 않았으며 보장하지 않습니다.

## 한계와 알려진 위험

Windows/WSL 종료·절전, AI 프로세스 크래시, Hook이 발생하지 않는 오류, Codex 구조화 질문·턴 실패 감지 제한, 턴 종료와 전체 작업 완료 구분 불가, PC 네트워크 장애, 재시도에 의한 드문 중복 알림, 비동기 Hook 실행 중 세션 종료에 의한 유실, Android 절전·FCM 지연/누락, 로그 유실, Topic 유출 가능성, 설정 파일 동시 수정에 대한 불완전한 보호.

사용 시 다음 사항을 확인하거나 주의하세요.

- 기존 Topic 설정은 설치 과정에서 검증하지 않습니다. 설치 후 `status` 명령에서 `Topic 설정: 유효`인지 확인하세요.
- 업데이트가 실패하면 운영 스크립트가 복원되지 않을 수 있습니다. 이 경우 `install`을 다시 실행하세요.
- `HOOKS` 표를 수정할 때 같은 (Hook 이벤트, 알림 이벤트) 조합을 두 행으로 만들지 마세요.
- 설치 중에는 다른 프로그램이 대상 설정 파일을 수정하지 않도록 하세요.
- 로그가 없다는 이유만으로 Hook이 실행되지 않았다고 단정하지 마세요.

## 테스트

```sh
# 저장소를 clone한 디렉터리에서 실행
python3 -m unittest discover -s tests          # 약 1분 (실제 12초/14초 제한을 그대로 재현하는 테스트 2개 포함)
```

- 외부 네트워크를 쓰지 않습니다. 전송은 로컬 TLS 서버(자체 서명 인증서, `openssl` 필요)로, 실행 계약은 서브프로세스와 가짜 네트워크 계층으로 검증합니다. TLS 검증은 테스트에서도 끄지 않고 테스트용 CA만 신뢰시킵니다.
- 설치·제거 테스트는 모두 임시 `HOME`에서만 동작하며 실제 `~/.claude`, `~/.codex`를 읽거나 쓰지 않습니다.
- 파일: `test_transport.py`(전송·보안), `test_exec_contract.py`(fail-open·시간 제한), `test_log.py`(로그), `test_install.py`(설치·제거·Topic).

## 검증 현황

자동화 테스트(Mock·로컬 서버 기반)로 검증한 항목과, 실제 Codex/Claude Code/스마트폰에서 아직 확인하지 못한 항목은 [docs/verification.md](docs/verification.md)에 구분해 두었습니다. 실제 환경 검증 절차(단계별 체크리스트)도 같은 문서에 있습니다.
