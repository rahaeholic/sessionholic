# 아키텍처

세션홀릭(Sessionholic)은 개인이 관리하는 macOS 호스트의 Claude Code·Codex CLI 세션을 발견하고, 선택한 세션의 상태·대화·실행 위치를 이어주는 self-hosted 애플리케이션입니다. 앱 자체가 모델을 실행하거나 native CLI 인증을 소유하지 않습니다. 예외는 보드 기기 `config.json`의 `suggestedReplies: true`로 켜는 추천 답변 하나입니다. 이 기능은 보드 기기의 `claude` CLI(Haiku, 설정·훅·도구·세션 저장 없음)로 마지막 답변당 한 번 답장 3개를 만들고 결과를 저장해 다시 묻지 않습니다(`suggestions.py`). 브라우저는 로컬 보드 서버와 통신하고, native 세션·파일·CLI 명령은 이를 소유한 호스트에서 처리합니다.

작업/기록은 터미널 출력과 대화 본문 중 무엇을 읽을지 정하는 보기입니다. 일반 native 세션은 두 보기 모두 같은 하단 작성창·첨부·음성·모델 제어·승인 카드를 사용하며 전송은 기존 Chat API와 원본 capability·영수증 검증을 재사용합니다. 보기 전환·복원은 자동 전송이나 native 실행을 만들지 않고 입력 DOM을 유지합니다. 일회성·봇 기록은 입력을 제공하지 않습니다.

```mermaid
flowchart LR
    B[브라우저 · PWA · xterm] -->|인증 HTTP API| S[보드 서버 · loopback]
    S --> C[수집기 · 세션/대화 읽기]
    S --> W[워크플로 · 연결/재개 계획]
    S --> H[채팅 조정기 · 첨부 검증]
    S --> G[자동 작업 · 근거/교정 저장]
    G --> O[기존 목록·대화 관측]
    S --> T[PTY · tmux 터미널]
    C --> N[호스트 native CLI 및 세션 파일]
    H --> N
    W --> N
    W <-->|기존 SSH 별칭 · 제한된 worker 요청| R[등록한 원격 호스트]
    R --> RN[원격 native CLI 및 작업공간]
    T --> CLI[native CLI 프로세스]
```

## 요청 경로

뷰링이 앱의 `POST /api/beuring/upload`는 보드 로그인과 CSRF 토큰을 확인하고, 파일 하나를 최대 20MiB까지 PC로 중계합니다. 요청은 `application/octet-stream`, `Content-Length`, 퍼센트 인코딩한 UTF-8 파일명(`X-File-Name`), 소문자 UUID(`X-Upload-Id`)를 사용합니다. 보드는 파일을 저장하지 않으며, 전송 결과가 불명확한 경우 앱은 같은 ID와 파일로 재시도할 수 있습니다. `POST /api/beuring`의 선택 필드 `attachments`에는 업로드 ID를 중복 없이 최대 10개 담습니다. 대화를 조회하면 첨부의 이름과 바이트 수만 반환합니다.

1. `web/`은 정적 모바일·데스크톱 화면입니다. 목록 조회, 세션 상세, 직접 메시지, 실행 계획과 터미널 입출력을 인증된 서버 API에 요청합니다. 대화와 터미널 출력은 서비스 워커의 오프라인 캐시에 넣지 않습니다.
2. `server.py`는 loopback 전용 HTTP 서버, 브라우저 인증, 세션 상태 캐시, `Board`, `Workflow`, `Chat`, `TerminalManager`를 구성합니다. 연결된 화면의 요청에 따라 등록 호스트를 병렬로 수집하고, 끝난 호스트부터 상태에 반영합니다. 같은 호스트는 한 번에 하나만 수집합니다. 연결에 실패한 호스트는 90초·180초·300초로 늘어나는 간격이 지난 뒤 다시 수집하며, 수동 새로고침은 즉시 다시 확인합니다. 수동 새로고침의 일회성 수집은 Codex가 대화 기록 파일을 다시 훑어 목록 정보를 바로잡게 합니다(`snapshot --full`).
   - 실시간 연결(`/api/events`)을 보는 화면이 하나라도 있으면 macOS 호스트마다 상주 수집기(`collector.py watch`) 하나를 띄웁니다. 로컬은 직접 실행하고, 원격은 기존 SSH 공유 연결 위의 세션 하나로 실행합니다. 원격에는 `<바이트 길이>\n<프로그램>`을 표준 입력으로 보내 파일을 남기지 않고, 이어지는 표준 입력은 10초마다 보내는 `ping`과 수동 새로고침의 `refresh`에 씁니다. 수집기가 보낸 전체 스냅샷은 일회성 수집과 같은 상태 갱신 경로를 타므로, 내용이 실제로 바뀔 때만 `version`이 오르고 `snapshot` 이벤트가 나갑니다. 마지막 화면이 끊기고 60초 뒤 멈추고, 서버를 끌 때도 정리합니다. 상주 수집기가 돌아가는 동안에는 화면의 안전망 새로고침이 일회성 수집을 일으키지 않습니다. 상주 수집기가 끝나거나 30초 동안 아무 줄도 보내지 않으면 일회성 수집으로 한 번 대신하고, 재시작은 일회성 수집과 별도인 5초·30초·2분·10분 간격으로 늦춥니다. 시작 뒤 1분 안에 끝나는 일이 세 번 이어지면 15분 동안 다시 띄우지 않고, 일회성 수집이 실패해 멈춘 호스트는 일회성 수집이 성공한 뒤에 다시 띄웁니다. 상주 수집기 결과는 호스트 잠금 없이 반영되며, 그보다 먼저 시작한 일회성 수집 결과는 덮어쓰지 않습니다. `--no-live`로 끌 수 있습니다.
   - 공개 정적 자산은 (이름, mtime, 크기) 기준으로 메모리에 캐시하고, gzip을 받는 클라이언트에는 1,024바이트 이상인 html·js·css·svg·manifest를 압축해 보냅니다. ETag와 `If-None-Match`로 304를 돌려주고, `?v=<내용 해시 8자>`가 현재 파일과 맞을 때만 1년 immutable 캐시를 허용합니다. `index.html`은 보낼 때 자산 해시 목록을 `sessionholic-assets` meta에 채우고 `src`·`href`에 버전 쿼리를 붙이며, `index.html`·`sw.js`는 항상 다시 확인합니다. JSON API 응답도 1,024바이트 이상이면 같은 조건으로 압축하고 `no-store`를 유지합니다.
   - `/api/events`(`events.py`)는 Server-Sent Events로 스냅샷 `version` 변경과 구독한 대화의 상태 digest 변경을 알립니다. 스냅샷 `version`은 호스트 상태가 실제로 바뀔 때만 오릅니다. 같은 대화는 구독자 수와 관계없이 감시자 하나가 기존 대화 상태 조회 경로(2초 캐시 포함)로 읽습니다. 작업 중이거나 내용이 바뀌었거나 보드에서 메시지 전송·질문 응답이 성공하면 2초 간격이고, 변화 없는 조회가 이어지면 5·10·20·30초로 늘린 뒤 30초를 유지합니다. 오류 뒤에는 10초 이상, 현재 유휴 간격보다 짧지 않게 기다립니다. 감시자는 마지막 구독이 끊긴 뒤 10초에 멈춥니다. 연결은 8개까지 받고 15초마다 heartbeat를 보내며, 스트림은 수집 잠금을 잡지 않고 서버 종료를 막지 않습니다.
   - 보드 터미널 목록이 바뀌면 `event: terminals`(data `{"version": <int>}`)를 보냅니다. hello에는 현재 `terminalsVersion`을, `/api/terminals` 응답에는 목록을 읽기 직전의 `version`을 싣습니다. 생성·닫기·attach·detach는 `TerminalManager`가 직접 알리고, tmux 세션이 스스로 끝난 경우는 스트림이 하나라도 열려 있을 때만 감시자 하나가 5초마다 `terminals.list()`의 살아 있는 터미널 집합을 비교해 찾습니다(오류 뒤 10초, 마지막 스트림이 끊기고 10초 뒤 멈춤). 아무도 보지 않는 동안에는 읽지 않고, 다시 연결되면 첫 조회에서 그사이 끝난 터미널을 알립니다. 화면은 이 이벤트를 300ms 묶어 `/api/terminals`를 다시 읽고, 같은 기기의 열기·닫기는 응답 직후 목록 카드와 대화 머리말에 반영합니다. 실시간 연결이 없으면 일반 새로고침이 1분 넘은 터미널 목록을 다시 읽습니다.
