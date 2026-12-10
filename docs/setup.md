# 설치와 개인 운영

## 로컬 실행

README의 `init → doctor → serve` 순서로 실행합니다. 서버 기본 포트는 8790이고 다음과 같이 바꿀 수 있습니다.

```sh
python3 scripts/sessionholic.py serve --port 8791
```

`serve --help`로 서버 옵션을 확인할 수 있습니다. 설정 파일이 없으면 로컬 한 대로 시작하며, `--hosts`로 별도 기기 목록을 지정할 수 있습니다. 기존 SSH 접속이나 CLI 로그인 문제는 각 도구에서 먼저 해결하세요. 세션홀릭은 기존 인증을 교체하지 않습니다.

`doctor`는 설정 형식뿐 아니라 기본 설정·토큰·상태 경로의 종류와 소유자·권한도 확인합니다. 비밀값을 읽거나 파일·권한을 자동 변경하지 않습니다. 권한 오류가 있으면 표시된 대상만 확인하세요. 기본 권한은 설정·상태 폴더 700, 접속 토큰과 대화 캐시 파일 600입니다. `config.json`은 보드가 실행할 프로그램 경로(`usage.python` 등)를 정하므로 다른 사용자가 수정할 수 있으면 읽지 않습니다. 600을 권장합니다. 다른 프로그램의 인증 파일이나 홈 폴더 전체에 재귀적으로 권한을 적용하지 마세요. 빈 토큰 파일은 기존 토큰을 복구해야 하며, 토큰이 아예 없는 첫 실행에서는 서버가 새로 만듭니다.

## 원격 기기

1. 원격 기기에 Python 3.9 이상, Git, tmux, 사용할 native CLI를 설치합니다.
2. 같은 원격 OS 사용자로 native CLI에 로그인하고 작업을 시작합니다.
3. 보드 서버 기기의 SSH 설정에 연결 별칭을 등록하고 비대화식 연결을 직접 확인합니다.
4. `hosts.json`에 SSH 별칭과 원격 Python 경로를 추가합니다. 설정 예시는 `examples/hosts.json`입니다. 세션 없이 하드웨어 상태만 볼 기기는 `"monitorOnly": true`로 등록합니다. 그 기기의 세션은 수집하지 않고 터미널·새 세션·알림에도 나오지 않습니다. 보드 기기 자신은 모니터링 전용이 될 수 없고, 세션을 수집할 기기가 하나 이상 있어야 합니다. 하드웨어 표시는 보드 기기 `config.json`의 `hardware` 섹션으로 켭니다(`docs/architecture.md`). 대화 입력칸 위의 추천 답변은 같은 파일의 `"suggestedReplies": true`로 켭니다(기본 꺼짐). 켜면 보드 기기의 `claude` CLI가 Haiku로 마지막 답변당 한 번 답장 3개를 만들며, 답변에 `👉 가 | 나 | 다` 줄이 있으면 그 줄을 먼저 씁니다. 긴 답변은 화면에 내려온 앞부분(4,000자)까지만 보냅니다. Windows PC는 `"platform": "windows"`와 PC Python 경로(`python.exe` 또는 `C:\…\python.exe`)로 등록하고, 새 세션을 쓰려면 같은 항목에 `launcher`를 적습니다.
5. 원격 계정 라벨·프로젝트·환경 그룹이 필요하면 원격 기기 자신의 `~/.config/sessionholic/config.json`에 등록합니다.
6. 기기 창은 그 기기의 공통 모델 규칙 파일 `~/.config/agent-models/policy.json`(Windows는 `%USERPROFILE%\.config\agent-models\policy.json`)이 있으면 에이전트별로 정해 둔 모델·추론 강도와 실제로 마지막에 쓴 모델을 함께 보여 줍니다. 에이전트들도 직접 읽는 공용 파일입니다. 기기 창에서 에이전트의 ‘바꾸기’를 누르면 `choices`에 있는 모델과 추론 강도를 고를 수 있습니다. 저장할 때 파일 교체 직전에 열린 파일과 현재 경로를 다시 확인합니다. 공통 잠금을 사용하지 않는 외부 편집기가 그 확인과 교체 사이에 저장하면 감지하지 못할 수 있습니다. 교체에 성공하면 직전 파일을 `policy.json.bak-<시각>`으로 보관하고 오래된 백업은 응답과 별도로 정리합니다. 정리 목표는 최근 5개입니다. 예시는 `examples/agent-models-policy.json`입니다. `version`은 1, `choices`는 고를 수 있는 `models`·`efforts` 목록, `agents`는 16개까지이고 각 에이전트에 `id`·`label`·`surfaces`(`slack`·`app`·`web` 같은 소문자 이름)·`model`·`effort`와 선택 항목 `note`·`fallback`(`model`·`effort`)·`observed`를 적습니다. `observed.model`·`observed.effort`·`observed.at`에는 실제 값을 읽을 곳을 하나씩 적습니다. `{"value": "…"}` 고정값, `{"file": 경로, "json": "a.b.0"}` JSON 값, `{"file": 경로, "regex": "…", "tail": 바이트}` 파일 끝부분(기본 256KB, 최대 1MB)의 마지막 일치(이름 그룹 `value` 또는 1번 그룹, 이름 그룹 `at`은 그 시각)를 쓸 수 있습니다. `file` 대신 `glob`을 쓰거나 경로에 `*`가 있으면 가장 최근에 바뀐 파일 하나를 읽습니다. 경로의 `~`는 그 기기 홈입니다. 형식은 `agent_models.py`가 검사하며, 맞지 않으면 틀린 위치(예: `agents[0].model`)만 알리고 값은 보여 주지 않습니다. 기기 창에서는 파일의 뼈대(`version`·최상위 키·`agents` 목록)가 틀릴 때만 전체를 오류로 보이고, 형식이 틀린 에이전트는 빼고, 읽을 곳이 잘못 적힌 칸은 "설정 오류"로 표시하며, 그 위치들을 `problems`로 함께 알립니다. 읽어 낸 값만 120자까지 보내고 경로·파일의 나머지 내용은 보내지 않습니다. 읽지 못한 칸만 "파일 없음"·"읽지 못함"·"값 없음"·"설정 오류"·"시간 초과"로 표시되고 기기 정보는 그대로 나옵니다. 기기 정보를 먼저 읽은 뒤, 읽을 곳마다 1.5초, 모두 합쳐 시작 후 10초까지만 읽습니다. 넘은 칸만 "시간 초과"이고 그 전에 읽은 값은 남습니다. 정책 파일 자체의 확인·읽기도 같은 10초 마감 안에서 하며, 넘으면 에이전트 부분만 "시간 초과"이고 기기 정보는 그대로 나옵니다. 파이프·장치처럼 일반 파일이 아닌 경로는 열지 않고 "설정 오류"로 표시합니다. SQLite 관측은 지원하지 않습니다(`sqlite`를 적은 칸은 "설정 오류"). 필요한 에이전트는 3단계 어댑터에서 실제로 쓴 모델을 로그나 JSON으로 남깁니다. 파일 내용의 sha256 앞 16자(`revision`)와 수정 시각도 함께 보내 편집 때 충돌을 확인할 수 있게 합니다. 파일이 없으면 기기 창은 전과 같습니다.

