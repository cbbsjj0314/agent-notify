# 실제 환경 검증 가이드와 현황

자동화 테스트(Mock/로컬 서버)는 **프로그램의 계약**을 검증합니다. 실제 Codex·Claude Code·스마트폰이 그 계약대로 동작하는지는 아래 절차로 사용자가 확인해야 합니다.

검증은 네 단계를 **구분**합니다. 앞 단계가 통과해도 뒤 단계를 통과한 것이 아닙니다.

1. AI 이벤트 발생 및 Hook 실행 → `events.jsonl`에 줄이 생기면 Hook이 실행되었다는 관찰 근거. 줄이 없다는 사실만으로 Hook 미실행이라고 단정할 수 없음(로그 잠금·쓰기 실패, 강제 종료, TLS 초기화 실패 등에서는 실행되어도 기록되지 않을 수 있음)
2. ntfy.sh 서버 전송 → 그 줄이 `result: ok`, `http_status: 200`
3. 스마트폰 알림 수신 → 휴대폰에 알림이 뜸
4. 사용자의 실제 인지 → 알림을 보고 원격 환경을 열어 확인함

외부 전송 검증에는 **임시 난수 Topic**(`test --temp`)을 먼저 사용하세요.

결과를 기록할 때는 다음 두 경우를 구분합니다.

- 이벤트가 발생할 기회가 없어 **미발생**한 경우(시나리오 조건을 만들지 못함 등)
- 실제 이벤트가 발생했지만 **감지에 실패**한 경우

## 0. 준비

```sh
# 저장소를 clone한 디렉터리에서 실행. PY는 README의 설치 절 참고
PY=/usr/bin/python3                        # Linux/WSL
# PY="$(brew --prefix)/bin/python3"        # macOS: 이 줄의 주석을 풀어 사용(Homebrew 예. 유지보수 중인 Python의 절대 경로)
"$PY" agent_notify.py install --python "$PY" --dry-run
"$PY" agent_notify.py install --python "$PY"
"$PY" ~/.local/bin/agent_notify.py test --temp      # 임시 Topic 출력 → 앱에서 구독 → Enter
tail -n 3 ~/.local/state/agent-notify/events.jsonl
```

로그 한 줄 예: `{"ts":"…","source":"test","event":"test","result":"ok","http_status":200,"attempts":1,"elapsed_ms":420}`