3. `collector.py`는 호스트에서 Claude Code·Codex의 세션 상태와 최근 대화를 읽습니다. Codex home이 여러 개면 home마다 별도 daemon 연결로 최대 4개를 동시에 읽고, 결과는 home 순서대로 합칩니다. 메시지는 4,000자에서 자르고, 잘린 행에만 `truncated`와 원래 글자 수 `fullLength`를 붙입니다. 원격 조회는 기존 SSH 별칭을 통해 수집기 코드를 표준 입력으로 전달합니다. 이는 사용자의 SSH 연결과 원격 native CLI 설치·로그인을 전제로 합니다.
   - Mac의 Codex 목록(`thread/list`)은 home마다 최신 25개를 `useStateDbOnly`로 상태 DB에서 읽으며 `sourceKinds`에 `cli`, `vscode`, `exec`, `appServer`, `subAgent`, `unknown`을 지정합니다. 최신 목록 밖에서도 daemon이 열려 있다고 보고하고 해당 계정 DB에서 미보관 상태인 작업은 대화 본문 없이 상태를 확인해 같은 목록에 붙입니다. 이 인자에 오류 응답을 주는 Codex는 상태 DB 전용 옵션 없이 다시 읽고, source 필터도 거부하면 이를 빼고 마지막으로 조회합니다. 이 경우 대화형 기록만 표시될 수 있다는 경고를 함께 반환합니다. 다른 Codex home을 가리키는 심볼릭 링크 home은 같은 daemon을 두 번 읽지 않도록 건너뜁니다.
   - daemon 소켓이 없는 home(보관용 `.codex-router/` 제외)은 가장 높은 번호의 `state_<n>.sqlite`를 읽기 전용(`mode=ro`, daemon이 WAL 색인 없이 남긴 DB는 `immutable=1`)으로 엽니다. 보관하지 않은 스레드를 source 종류와 무관하게 최신 25개까지 읽고 `appServer: "off"`로 표시합니다. 구조화 source의 JSON과 존재하는 이름·부모·명시 시작 메타데이터 열도 보존합니다. 그 대화 읽기는 `app_server_off` 코드로 거절하고, 화면의 "앱 서버 켜기"(`POST /api/app-server`)가 그 기기에서 해당 계정의 실행 환경으로 `codex app-server daemon start`를 실행합니다. 이후 그 계정의 Codex 세션은 이 daemon을 함께 씁니다. 실행 환경에 격리 변수가 없을 때만 사용자의 `SSH_AUTH_SOCK`를 넘깁니다.
   - `watch` 모드는 Codex home마다 daemon 연결 하나를 유지합니다. 모든 연결에 방송되는 스레드 목록 알림(`thread/started`·`thread/status/changed`·`thread/name/updated`·`thread/archived`·`thread/unarchived`·`thread/closed`·`thread/deleted`)을 받으면 0.25초 묶어 상태 DB 목록을 다시 읽습니다. 스레드를 구독(`thread/resume` 등)하지 않으므로 Codex 실행 수명은 바뀌지 않습니다. 알림이 없어도 Codex는 5초마다 상태 DB로, 120초마다 파일 재검토 목록으로 읽고, daemon이 재시작되면 home의 소켓 링크로 다시 연결합니다. Claude Code는 세션 등록 파일·백그라운드 작업 상태·대화 기록 파일의 크기와 수정 시각만 1초마다 확인해, 등록 정보가 바뀌면 `claude agents`를 다시 부르고(최소 2초 간격, 변화가 없어도 60초마다) 기록만 늘면 미리보기만 다시 읽습니다. tmux는 10초마다 읽습니다. 내용이 바뀔 때만 전체 스냅샷을 JSON 한 줄로 내고, 상태·제목·행 변경은 1초, 시각·미리보기만 바뀐 경우는 5초 간격으로 묶습니다. 10초마다 heartbeat를 내고, 표준 입력이 닫히거나 30초 동안 아무 줄도 받지 못하면 스스로 끝납니다. 같은 보드의 상주 수집기는 `/tmp/sessionholic-watch-<uid>/<보드 ID>.lock` 잠금으로 호스트마다 하나만 돌고, 잠금을 35초 안에 얻지 못하면 `busy`를 내고 끝납니다.