환경 그룹은 두 기기에서 같은 의미의 이름을 사용해야 합니다. 원격 설정·로그인·인증 파일은 자동 생성하거나 동기화하지 않습니다. 전송 기능은 필요한 실행 도우미만 원격 사용자 상태 폴더에 저장합니다.

## macOS 백그라운드 실행

포그라운드 서버를 종료한 뒤 다음 명령으로 LaunchAgent 파일을 생성합니다.

```sh
python3 scripts/sessionholic.py service-file
```

이 명령은 서비스를 자동 시작하지 않습니다. 출력된 `launchctl bootstrap` 명령을 실행하면 로그인 시 시작하는 사용자 서비스가 등록됩니다. 같은 포트의 포그라운드 서버와 동시에 실행하지 마세요. 파일에는 현재 저장소와 Python의 절대 경로가 들어가므로, 두 경로를 옮기면 서비스를 중지하고 설치 파일을 다시 만들어야 합니다. 기존 plist를 자동 덮어쓰지 않습니다.

경로나 포트를 바꿔 설치 파일을 다시 만들 때는 서비스를 중지한 뒤 기존 파일을 백업 이름으로 옮깁니다. 백업 파일이 이미 있다면 덮어쓰지 말고 다른 이름을 사용하세요.

```sh
launchctl bootout gui/$(id -u)/io.github.sessionholic
mv -i ~/Library/LaunchAgents/io.github.sessionholic.plist ~/Library/LaunchAgents/io.github.sessionholic.plist.backup
python3 scripts/sessionholic.py doctor
python3 scripts/sessionholic.py service-file
```

이전 설치에서 `--port` 또는 `--tailscale-user-file`을 사용했다면 필요한 옵션을 다시 지정하고, 새로 출력된 시작 명령을 실행하세요. 재생성 실패 시 백업 파일을 원래 이름으로 복구할 수 있습니다.