다른 기기의 Topic을 재사용한다면 `install` 전에 [README](../README.md#다른-기기의-기존-topic-재사용-사용자-터미널에서)의 재사용 절차를 먼저 마칩니다.

## 1. Codex

먼저 `/hooks`에서 Hook 3개를 검토·신뢰합니다. 각 시나리오 뒤 `tail -n 5 ~/.local/state/agent-notify/events.jsonl`로 **1단계**를, 폰으로 **3단계**를 확인합니다.

| 시나리오 | 기대 | 확인할 것 |
|---|---|---|
| 권한 승인 요청(승인 필요한 명령 요청) | `codex permission` 1줄 | 승인 화면이 정상적으로 뜨고, 알림 때문에 지연·자동결정이 없는지 |
| 일반 텍스트 질문(답을 되묻도록 요청) | `codex turn_end` | `Stop`으로 간접 감지 |
| Plan mode 구조화된 질문 | `codex input` 1줄이면 감지됨 | 구조화된 질문이 실제로 표시되었는데 줄이 없을 때만 감지 실패로 봅니다. 질문이 발생하지 않았거나(미발생) 로그가 유실되었을 가능성(잠금·쓰기 실패, 강제 종료 등)을 먼저 배제하고, 여러 번 재현해도 감지되지 않을 때 `HOOKS["codex"]`의 `request_user_input` 줄을 지우고 재설치할지 판단 |
| 정상 턴 종료 | `codex turn_end` 1줄 | 중복 여부 |
| API 오류(예: 오프라인 상태 모사 등 안전한 방법) | Hook 없음(미지원이 정상) | 알림이 안 오는 것이 예상 동작 |
| 비동기 실행 | 응답 화면이 알림 때문에 지체되지 않음 | `/hooks`나 로그에서 async 경고 여부. Codex 0.172.0 소스 기준으로 async 설정이 동기 실행으로 전환되는 예외는 SessionEnd뿐이며, 이벤트별 실제 비동기 실행 여부는 미검증. 시간 제한은 내부 감시 스레드 12초 → timeout TERM 13초 → KILL 약 14초 → Hook timeout 설정 15초 순으로 걸림 |
| 신뢰 | 미신뢰 시 Hook이 실행되지 않음 | `/hooks` 상태 |
| 재신뢰 | 스크립트 내용만 변경하면 재신뢰가 필요하지 않고, Hook 정의(명령·matcher·timeout·async)를 변경하면 재신뢰가 필요함 | 변경 후 `/hooks`에서 재신뢰 요구 여부 (Codex 0.172.0 소스 기준) |

## 2. Claude Code

workspace trust를 수락한 폴더에서 시험합니다.

| 시나리오 | 기대 | 확인할 것 |
|---|---|---|
| 승인 요청 | `claude permission` | `Notification(permission_prompt)`는 프롬프트 표시 약 6초 뒤 발생(문서 기준) |
| AskUserQuestion | `claude input` | **같은 질문에 줄이 2개(Notification+PreToolUse)면 중복** → `HOOKS["claude"]`의 `AskUserQuestion` 줄 삭제 후 재설치 |
| ExitPlanMode(Plan 승인) | `claude permission`으로 잡히는지 | 안 잡히면 한계로 기록(별도 PreToolUse는 등록하지 않음) |
| 정상 턴 종료 | `claude turn_end` | 중복 여부 |
| StopFailure(API 오류) | `claude error` | 안전하게 재현 가능한 경우에만 |
| 비동기 실행 | 화면이 지체되지 않음 | async Hook은 `timeout`이 적용되지 않을 수 있어 프로그램 자체의 시간 제한(내부 감시 스레드 12초, timeout TERM 13초 · KILL 약 14초)이 담당 |
| workspace trust | 미수락 폴더에서는 Hook 미실행(문서) | 실제로 확인 |

## 3. 스마트폰

각 항목마다 "보낸 시각 → 알림이 뜬 시각 → 소리/진동 여부"를 메모합니다. 임시 Topic이면 `test --temp --seq N`, 운영 Topic이면 `test --seq N`을 쓰면 메시지에 시각과 순번이 들어가 지연을 읽기 쉽습니다(이 두 값은 테스트 메시지에서만 사용).

- [ ] 화면 켜짐 / 화면 꺼짐
- [ ] 스마트폰을 장시간(예: 1시간 이상) 사용하지 않은 뒤 수신 — 미사용 시간만으로 Doze 진입을 단정할 수 없으므로 "장시간 미사용 후"로 기록
- [ ] Wi-Fi / LTE
- [ ] 폰을 비행기 모드로 잠시 두었다가 해제 후 재연결 — 캐시된 메시지 수신 여부
- [ ] 원격 접속을 끊은 상태에서 Hook 발생 → 폰 수신
- [ ] Samsung 절전 기본 설정 유지 상태(ntfy를 절전 앱 목록에 넣지 않음)에서의 지연·누락·중복
- [ ] 며칠간 사용하며 설정 → 배터리 → 앱별 사용량 비교(배터리 절감량은 직접 측정해야 알 수 있음)

## 검증 현황

### 자동화 테스트

`"$PY" -m unittest discover -s tests`(Mock·로컬 서버·서브프로세스 기반) 실행 결과:

| 환경 | 결과 |
|---|---|
| WSL2 Ubuntu 24.04, `/usr/bin/python3` 3.12.3, GNU coreutils 9.4 | 현재 코드에서 통과(테스트 93개) |
| macOS 27.2.1 (arm64), Homebrew Python 3.14.7, 내장 `/usr/bin/timeout` | 현재 코드에서 통과(테스트 93개) |

macOS의 `/usr/bin/python3`(3.9)는 지원 대상이 아니며 이 스위트의 실행 환경으로 쓰지 않습니다.

검증 내용:

- 고정 문자열 7종, 허용되지 않은 조합은 요청·로그 없음
- Hook stdin의 민감 문자열이 전송·로그에 없음, stdin을 기다리지 않음
- 2xx 성공, 5xx 1회 재시도, 네트워크 오류 최대 2회, 3xx/4xx/429 재시도 없음·리다이렉트 미추적
- TLS 인증서 검증 실패 시 재시도 없음, 환경변수 프록시 미사용, `SSLKEYLOGFILE` 미기록
- 잘못된 Topic·설정 누락·느슨한 권한·심볼릭 링크 → 요청 없음
- 응답 없음 → 소켓 타임아웃 후 종료, DNS 멈춤 → 실제 운영 값 12초 감시 스레드로 종료(별도 프로세스, 종료 코드 0, 출력 없음)
- 래퍼: Python 없음/크래시/문법 오류/timeout 없음/종료 코드 1·2·124·137 등에서도 sh·bash·zsh 모두 출력 없이 0, TERM을 무시하는 프로세스도 운영 값(13초+1초)에서 정리(Linux GNU timeout, macOS 내장 timeout)
- 로그: 필드, 권한, 잠금 실패 시 생략, 쓰기 실패 무시, 8프로세스 동시 기록 무손상, 1MB 회전(테스트에서는 작은 상한)
- 설치·제거: 신규 생성, 기존 Hook·권한 정책·키 순서 보존, 반복 설치/제거 멱등, 파싱 오류 시 무변경, 원본 파일 변경 감지, Hook 설정 파일의 부분 실패 롤백, 설치 후 사용자 변경 보존, 백업 권한·내용
- Hook 정의: 기본 경로의 Hook 정의(명령·matcher·timeout·async)가 기준 revision `7a724a6`과 바이트 단위로 같음
- `--python`
  - 다음 경우 파일을 바꾸지 않고 중단: 상대 경로, 실행 불가, 실행 실패, 검증 실패, 버전 하한 미만, 시간 초과(자손 프로세스 정리 포함)
  - macOS에서 `--python` 없는 설치를 거부
  - 지정한 경로로 설치하고 확인
  - 기존 Hook이 다른 Python을 쓰거나 Hook의 Python을 확인할 수 없으면 `--python` 없는 재설치를 거부
  - `status`에서 인터프리터 실행 가능 여부와 Hook 일치 여부를 구분

### 실제 운영 검증

#### macOS

환경: macOS 27.2.1 (arm64), Homebrew Python 3.14.7 (OpenSSL 3.6.4), 내장 `/usr/bin/timeout`, Codex CLI 0.175.0, Claude Code 2.1.312.

**검증된 범위**

- 다른 기기의 기존 Topic 재사용 절차로 설정 생성(`status`에서 `Topic 설정: 유효`)
- `install --python`의 인터프리터 확인, `--dry-run`, 실제 설치(기존 설정 백업, 기존 Topic 유지)
- `status`에서 Codex Hook 3/3, Claude Code Hook 5/5 등록 확인
- `test --temp`와 `test`의 ntfy.sh 실제 서버 전송(HTTP 200)과 Android 스마트폰 수신
- Codex와 Claude Code의 실제 `Stop` 이벤트(`turn_end`)에서 Hook 실행 → ntfy.sh 전송(HTTP 200) → 스마트폰 수신

**미검증 범위**

- `Stop` 이외의 이벤트(권한 승인, 사용자 입력, `StopFailure` 등)에서의 실제 Hook 실행
- 아래 WSL2 미검증 범위 중 플랫폼과 무관한 항목(알림 중복·감지 여부, Doze 상태 수신, 전달 지연, 배터리 영향)

#### WSL2

**검증된 범위**

- 실제 설치
- Hook 등록 확인
- ntfy.sh 실제 서버 전송
- Android 스마트폰 알림 수신 확인

**미검증 범위**

- 실제 AI 이벤트별 Hook 실행
- Codex `request_user_input`
- Claude Code `AskUserQuestion` 알림 중복 여부
- Claude Code `ExitPlanMode` 감지 여부
- Doze 상태에서의 알림 수신
- 배터리 영향

Hook 등록 확인을 Hook 신뢰 처리 완료나 실제 이벤트에서의 실행 확인으로 확대 해석하지 않습니다.