4. `Workflow`는 선택된 세션·계정·호스트를 다시 확인하고 연결 계획을 만듭니다. 대상은 원본과 같은 기기·에이전트·계정뿐이며(같은 native 세션 연결, 저장된 대화 재개, 열어 둔 터미널 재연결), 다른 대상은 거절합니다.
5. `Chat`은 메시지·첨부 요청을 원본 세션이 있는 호스트로 전달하고 결과를 확인합니다. `native_chat.py`는 호스트별 native capability를 검사하고, `attachments.py`는 실제 세션의 작업 경로 안에서 파일을 안전하게 저장·검증합니다.
6. `terminal.py`는 서버가 검증한 native CLI 명령을 전용 tmux 세션과 PTY에서 실행합니다. 브라우저의 xterm은 해당 PTY에 연결된 터미널 화면입니다. 브라우저 연결을 닫는 것과 CLI 실행을 종료하는 동작은 별도입니다.
7. `terminal_input.py`는 PTY 입력 전에 요청 해시와 미확인 상태를 SQLite에 저장합니다. 쓰기를 마친 경우만 접수 상태로 바꾸며, 미확인 요청은 재시작 뒤에도 재전송하지 않습니다. 터미널 원문은 이 기록에 넣지 않습니다.
8. `session_recovery.py`는 터미널 이력과 별도로 수집하거나 정확히 연결한 native 식별자를 비공개 SQLite에 보존합니다. 기존 복귀 JSON은 처음 한 번 트랜잭션 안에서 읽고 원본을 유지합니다. 스냅샷이 첫 50개를 읽고 `GET /api/session/retained?after=…`가 불변 순번 인덱스로 다음 페이지를 읽습니다. 목록에서 지운 표시는 같은 API로 읽고 쓰며, 기존 표시 파일을 별도 SQLite 원장으로 이전해 최근 기록 수에 따라 지우지 않습니다. 목록 밖 복귀는 저장된 참조와 원본의 exact read만으로 검증하고, 실제 연결 직전에 다시 확인합니다. 보기를 닫아도 작업 카드를 자동 정리하지 않으며, Windows의 직접 SSH 연결은 실행 수명 보장이 없어 idle/spare/run 자동 종료 대상에서 제외합니다.
9. `prompt_receipts.py`는 질문 선택을 전송하기 전에 SQLite FULL commit으로 미확인 영수증을 남깁니다. 원장은 resolved conversation/request ID와 선택·터미널의 해시만 보관하고, 기존 요청은 상태만 반환합니다. `InputNotSent`가 전달 전 실패를 증명하거나 Claude 직접 입력에서 붙여넣기 전에 멈췄을 때 예약을 취소할 수 있습니다. 일반 메시지 및 PTY 입력 원장과 별도입니다.

Windows poll과 선택 대화 읽기는 `runtime_observation.py`의 공통 순서·서버 시계를 사용합니다. 나중에 시작한 조회가 우선하며 실패한 adapter도 순서 경계를 남깁니다. 캐시 반환과 실패는 확인된 상태의 lease를 연장하지 않습니다. SSE 대화 digest에서 관측 시각만 제외하고, 실제 새 관측은 최대 30초 간격의 작은 metadata 갱신으로 전달합니다. 의미가 바뀐 상태·이유는 즉시 전달합니다. Windows poll은 기존 snapshot version으로 body/gzip cache를 무효화하며 Mac heartbeat를 전체 세션의 새 확인으로 간주하지 않습니다.

일반 세션은 같은 상세 영역의 `작업 / 기록` 보기로 표시합니다. 작업 보기는 기존 exact 터미널을 재사용하며, 하단의 기존 Chat composer DOM과 승인 카드·영수증을 함께 유지합니다. 연결이 없는 경우 화면 연결은 명시적인 터미널 열기 절차로 진행하고, native capability가 확인된 메시지는 원래 Chat.send 경로를 사용합니다. 기록 보기는 composer·승인 UI를 숨기며 CLI를 새로 시작하지 않습니다. 새 세션의 native 연결 확인 전에는 raw 작성창을 유지하고 확인 후 명시적 통합 입력 동작으로 초안·첨부를 옮깁니다. 기록·초안·읽던 위치와 분할 frame은 유지합니다. 명시 관계의 이동은 전체 snapshot으로 만든 순수 인덱스를 사용하고, 작업 맥락은 이미 읽은 메시지만 발췌합니다. 관계나 맥락 표시를 위해 자동 작업 서비스를 켜거나 전체 대화를 선조회하지 않습니다.

각 목록 스냅샷의 `sourceStatus`는 Claude·Codex·tmux adapter마다 `ok`를 따로 전달합니다. 정상적으로 빈 목록을 읽은 경우는 성공이고, CLI·DB·서버 응답 실패나 해석할 수 없는 목록은 실패입니다. 보드는 실패한 adapter의 마지막 성공 목록을 보존하며 이번 오류를 함께 표시합니다. Codex home 하나가 실패하면 전체 Codex adapter의 마지막 성공 목록을 보존하므로, 다른 home의 최신 변경도 다음 성공까지 늦어질 수 있습니다. 구버전 source 필터 경고는 성공한 목록을 실패로 바꾸지 않습니다. 보존된 실행 상태를 이번에 새로 확인한 상태로 세지 않습니다.

상주 수집기는 먼저 `hello`에 정수 `WATCH_PROTO`를 보냅니다. 서버가 지원하는 버전과 다르거나 hello보다 먼저 스냅샷이 오면 그 live 경로만 끝내고 일회성 수집으로 돌아갑니다. 호스트의 마지막 기록이나 다른 호스트의 수집을 지우지 않습니다. Windows는 상주 watch 대신 기존 주기의 일회성 목록 수집을 사용합니다. Windows Codex 목록은 단일 `.codex` home의 최신 미보관 100개, Claude 목록도 최대 100개이며 전체 보관 이력의 총량은 아닙니다. 새 CLI 상태를 해석할 수 없으면 `unknown`으로 남기며, 알려진 Codex `notLoaded`만 `closed`로 해석합니다.

## 자동 작업과 세션 메타데이터