서비스 중지:

```sh
launchctl bootout gui/$(id -u)/io.github.sessionholic
```

기록은 `~/.local/state/sessionholic/service.stdout.log`와 `service.stderr.log`에 저장합니다. 요청마다 경로·상태 코드·응답까지 걸린 시간(조회 문자열 제외)이 한 줄씩 남고, 기기 수집이 실패하기 시작하거나 실패 이유가 바뀌거나 복구될 때 한 줄씩 남습니다. 서버가 이 두 파일이 20MB를 넘으면 마지막 5MB만 `.1`에 남기고 비우므로 계속 커지지 않습니다. 닫힌 터미널 기록은 직접 닫은 것 최근 200개, 그 밖 최근 40개만 남깁니다. 문제를 제보할 때 원본 기록이나 대화를 그대로 올리지 말고 필요한 오류만 익명화하세요. 서버 재시작은 보드의 tmux 접속 클라이언트를 분리하며, 유지 중인 실행을 종료하는 명령을 보내지 않습니다.

## Tailscale로 모바일 접속

Tailscale의 설치·로그인·접근 정책은 사용자가 관리합니다. 보드의 loopback HTTP 포트를 본인 tailnet의 HTTPS Serve로 연결하세요. 다른 서비스가 이미 사용 중인 Serve 설정을 덮어쓰지 않도록 현재 구성을 먼저 확인하세요.

기본 모드는 HTTPS에서도 보드 토큰으로 로그인합니다. 개인 신원 기반 자동 로그인을 사용하려면 허용할 본인 Tailscale 로그인 식별자 한 줄을 권한 600의 비공개 파일에 저장하고 서버에 `--tailscale-user-file`로 지정합니다. 파일 내용이나 토큰을 URL에 넣지 마세요. LaunchAgent에도 같은 옵션을 추가할 수 있습니다.

```sh
python3 scripts/sessionholic.py service-file --tailscale-user-file ~/.config/sessionholic/tailscale-user
```

이 옵션은 Tailscale Serve가 전달하는 HTTPS 신원 헤더와 허용 사용자를 검사합니다. 직접 인터넷 공개나 임의 reverse proxy에서 인증 우회 옵션으로 사용하지 마세요. 자세한 신뢰 경계는 `SECURITY.md`에 있습니다.

## 업데이트와 복구

처음 공개판은 자동 업데이트를 제공하지 않습니다. 설치한 버전과 사용자 설정·상태 폴더를 보존하고, 새 버전의 테스트와 변경 내용을 확인한 뒤 서버만 중지해 소스를 교체합니다. 업데이트 중 기존 설정을 예시 파일로 덮어쓰거나 native 인증을 복사하지 마세요. 실패하면 이전 소스로 복구해 같은 사용자 설정과 상태 경로로 시작합니다.

기존 다른 제품 이름으로 운영하던 개발판의 상태·프로필은 자동 이전하지 않습니다. 세션홀릭은 독립된 설정·상태·tmux·브라우저 저장 영역을 사용합니다. 실제 데이터 이전이 필요하면 대상과 범위를 확인해 별도로 진행하세요.


## 인계 실패 뒤 임시 파일 정리

이 기능을 처음 적용하는 업데이트에서는 진행 중인 인계가 끝난 뒤 보드를 재시작하세요. 이전 버전의 프로세스와 새 정리 명령을 함께 실행하지 마세요.

인계가 끝나거나 실패하면 해당 인계의 임시 압축 파일만 정리합니다. 가져온 작업 폴더와 native 실행 기록은 보존합니다. 연결 오류 등으로 정리가 남은 경우, 로컬 상태 폴더의 `transfers/<TRANSFER_ID>/transfer.json`에 `archiveCleanupPending`과 대상 기기가 기록됩니다.

```sh
python3 scripts/sessionholic.py cleanup-transfer <TRANSFER_ID>
```

사용자 지정 설치는 `--hosts /path/to/hosts.json --state-dir /path/to/state`를 함께 지정합니다. 이 명령은 등록된 기기에 접속해 **지정한 인계 한 건**만 정리하고, 남은 기기를 출력합니다. 아직 진행 중인 인계는 정리하지 않습니다. 대상 준비 결과가 미확인이면 대상 worker가 준비 완료를 확인하기 전까지 수신 파일을 남기며, 사용 중인 파일의 정리도 보류합니다. 대상 목록과 실행 기록을 먼저 확인하세요.