`automatic_work.py`는 관측된 세션을 작업으로 정리하는 순수 저장·추출 계층이고, `work_service.py`는 기존 보드 목록과 대화 읽기에 연결합니다. `GET /api/work`는 자동 작업과 기존 직접 정리한 목표를 `{revision, goals, automation}`로 반환합니다. 각 항목은 기존 목표 필드에 `automatic`, `activity`, `latestResult/resultAt/lastActivityAt`, 연결 상태와 필드별 근거·교정 메타데이터를 더합니다. `activity`는 `attention / active / result / waiting / recent`이고, 작업 상태·세션 phase·연결 상태·전송 receipt를 서로 대체하지 않습니다.

목록 변화만으로 카드를 만들며, 명시적인 부모·인계 관계로 세션을 묶습니다. 프로젝트명·제목·시각 유사성만으로 합치지 않습니다. 한 세션의 `새 작업:` 지시 또는 구조화된 새 작업 전환은 대화 구간을 나눠 별도 카드로 연결합니다. 명시적 다음 행동이나 완료 조건·근거를 추출할 수 있지만 새 모델을 호출하거나 그 근거를 독립 검증하지 않습니다. 응답 종료는 최근 결과로 표시하며, 자동 완료에는 완료 조건과 근거를 포함한 명시 보고가 필요합니다. 질문 문장으로 답변 필요를 추정한 경우 `inferred_question` 근거를 보존합니다. 오프라인은 마지막 상태를 유지하고 연결 상태만 별도로 갱신합니다.

기존 보드 프로세스의 관측자는 변경된 세션만 최대 10초당 1개 읽고, 변하지 않은 digest는 다시 읽지 않습니다. 실패한 digest도 기록해 같은 내용에 자동 재시도하지 않습니다. 앱 서버가 꺼진 세션, 오프라인·일시 중지 호스트는 대화 관측에서 제외합니다. 별도 서비스나 모델 turn을 만들지 않으며 앱 서버도 자동 시작하지 않습니다. 미접속 동안의 목록 갱신은 기존 보드의 호스트 수집 경로를 사용합니다.

자동 상태는 `<state-dir>/automatic-work.json`(0600)에 원자적으로 기록합니다. 제한된 대화 발췌·필드별 근거·최근 100개 이력·교정값이 남습니다. 자동 저장소는 목표 2,000개·세션 식별 8,000개·파일 8 MiB로 제한합니다. 기존 `goals.py`와 `/api/goals`는 직접 정리한 목표의 호환 저장소이며 `<state-dir>/goals.json`에 유지합니다. `/api/work`는 기존 목표가 연결한 세션만으로 구성된 자동 카드를 중복 표시하지 않습니다.

`POST /api/work/<id>`는 평면 부분 수정과 최신 `revision`을 받습니다. 제목·고정·보관 교정은 자동 갱신과 분리해 보존하며 `resetOverrides`로 자동값을 다시 사용할 수 있습니다. 묶기는 `action: "merge"`, `targetId`, `targetRevision`; 분리는 `action: "split"`, 정확한 세션 참조를 사용합니다. 병합 원본의 `automation.mergedInto` 기록은 목록·검색·보관·칸반에서 제외합니다. CAS 충돌은 409로 반환하고 사용자 입력을 보존합니다. 기존 목표 수정은 현재 레코드에 부분 변경을 합쳐 호환 저장소에 반영합니다.

이전 버전에서 연 인계·기기 이전 터미널에 원본과 새 native 세션 식별자가 모두 있으면 그 터미널을 다시 열 때 같은 작업에 대상 세션을 추가합니다. 연결 저장 실패를 이미 시작된 native 실행 실패로 바꾸거나 자동 재실행하지 않습니다. 세션 참조는 기기·도구·계정 홈·세션 ID를 함께 확인하며, 작업 제목이나 동일한 프로젝트가 계정 경계를 대체하지 않습니다.

세션 시작 주체의 공통 필드는 다음과 같습니다.

| 필드 | 의미 |
| --- | --- |
| `initiator` | `human`(직접 시작), `agent`(에이전트 시작), `unknown`(출처 미확인). 화면의 분류는 이 값과 `originator`·`source`·`kind`·`cwd`로 정합니다(limitations.md) |
| `initiatorName`, `initiatorEvidence` | 명시된 시작 주체 이름과 `explicit / subagent / board / unknown` 근거 구분 |
| `parentSessionId` | 명시적으로 확인된 부모 세션 ID |
| `agentName`, `agentRole` | 현재 세션의 워커 이름·역할. 시작한 부모 이름과 별도 |
| `source`, `originator` | native 시작 경로와 원본 originator 메타데이터 |

Codex RPC의 `source.subAgent`와 DB의 `source.subagent` 구조를 보존하고, 알려진 하위 에이전트 source는 에이전트 시작으로 분류합니다. `cli / exec`, Claude `interactive / background`, agent 이름이나 부모 ID만으로 사람·에이전트 시작을 추정하지 않습니다. Claude 목록의 명시 initiator·부모 필드도 전달합니다. 공통 스키마가 모든 에이전트 adapter를 만드는 것은 아니며 현재 Codex·Claude Code만 지원합니다. Windows PC 연결은 목록·대화 읽기와 함께 Codex 입력·제어, 저장 대화의 터미널 재개, 실행 중인 Claude background 세션 연결(`claude attach <job id>`), 설정된 새 세션 메뉴를 PowerShell(SSH stdin, 터미널은 `-EncodedCommand`)로 제공하며, macOS의 tmux 도우미 경로와 지원 범위를 분리합니다. PC Claude 목록 행은 기록 끝 64KB만 읽어 가장 최근의 바꾼 이름(`custom-title`)·에이전트 이름·생성 제목과 마지막 답을 보여 주고, 제목 기록이 없으면 첫 요청을 제목으로 씁니다.

## 세션 목록과 대화 보기

`web/app.js`는 세션 목록·대화·터미널·세션 관리를 담당합니다. 별도의 작업 탭은 없습니다. `web/goals.js`와 `web/goals.css`는 이전 작업 화면의 코드로 남아 있지만 `index.html`이 불러오지 않습니다. 세션 목록은 내 입력 대기, 작업 중, 최근 응답·완료(3시간), 이전 순입니다. 넓은 화면은 목록 옆에 대화를, 좁은 화면은 전체 패널 전환을 사용합니다.

집중 모드는 모든 화면에서 명시 버튼으로 전환합니다. 패드·폰은 짧고 움직이지 않은 일반 본문 탭도 허용하며, 텍스트 선택·링크·코드·첨부·길게 누르기·드래그는 제외합니다. 직접 스크롤하면 부가 도구를 접고, 바닥 도달·맨 아래 버튼·새 답변·질문·전송 오류가 숨김 선택을 해제하지 않습니다. 질문·전송 상태와 최소 입력은 대화 곁에 남고 PC 본문 클릭은 선택 동작을 유지합니다. 접고 펼칠 때 읽던 줄의 화면 위치 또는 바닥 고정을 유지합니다.

같은 탭 안에서 작업 필터·보드 위치와 대화별 보기 상태·읽던 위치·초안·첨부 선택을 복원합니다. 대화 상태의 식별에는 기기·도구·계정 홈·세션·작업 경로를 사용합니다. 초안과 보기 상태를 브라우저 장기 저장소에 새로 저장하지 않으며, 탭 닫기·새로고침·잠금·인증 만료 시 메모리에서 지웁니다. 이미 업로드된 파일은 별도 저장물입니다. 시스템 동작 줄이기, 키보드 검색·이동과 시트 종료 후 초점 복귀를 지원합니다.

### Claude 카드 표시 계약

서버는 기존 응답 행의 순서와 필드를 보존하면서 다음 표시용 필드를 추가합니다. 행 참조는 `[hostName, agent, index]` 형태입니다. `index`는 해당 스냅샷의 `hosts[].data[agent]`에서 0부터 시작하는 배열 위치입니다.

| 응답 위치 | 필드 | 의미 |
| --- | --- | --- |
| `/api/snapshot`의 `hosts[].data.claude[]` | `boardSource` | `{host, agent, id, home, sessionId?}`. 대화형 행의 기존 `id`가 비고 `sessionId`가 영문자·숫자·하이픈 8~64자이면 그 값을 `id`에 사용합니다. 비어 있는 `home`은 `.claude`입니다. |
| 같은 Claude 행 | `boardDuplicateOf` | 같은 기기·홈에서 `sessionId \|\| id`가 같은 소문자 UUID인 첫 행의 참조입니다. 첫 행과 단독 행에는 `null`을 보냅니다. |
| `/api/snapshot`의 `recoverySessions[]` | `boardRecovery` | `{listedRow, retainedAction}`. `listedRow`는 대응하는 대표 행 참조 또는 `null`입니다. 보관 행에는 `merge`(원본 카드에 `retained`와 `closedReason` 적용), `hide`(별도 카드 생략), `add`(별도 카드 후보)를 적용합니다. 같은 복귀 식별자가 여럿이거나 작업 경로·대화가 어긋나면 `hide`를 사용합니다. 이미 목록에 있는 Claude 대화는 복귀 식별자나 실행 유형이 달라도 대표 행으로 연결합니다. |
| `/api/terminals`의 대화형 Claude 새 세션 터미널 | `boardLauncher` | `{bootId, snapshotVersion, listedRow}`. 정확한 연결이 가리키는 대화형 목록 행이 하나이면 그 행을 참조합니다. 복수 후보, 후보 없음, 추정 연결에서는 `listedRow`가 `null`입니다. 같은 Claude UUID가 있으면 작업 경로가 바뀌어도 일치하며, 그 외에는 복귀 식별자·대화 ID·작업 경로를 함께 확인합니다. |

기존 알림 링크와 복구 목록은 중복 행의 대표 카드를 엽니다. 일치하는 복구 행 여러 개가 대표 하나로 모이면 대표의 대화 ID와 작업 경로를 대조해 보관 상태를 합칩니다. 같은 UUID의 Claude 대화는 작업 경로가 이동해도 같은 대화로 취급합니다.

새 세션 터미널은 대표 카드가 백그라운드 행이어도 대화형 행의 원래 식별자로 대화를 엽니다. 여러 행이 열기 키를 공유하면 새 상세 조회는 `kind`와 작업 경로 `cwd`를 사용합니다. 실행 종류를 보내지 않는 기존 요청은 같은 대화·작업 경로의 첫 목록 행을 읽습니다. 초안 전환도 같은 상세와 터미널을 열며, 실행 상태는 실행 종류와 작업 경로별로 유지합니다. 목록에는 기존 키의 대표 카드를 표시합니다.

터미널의 행 참조는 `bootId`와 `snapshotVersion`이 현재 스냅샷의 `bootId`와 `version`에 일치할 때 사용합니다. 필드가 없거나 터미널과 스냅샷의 버전이 다르면 웹은 기존 계산을 사용합니다. 이 계약은 표시와 목록 탐색에 사용하며 터미널 입력과 세션 제어에는 기존 검증을 적용합니다. 공용 예제와 기대 출력은 `tests/parity/claude-board.json`에 있습니다.

## 세션 관리

작업 카드·연결 세션의 관리 동작은 `web/app.js`의 공통 흐름을 호출합니다. `/api/session/preview`는 정확한 원본 세션을 다시 읽어 응답 중단·실행 종료 지원 여부와 제한된 유효기간의 대상 증명을 반환합니다. `/api/session/action`은 실행 직전 같은 원본인지 확인하고, 중복 방지 기록을 먼저 남긴 뒤 한 번만 제어합니다. 결과를 확인하지 못하면 미확인으로 남기며 신호를 자동 재전송하지 않습니다. `/api/session/archive`는 보드 작업 보관이며 native 실행을 멈추지 않습니다. 세션 제어 권한과 원본 프로세스 식별은 `session_control.py`가 처리합니다.

## 세션 전환 모델

- **연결:** 같은 호스트·native 계정·세션 ID의 기존 프로세스에 연결합니다.
- **재개:** 같은 호스트·계정에 저장된 대화를 그 기기의 터미널에서 다시 엽니다. 메시지는 보내지 않습니다.
- **재연결:** 그 세션에 이미 열어 둔 보드 터미널이 있으면 새로 열지 않고 그 터미널로 돌아갑니다.

다른 기기로 작업공간과 대화를 옮기는 **기기 간 이전**과 같은 기기의 다른 에이전트·계정으로 맥락을 넘기는 **인계**는 2026-12-19에 내렸습니다. `Workflow.plan`은 원본과 기기·에이전트·계정이 다른 대상을 `ELSEWHERE_UNSUPPORTED`("다른 기기·계정으로 이어가기는 더 이상 지원하지 않습니다.")로 거절하고, `launch`도 연결·재개·재연결 외의 계획은 실행하지 않습니다. 이전 버전이 연 인계·이전 터미널은 목록 표시와 닫기만 유지합니다. 원격 helper(`transfer_worker.py`)에는 이전 버전의 이전·인계 단계가 남아 있지만 보드는 더 이상 부르지 않습니다.

원격 연결은 별도 daemon을 설치하지 않습니다. 필요한 제한된 helper 모듈을 표준 입력으로 전송하며, 원격 호스트에는 SHA-256으로 확인한 버전 파일을 개인 상태 디렉터리에 둘 수 있습니다. 요청은 먼저 helper의 SHA-256만 보내고, 원격에 같은 해시의 파일이 없거나 손상됐으면 원격이 아무것도 실행하지 않고 "런타임 필요"를 응답합니다. 이때만 helper 전체를 보내 해시 확인 뒤 원자적으로 설치합니다. 서버는 호스트별 설치 확인 여부를 메모리에만 기억합니다. 사용자 native CLI의 인증 파일이나 설정 전체를 복사하지 않습니다.

## 로컬 설정 계약

비밀값이 아닌 호스트별 설정은 `~/.config/sessionholic/config.json`에 둡니다. `settings.py`는 버전 1 JSON의 `profiles`, `projects`, `environments`만 허용하며, 파일이 없으면 빈 profile/project와 기본 환경을 사용합니다. 계정 라우터 파일은 버전 2의 `agentRouter`를 지정했을 때만 읽기 전용으로 읽고, 변환하거나 쓰지 않습니다.

- `profiles`: `agent`, native 계정 경로 `home`, 사용자 표시 `label`, 실행 환경 `environment`를 지정합니다. 지원 agent는 `codex`와 `claude`입니다. Claude는 기본 `.claude` 환경만 지원하고, Codex profile 경로는 허용된 `.codex` 형식이어야 합니다.
- `projects`: 프로젝트 식별자·표시 이름·절대 또는 홈 상대 `root`·실행 환경을 지정합니다. 작업 경로가 여러 프로젝트 root에 속하면 가장 구체적인(긴) root가 적용됩니다.
- `environments`: 실행 환경의 label과 허용된 환경 변수만 지정합니다. 키는 `GH_CONFIG_DIR`, `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`, `GIT_CONFIG_NOSYSTEM`, `GIT_SSH_COMMAND`, `GIT_SSH`, `SSH_AUTH_SOCK`로 제한됩니다. 임의 키·환경변수 전체를 주입하는 기능이 아닙니다.
- 작업공간이 project root에 매칭되지 않으면 native profile의 `environment`를 사용하고, 지정이 없으면 `default`를 사용합니다. 새 실행 또는 기기 이전에서는 실제 출발 작업의 환경과 선택한 대상 profile의 환경 이름이 맞아야 합니다.
- 표시 label은 로그인 신원 검증 결과가 아닙니다. 설정에는 비밀값을 넣지 말고, 특히 SSH·Git 관련 경로와 명령은 사용자 권한으로 실행되는 설정으로 취급합니다.

`"version": 2` 파일은 위 필드에 더해 다음 선택 필드를 받습니다. 빠진 필드는 버전 1 동작 그대로이고, 형식이 틀리면 버전 1처럼 기동·수집·실행을 멈춥니다(fail closed).

- `environments.<g>`: `boundaryGroup`(경계 비교에 쓸 다른 그룹, 한 단계), `scope`·`description`(실행 설정 화면의 묶음 이름과 설명). 환경 변수 허용 키에 `CMUX_CODEX_HOOKS_DISABLED`가 추가됩니다(버전 1에서도 허용).
- `profileRules`: `[{agent, homePrefix, environment, label, suffixLabel, launchEnabled}]`. 목록에 없는 홈을 접두사로 분류합니다. 접두사는 이름 경계(`-`·`/`)에서만 맞고, 처음 맞는 규칙을 씁니다. `suffixLabel`이면 접두사 뒤 이름이 표시 이름이 됩니다.
- `profiles[]`: `placeholder`(폴더가 없어도 사용 불가로 표시), `project`(이 홈의 세션을 프로젝트에 연결), `title`(전체 표시 이름), `launchEnabled`(기본 `true`). `false`이면 기록 수집은 유지하고 보드의 새 CLI 실행·앱 서버 시작을 거부합니다. 명시 프로필 값이 규칙보다 우선하며 클라이언트가 보내는 `available` 값으로 우회할 수 없습니다. 별도로 설정한 `hide`·`excludeSuspended`는 계속 수집 범위에 적용됩니다.
- `projects[].match: "component"`: `root`를 폴더 이름 하나로 보고, 해석한 작업 경로의 어느 구성요소든 같으면 그 환경을 씁니다. 긴 root 매칭이 먼저이고, 이름표에는 쓰지 않습니다.
- `boundary`: `{agents, claude, priority}`. `agents`에 있는 대상 에이전트만 경계를 검사합니다(기본 둘 다). 빠진 에이전트는 원본 환경 변수로 실행합니다(`claude: "inherit-source"`). `priority` 그룹은 신호(원본 홈의 profile·규칙, 경로 구성요소·root project)가 하나라도 있으면 다른 판정과 이전받은 작업공간의 기록보다 먼저 적용되고, 이때 기록은 읽지 않습니다. 없으면 이전받은 작업공간은 기록만 따릅니다.
- `legacy.sourcePersonal`: `{"true": g, "false": g}`. `sourceEnvironment`가 없는 옛 이전 기록의 boolean을 읽기만 합니다. 둘 다 없거나 boolean이 아니면 거절합니다.
- `codexHomes`: `allowSymlinks`(링크 홈 수집), `excludeSuspended`(계정 정책의 중단 계정 `.codex-<a>`·`.codex-personal-<a>` 수집 제외), `requireMarker`(로그인·설정·소켓 파일이 있는 폴더만 실행 프로필로 표시), `hide`(쓰지 않는 홈 이름 목록. 수집과 실행 대상에서 모두 뺍니다).
- `agentRouter`: `{projectsFile, workspacesRoot, accountPolicy}`. 수집기의 프로젝트 이름표, 작업공간 루트, `.codex-router/<hash>` 홈의 (프로젝트, 계정) 이름표와 중단 계정 실행 정책에 씁니다. 계정 정책의 계정 이름·`suspended_accounts`만 사용하며 이메일 등 계정 값을 응답에 복사하지 않습니다. 중단 계정은 프로필을 남기되 실행 불가로 표시합니다. `excludeSuspended`를 켜지 않았다면 이 정책만으로 이전 기록을 숨기지 않습니다.
- `tmux`: `{titleOption, taskOption}`. 기존 tmux 세션의 사용자 옵션을 제목·작업으로 표시합니다.
- `transfer.agentConfig`: `"exclude-private"`(기본, `.claude`·`.codex*`의 개인 상태만 제외) 또는 `"exclude-all"`(이 이름의 폴더·파일 전체 제외). 내린 기기 간 이전의 작업공간 묶음 설정으로, 설정 검사만 유지합니다.
- `attachments.gitExclude`: 기본 `true`. `false`면 업로드 때 저장소의 `.git/info/exclude`를 쓰지 않습니다. Windows PC는 이 설정 파일을 읽지 않으므로 PC 세션의 첨부는 항상 추가를 시도합니다.
- `usage`: 보드 호스트의 사용량 도우미(`usage.py`). `provider: "helper"`, `resources`·`python`·`path`, Codex(`codex`, `codexHelper`, `codexAccounts: [{key, label}]`)·Claude(`claude`, `claudeHelper`) 중 하나 이상, `intervalSeconds`(기본 300)·`manualIntervalSeconds`(기본 20). 없으면 `/api/usage`는 404이고 화면은 사용량을 숨깁니다. 계정별 카드는 `accounts: [{id, kind, source, name, use, plan, note}]`로 켭니다. `source`는 `codex:<key>`·`claude:personal`·`claude:token`·`extra:<key>`(`accountsHelper`가 주는 계정)이고 `kind: "api"`는 값 없이 `note`만 보입니다. `/api/usage`에 `accounts`·`alerts`·`routes`가 더해지고 `providers`는 그대로입니다. 소비 속도는 상태 폴더의 `usage-history.jsonl`에 남긴 최근 48시간 기록으로만 계산하며(12시간 미만이면 계산하지 않음), `historyIntervalSeconds`를 주면 화면이 닫혀 있어도 그 간격으로 한 번씩 읽습니다. `routingLog`는 외부 프로그램이 새 세션의 계정을 고른 기록(JSON Lines의 `at`·`target`·`model`·`reason`)이며 읽기만 합니다. `creditHelper`·`creditAccount`(카드 `id`)·`creditIntervalSeconds`(1800 이상, 기본 1800)를 주면 계정의 웹 화면에만 나오는 크레딧을 그 카드의 `freeCredit`에 더합니다(`usage_credit.py`). 도우미의 `login`은 사용자가 직접 로그인할 창을 그 기기에 띄우며, 화면의 `로그인` 버튼(`POST /api/usage/credit-login`)만 부를 수 있습니다. 사람 확인 화면이 뜨면 멈추고, 상태 폴더의 `usage-credit.json`에는 금액·한도·초기화·읽은 시각과 상태만 둡니다. `deadlinesFile`은 끝나는 날이 있는 초기화 쿠폰·크레딧을 직접 적는 JSON 목록이며(`usage_deadlines.py`), 매번 다시 읽어 `/api/usage`의 `deadlines`로 보여 주기만 합니다.
  - `personalClaudeHelper`를 추가하면 별도 개인 로그인용 도우미(기존 Claude 도우미와 같은 인자·응답 형식)와 회사 토큰을 각각 조회합니다. 개인과 회사 중 조회에 실패한 계정에는 다른 로그인 값을 대입하지 않습니다. `claudeLabels`로 개인, 회사 순서의 표시 이름 두 개를 지정할 수 있습니다. 요약은 이 순서로 처음 조회된 값입니다.
- `hardware`: `{intervalSeconds, manualIntervalSeconds}`(기본 30·10초, 최소 30·5초). 켜면 맨 위 헤더(기기 연결 칩 옆)의 "기기" 칩과 창이 보드가 아는 모든 기기의 CPU·메모리·디스크·배터리·가동 시간을 보여 줍니다. 값은 `hardware.py`가 읽습니다. 보드 기기에서는 직접 실행하고, 원격 기기에는 수집기와 같은 방식으로 SSH stdin에 보내므로 원격에 파일을 남기지 않습니다. 맥은 커널 CPU tick·`vm_stat`·`pmset`·`kern.boottime`, Windows는 kernel32(GlobalMemoryStatusEx·GetSystemTimes·GetSystemPowerStatus·GetTickCount64)를 씁니다. CPU 사용률은 두 번 읽은 사이의 차이이고, 맥은 1분 평균 부하도 보여 줍니다. 화면이 열려 있을 때만 읽고, 실패한 기기는 마지막 값을 "이전 값"으로 남긴 채 간격을 늘립니다(최대 8배). 없으면 `/api/hardware`는 404이고 칩은 숨겨집니다. 기기 자신의 공통 모델 규칙 파일 `~/.config/agent-models/policy.json`이 있으면 `hardware.py`가 `agentPolicy`로 `revision`(sha256 앞 16자)·`modifiedAt`·`choices`와 에이전트별 정해 둔 값, `observed`에 적힌 곳에서 읽은 실제 값만 함께 보냅니다. 형식 검사는 `agent_models.py`에 있고, `hardware.py`는 혼자 SSH로 가므로 같은 검사 코드를 표시 사이에 그대로 품습니다(시험이 두 사본이 같은지 확인). 기기에서는 틀린 에이전트를 빼고 잘못 적힌 읽을 곳은 그 칸만 표시하며 위치를 `problems`로 보냅니다. 보드는 형식이 맞는 에이전트만 다시 남기고, 실제 모델이 정해 둔 모델과 다르면 `mismatch: true`(대체 모델이어도 마찬가지), 그중 대체 모델(`fallback`)과 같으면 `usingFallback: true`, 마지막 실행 시각은 `observedAt`(epoch 초)으로 붙입니다. 실제 값은 값·JSON·파일 끝부분 정규식으로만 읽고 SQLite 관측은 지원하지 않습니다. 기기 정보를 먼저 읽고, 관측은 칸마다 1.5초(daemon 스레드)와 시작 후 10초 마감 안에서만 해 보드의 20초 제한 전에 JSON을 냅니다(`docs/setup.md`).

- `launcher`: `{command, label, cwd}`. 목록의 "새 세션"이 이 기기의 터미널에서 여는 실행 명령입니다. `command[0]`은 절대 경로나 `~/` 경로이고, `label`(기본 "새 세션")은 화면 이름, `cwd`(기본 홈 폴더)는 시작 폴더입니다. 보드는 명령을 열기만 하고, 프로젝트·에이전트·계정 선택과 그 검사는 실행 명령이 맡습니다. 새 세션 시트의 **실행 설정**(기본·빠르게·최대, 이 브라우저에 기억)을 고르면 Windows가 아닌 기기의 실행 명령에 환경 변수 `SESSIONHOLIC_LAUNCH_PRESET` 하나(JSON)를 더 넘깁니다. 빠르게는 `{"claude":{"model":"sonnet","effort":"medium"}}`, 최대는 `{"claude":{"model":"opus","effort":"max"}}`입니다. Codex는 기기 설정 그대로 시작합니다. 설정 덮어쓰기(`-c`)로 시작한 Codex 대화는 공유 앱 서버를 쓰지 않아 보드가 그 대화를 읽고 보낼 수 없기 때문입니다. 보드가 프리셋 이름을 확인하고(원격 Mac에는 `new-session --preset <이름>` 인자로 보내 그 기기의 도우미가 변수로 바꿈), 실행 명령이 값을 다시 확인해 그 에이전트의 모델·effort 옵션으로 씁니다. 권한은 프리셋에 없고(실행 명령의 정책 그대로), 이 변수를 모르는 실행 명령은 무시합니다. Windows 기기의 선택지에는 넘기지 않으며, 새 세션을 열 수 있는 기기가 PC뿐이면 실행 설정을 보이지 않습니다. 터미널 제목의 " · 빠르게" 같은 표시는 보낸 설정이고, 적용 여부는 실행 명령에 달려 있습니다. 원격 기기는 그 기기의 설정으로 실행하며, 환경 변수는 일반 터미널 변수(`PATH`·`LANG`·`TERM` 등과 사용자의 `SSH_AUTH_SOCK`)와, 실행 설정을 골랐을 때의 프리셋 변수(같은 문단 뒤쪽 설명)만 넘깁니다. 실행 명령이 `  1. 이름` 줄과 `선택:` 같은 입력 줄로 번호 메뉴를 보이면, 화면은 그 메뉴를 버튼으로 보여 주고 누르면 번호와 Enter를 입력합니다. 없으면 "새 세션"은 숨겨집니다. Windows 기기는 원격 설정 파일을 읽지 않고 보드의 `hosts.json` 항목에 `launcher: {label, choices: [{label, command, cwd}]}`(1~12개)를 둡니다. `command[0]`과 `cwd`는 드라이브 문자로 시작하는 PC 경로이고, 인자에는 큰따옴표·제어 문자를 쓸 수 없습니다(PowerShell 5.1이 바꿔 전달함). 보드는 이 값만 PowerShell 번호 메뉴로 만들어 SSH 터미널에서 열고, 선택지가 하나면 바로 실행합니다. 이 임의 실행 명령 내부의 계정 정책은 명령 자체가 책임지며 보드의 `launchEnabled` 설정을 자동 주입하지 않습니다.

새 세션 터미널과 이후 나타난 native 대화를 시각으로 짝짓는 기존 경로는 `linkConfidence: "estimated"`입니다. 보드에서 실행 버튼을 누른 사실만으로 그 native 대화를 직접 시작으로 확정하거나 목표를 자동 연결하지 않습니다. 외부 라우터가 launch ID와 native session ID를 정확하게 기록하더라도 보드 터미널 요청과 그 launch ID를 연결하는 계약은 별도로 필요하며 현재 지원하지 않습니다.

Codex·Claude 실행이나 등록된 기기에서 명령 또는 셸을 실행하는 SSH가 확인된 뒤에 추정 연결합니다. Windows는 실행 당시 선택지가 하나였다고 기록된 터미널만 이 방식으로 연결합니다. 다중 선택 메뉴는 같은 PC의 후보 중복 판단에 포함하며, 선택 완료 확인은 후속 작업입니다.
macOS에서 직접 실행한 Codex·Claude 아래에 다른 CLI나 SSH가 보이면 자동 추정 연결을 보류합니다. SSH는 대상 앞에 허용 목록의 플래그와 단순한 `-o Key=Value` 옵션만 있고 대상 직후에 옵션이 없을 때 추정 연결합니다. 프로그램 관측이 보류돼도 이미 저장된 추정 연결은 유지합니다.
실행을 아직 확인하지 못한 터미널은 같은 기기의 후보 중복 판단에만 포함합니다. 목적지가 확인되지 않은 SSH는 다른 등록 기기의 후보 중복 판단에만 포함합니다. 보드가 실행 중인 기기는 터미널 생성 시각부터 후보를 찾고 다른 기기는 30초의 시계 오차를 허용하며, 확인된 실행과 어긋난 추정 연결은 지워 다음 조회 때 다시 찾습니다.
가장 이른 미사용 후보가 다른 터미널과 겹치면 `linkHold`를 저장합니다. 이후 경쟁 터미널이 사라지거나 보드가 재시작돼도 해당 새 세션의 자동 추정 연결은 계속 보류합니다.
추정 연결을 해제한 조회에서는 최신 목록으로 후보를 다시 계산해 겹친 경우의 보류를 기록하고, 새 추정 연결은 다음 조회로 미룹니다.

기기 목록·SSH 별칭과 HTTP 서버 실행 옵션은 설치 안내의 예시 설정을 따릅니다. 외부 주소, 호스트, 계정, 토큰을 코드나 문서 예시에 고정하지 않습니다.

## 상태 보관

목표와 변경 이력, 세션 캐시, 읽은 대화, terminal 등록, 요청 중복 방지 기록, 이전 진행 기록은 사용자의 지정 상태 디렉터리에 보관됩니다. 목표는 보관해도 파일에서 삭제되지 않습니다. 첨부 파일은 실행 호스트의 실제 작업 디렉터리 아래 `.sessionholic-attachments/`에 저장되며, 이전 파일 선택에 포함될 수 있습니다. 데이터는 계정 간이나 기기 간에 자동 동기화되지 않습니다.
