# 가족 식단 알리미

**초등·미취학 자녀를 둔 맞벌이 부모의 일주일 식단과 장보기 계획을 준비하는 비서입니다.**

- 퇴근길마다 냉장고에 뭐가 있는지, 뭘 살지, 가족이 뭘 잘 먹는지 다시 생각해야 합니다.
- 일요일 **21:00**에 이미 정한 끼니를 묻고 7일치 아침·저녁과 장보기 초안을 준비합니다. 월~금 아침은 조리 10분 이내이며 매일 아침 2분짜리 늦잠 세트를 둡니다.
- 승인된 메뉴는 주말을 포함해 서울 시간 **17:30**에 오늘 저녁, **22:00**에 다음 날 아침을 안내합니다. 이미 정한 끼니에는 새 제안을 보내지 않습니다.
- **07:30**에는 고른 아침 메뉴와 조리 순서를 다시 알립니다. 답이 없으면 전날 보낸 제안과 버튼을 다시 보여 줍니다. 건너뛰기를 골랐거나 전날 제안이 없으면 보내지 않습니다.
- 필요한 재료만 승인해 장보기 목록에 담습니다. 글로 고친 취향은 **기억하기**를 눌러 다음 끼니에 반영합니다.

## 1. 바로 해 보기

Python 3.11 이상과 macOS 또는 Linux 셸에서 저장소 루트로 이동합니다. **가입, API 키, Discord 연결 없이** 체험과 재생을 할 수 있습니다.

**홈페이지 체험** — 설치 없이 아래 명령으로 실행합니다.

```sh
python3 -m meal_alert.demo_web
```

[로컬 홈페이지](http://127.0.0.1:8000/)에서 **오늘 저녁 제안 받아보기 → 왜 이 메뉴? → 이대로 할게요 → 담기**를 눌러 보세요. **왜 이 메뉴?**의 근거는 아래 실행 기록에서 가져옵니다. 끝나면 서버 터미널에서 Ctrl+C를 누릅니다.

**실행 기록 재현** — 저장소 루트에서 다음 두 줄을 실행합니다. 최초 의존성 다운로드에는 인터넷이 필요합니다.

```sh
python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt
trace_dir="$(mktemp -d)" && .venv/bin/python -m meal_alert export-traces --output-dir "$trace_dir" && diff -r docs/reference/replay-traces "$trace_dir"
```

재생 성공 메시지 뒤에 `diff` 출력이 없으면 7건의 Markdown·JSON 파일 14개가 모두 일치합니다. 원본 기록은 그대로 유지됩니다.

측정 환경은 macOS와 Python 3.15.2입니다. 새 가상환경 설치(패키지 캐시 없이) 14초, Chrome 체험(자동 클릭) 7초, 기록 재생·비교 7초가 걸렸습니다. Python 설치와 저장소를 내려받는 시간은 제외했습니다. 다운로드 속도와 기기에 따라 달라집니다.

## 2. Deep Agents가 하는 일

```mermaid
flowchart TD
    A["일요일 질문 또는 첫 주간 계획 명령"] --> D["Deep Agents 그래프"]
    D --> E["read_week_context · 확정 끼니, 승인 장보기, 취향"]
    E --> D
    D --> F["앱에서 구조화된 메뉴 검증"]
    F -->|실패| G["이유를 기록하고 보류"]
    F -->|통과| H["7일 메뉴와 장보기 초안"]
    H -->|계획 승인| I["앱에서 계획 저장"]
    I -->|장보기 승인| J["앱에서 목록과 재고 반영"]
    I --> K{"기존 알림 시각에 보낼 끼니인가?"}
    K -->|계획 메뉴| L["승인 메뉴 안내"]
    K -->|이미 정한 끼니나 외식| M["발송 없이 사유 기록"]
```

- `create_deep_agent`로 주간 계획 그래프를 구성합니다. `read_week_context`는 겹치는 계획의 확정 끼니, 장보기에서 승인한 재료와 선호를 제공합니다. 기존 개별 제안 재생은 `read_household`를 사용합니다.
- 구조화한 응답은 메뉴, 이유, 조리 시간, 순서, 재료를 담습니다. 앱은 읽기 도구 호출을 확인하고 필수 필드, 중복, 평일 아침 10분 제한을 검증합니다. 07:30 리마인드에는 모델을 호출하지 않습니다.
- 앱이 Discord 응답을 확인하고 장보기, 장기 취향, 글로 요청한 일정·재고 변경을 로컬에 저장합니다. 각 변경에는 해당 사용자의 별도 승인이 필요합니다.

## 3. 실행 기록

가상 입력과 모의 모델 응답으로 실제 Deep Agents 그래프와 읽기 도구를 실행합니다. Discord 발송은 모의로 처리합니다. 각 기록에는 이벤트, 읽은 근거, 도구 호출, 행동 또는 보류 사유가 들어 있습니다.

| 사례 | 한 줄 결과 | 기록 |
|---|---|---|
| 행동 | 재고로 감자 수프를 제안했고 사용자가 메뉴를 확정했습니다. | [Markdown](docs/reference/replay-traces/01-action.md) · [JSON](docs/reference/replay-traces/01-action.json) |
| 장보기 승인 | 사용자 승인 뒤 우유를 장보기 목록에 추가했습니다. | [Markdown](docs/reference/replay-traces/02-shopping-approved.md) · [JSON](docs/reference/replay-traces/02-shopping-approved.json) |
| 장보기 거절 | 필요한 우유를 알려 주고, 거절을 받아 목록을 유지했습니다. | [Markdown](docs/reference/replay-traces/03-shopping-declined.md) · [JSON](docs/reference/replay-traces/03-shopping-declined.json) |
| 보류 | **오늘은 안 해요** 응답 뒤 추가 알림을 보내지 않았습니다. | [Markdown](docs/reference/replay-traces/04-deferred.md) · [JSON](docs/reference/replay-traces/04-deferred.json) |
| 일정에 따른 침묵 | 버섯죽으로 이미 정한 끼니에는 모델 호출과 발송이 없었습니다. | [Markdown](docs/reference/replay-traces/05-silence.md) · [JSON](docs/reference/replay-traces/05-silence.json) |
| 취향 반영 | 글 답장과 **기억하기**를 반영해 22:00에 브로콜리를 별도 접시에 담는 다음 날 아침 메뉴를 제안했습니다. | [Markdown](docs/reference/replay-traces/06-preference.md) · [JSON](docs/reference/replay-traces/06-preference.json) |
| 글로 정한 끼니의 침묵 | 먼저 글로 알려 준 일정을 확인했고, 저녁 시각에는 메뉴 제안을 보내지 않았습니다. | [Markdown](docs/reference/replay-traces/07-text-planned-silence.md) · [JSON](docs/reference/replay-traces/07-text-planned-silence.json) |

## 4. 기존 자산과 새로 만든 범위

- **기존 자산** — LangChain Deep Agents와 LangChain의 구조화 응답, Pydantic 검증, Discord API와 `discord.py`, OpenAI 모델 연결 라이브러리, Python과 SQLite를 사용했습니다. 홈페이지는 Python 표준 라이브러리와 HTML·CSS·JavaScript로 동작합니다.
- **대회 기간에 새로 만든 것** — 끼니 이벤트와 아침 리마인드, 재고·취향 읽기 도구, 메뉴 검증과 장보기 계산, Discord 확인 흐름, 취향·일정·재고 저장, 판단 기록, 가상 데이터와 재생 도구, 키 없는 홈페이지 체험을 구현했습니다.

## 5. 알려진 한계

- 제출용 기록의 모델 응답과 Discord 발송은 모의 재생입니다. 실제 모델의 정확도나 운영 성능은 이 기록으로 측정하지 않았습니다.
- 사진에서 재고를 자동 인식하는 기능은 없습니다. 사용자가 기록한 재고를 읽습니다.
- 글로 받은 일정·재고 변경은 정해진 문장 규칙으로 해석합니다. 낯선 표현이나 한 문장에 여러 변경을 담은 경우는 놓칠 수 있어 다시 묻습니다.
- 실사용 평가는 한 가족을 기준으로 진행했습니다.
- 조리 시간은 모델 추정치입니다. 월~금 아침 후보가 10분을 넘으면 보류합니다.
- 장보기 목록은 로컬에 저장합니다. 주문이나 결제 기능은 없습니다.

## 6. 운영 설정

실전 알림을 사용할 때는 [Discord 개발자 포털](https://discord.com/developers/applications)에서 봇을 만들고 비공개 텍스트 채널에 **채널 보기**와 **메시지 보내기** 권한을 부여합니다.

1. **Bot → Privileged Gateway Intents → Message Content Intent**를 켭니다. [Discord 안내](https://docs.discord.com/developers/events/gateway#message-content-intent)
2. Discord의 **사용자 설정 → 고급 → 개발자 모드**를 켜고 알림 채널 ID와 알림을 승인할 사용자 ID를 확인합니다.
3. 실행 호스트에 `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `DISCORD_OWNER_ID`, 모델 키를 설정합니다. 아래 OpenAI 예는 `OPENAI_API_KEY`가 필요하며 실제 호출에 제공자 요금이 발생할 수 있습니다. 키는 호스트의 비밀 관리 기능으로 주입합니다.
4. 저장소 밖의 비공개 디렉터리에 `household.json`과 운영 DB를 둡니다. 주간 계획을 처음 쓸 때 `{"preferences": []}`로 시작할 수 있습니다. 선호에서 아이는 첫째·둘째로 적습니다. 해당 디렉터리의 절대 경로를 `MEAL_DATA_DIR`로 지정합니다.

`MEAL_MODEL`은 `openai:`, `anthropic:`, `google_genai:` 중 하나로 시작하고 해당 제공자의 키를 사용합니다. 1절에서 의존성을 설치한 뒤 다음 명령을 실행합니다.

```sh
export MEAL_MODEL='openai:gpt-5-mini'
.venv/bin/python -m meal_alert check --data-dir "$MEAL_DATA_DIR"
.venv/bin/python -m meal_alert run --data-dir "$MEAL_DATA_DIR"
```

- `check`는 로컬 설정을 확인합니다. 실전 알림을 받으려면 예정 시각에 봇이 연결돼 있어야 합니다. 같은 DB에 연결하는 봇은 한 개만 실행합니다.
- 알림 채널에서 `오늘 저녁은 카레로 정했어요`, `매주 월요일 저녁에 외식해요`, `주먹밥 키트 있어요`처럼 한 건씩 알려 줄 수 있습니다. 반복 일정 해제와 재고 빼기도 확인 뒤에 반영합니다.
- `history`로 로컬 판단 근거를, `shopping`으로 승인 목록을 확인합니다. 재생에 사용한 DB를 보려면 `--replay`를 붙입니다.

## 7. 개별 재생과 테스트

```sh
replay_dir="$(mktemp -d)"
.venv/bin/python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario approve --data-dir "$replay_dir"
.venv/bin/python -m meal_alert history --replay --data-dir "$replay_dir"
.venv/bin/python -m meal_alert shopping --replay --data-dir "$replay_dir"
.venv/bin/python -m unittest discover -s tests
```

다른 시나리오와 명령 옵션은 `.venv/bin/python -m meal_alert replay --help`에서 확인할 수 있습니다. 홈페이지의 대체 메뉴와 **이번만** 기록은 다음 명령으로 다시 만듭니다.

```sh
.venv/bin/python -m meal_alert.demo_data
```

토요일 07:30 리마인드를 세 가지 전날 응답으로 재생합니다. 각 명령은 금요일 22:00 제안부터 시작하고 별도 데이터 디렉터리를 사용합니다.

```sh
for scenario in reminder-accepted reminder-unanswered reminder-skipped; do
  .venv/bin/python -m meal_alert replay --at 2026-12-19T07:30:00+09:00 --scenario "$scenario" --data-dir "$(mktemp -d)"
done
```

## 8. 끼니별 시험 기록 초안

운영 호스트에서 먹는 날의 날짜를 지정하면 판단 기록을 읽어 Markdown 표를 출력합니다. 전날 밤 아침 제안과 당일 리마인드는 같은 아침 행에 반영됩니다.

```sh
.venv/bin/python -m meal_alert trial-draft --date 2026-12-16 --data-dir "$MEAL_DATA_DIR"
```

- 표는 제안 메뉴명과 채택·수정·거절, 장보기 승인 여부, 보류·침묵을 요약합니다. 메뉴명은 줄바꿈을 정리해 최대 40자로 표시합니다. 가족 원문, Discord ID와 모델의 설명은 표에 옮기지 않습니다.
- 운영 DB는 읽기 전용으로 열고, 해당 날짜에 끼니 기록이 없으면 `기록 없음`을 출력합니다. `배운 것` 칸과 Claude 비교는 시험 담당자가 채웁니다.
- 재생으로 만든 DB를 쓰려면 `--replay`를 붙이고 재생에 사용한 데이터 디렉터리를 지정합니다.

## 9. 첫 주간 계획과 변경 재생

운영 호스트에서 모델과 `MEAL_DATA_DIR`을 설정한 뒤 이 한 줄을 실행합니다. 12-17~12-23의 계획에 12-17 아침 유부초밥과 12-18 저녁 짜장밥이 고정됩니다.

```sh
.venv/bin/python -m meal_alert weekly-plan --start 2026-12-17 --fixed-breakfast '2026-12-17=유부초밥' --fixed-dinner '2026-12-18=짜장밥' --data-dir "$MEAL_DATA_DIR"
```

Discord의 주간 계획과 장보기 메시지에서 각각 **승인**을 누릅니다. **수정**을 누르면 입력 창이 열립니다. 계획에서는 날짜와 끼니, 바꿀 메뉴를 적고 장보기에서는 `빼기: 우유, 추가: 두부`처럼 적으면 새 초안을 보냅니다. 글로 `승인 3`, `주간계획승인3`, `장보기도 승인`처럼 답할 수도 있습니다. 계획을 승인하면 끼니 알림에 반영되고, 장보기를 승인한 품목은 재고로 계산합니다. 일요일 21:00에 묻는 질문에 답이 없으면 21:30에 초안을 준비합니다.

- Discord 주간 알림은 날짜별 메뉴와 레시피 검색 링크, 메뉴별 장보기와 합친 목록을 보여 줍니다. 저장된 수량이 없으면 양 확인이 필요하다고 표시합니다.
- 확인한 냉장·냉동 재료와 기본 양념·주식은 구매 후보에서 제외합니다. `pantry.staples`로 기본 목록을 바꾸고, `pantry.confirmed_on`에 재료별 확인 날짜를 기록할 수 있습니다. 추정 재고와 7일을 넘긴 확인 재고는 **집에 있나요?**에 표시합니다.
- 정해진 아침은 `--fixed-breakfast 2026-12-17=유부초밥`처럼 지정합니다. 정해진 끼니에는 새 제안이나 07:30 아침 재알림을 보내지 않습니다.
- 기존 주간 계획을 새 형식으로 한 번 다시 보낼 때는 `.venv/bin/python -m meal_alert weekly-resend --data-dir "$MEAL_DATA_DIR"`로 발송 대기열에 등록합니다. 초안 번호를 지정하려면 `--draft-id <번호>`를 붙입니다. 승인 상태와 계획 번호를 유지하고, 승인 대기 중인 메시지에 **승인**과 **수정**을 붙입니다. 실행 중인 Discord 봇이 대기열을 전송합니다. 가상 데이터는 `--replay`로 재생 DB에만 등록합니다.

같은 첫 계획을 키 없이 보려면 아래 명령을 실행합니다. 출력은 별도 가상 데이터 디렉터리에 기록됩니다.

```sh
.venv/bin/python -m meal_alert weekly-plan --replay --start 2026-12-17 --fixed-breakfast '2026-12-17=유부초밥' --fixed-dinner '2026-12-18=짜장밥' --data-dir "$(mktemp -d)"
```

가상 계획의 빵 구매, 금요일 외식, 지정 메뉴 재배치를 서로 독립적으로 재생합니다. 출력의 판단 기록에 변경한 끼니, 장보기 날짜와 외식 알림을 보류하는 이유가 나옵니다.

```sh
for change in '빵 사 왔어' '금요일 저녁 외식' '목요일 저녁은 유부초밥'; do
  .venv/bin/python -m meal_alert weekly-plan --replay --start 2026-12-17 --change-on 2026-12-17 --change "$change" --data-dir "$(mktemp -d)"
done
```

## 10. 노션 주간 계획 보드

보드를 연결하면 승인한 계획을 날짜와 끼니로 맞춰 씁니다. 약 5분마다 `read_board`로 칸과 댓글을 읽습니다. 담당자가 있거나 외식으로 표시되면 해당 끼니의 알림을 쉬고 이유를 기록합니다. 첫째·둘째 반응은 다음 계획에 쓰고, 체크된 행의 구매 재료는 재고 판단에 반영합니다.

- 장보기에서 `계란`, `달걀`, `삶은 달걀`은 `달걀`로 묶습니다. `요거트`와 `플레인 요거트`는 각각 표시합니다. 레시피에는 원래 재료명을 표시합니다.
- 가족이 바꾼 담당·반응·장보기 값을 보존합니다. 읽기가 실패하면 마지막으로 읽은 값을 쓰고 Discord로 알립니다.
- 댓글로 알림을 쉬거나 반응을 반영하려면 등록한 가족 계정이 작성해야 합니다. 해석이 불확실하면 댓글 원문을 옮기지 않고 Discord로 한 번 확인합니다.

아래 명령은 키 없이 가상 보드 쓰기, 칸·댓글 변경, 발송 분기와 읽기 실패를 재생합니다.

```sh
board_replay_dir="$(mktemp -d)"
.venv/bin/python -m meal_alert board-replay --data-dir "$board_replay_dir"
.venv/bin/python -m meal_alert history --replay --data-dir "$board_replay_dir"
```

운영 호스트에는 내부 연결의 토큰을 `NOTION_TOKEN`, `주간 계획`의 데이터 소스 ID를 `NOTION_DATA_SOURCE_ID`로 설정합니다. 댓글을 반영할 가족 계정 ID는 `NOTION_BOARD_MEMBER_IDS`에 쉼표로 구분해 설정합니다. 값은 호스트의 비공개 환경 파일에 둡니다. [노션 데이터 소스 ID 확인 방법](https://developers.notion.com/guides/get-started/upgrade-guide-2025-09-03)

## 11. 카카오톡 알림

- 주간 계획 승인 시 끼니별 메뉴, 승인 날짜까지 필요한 장보기 후보, 노션 보드 버튼을 보냅니다. 22:00에는 다음 날 아침을, 07:30과 17:30에는 당일 아침과 저녁을 보냅니다. 끼니 알림에 조리 시간과 순서가 포함됩니다. 기본 텍스트 템플릿의 200자 한도에 맞춰 긴 내용은 여러 메시지로 나뉩니다. [카카오 메시지 템플릿](https://developers.kakao.com/docs/ko/message-template/default#text)
- 끼니 시각에 노션 보드의 담당을 확인하고 해당 담당에게 보냅니다. 보드를 읽지 못했거나 외식이거나 수신자를 특정할 수 없는 담당 댓글은 보류합니다. 07:30 카카오 알림의 담당과 메뉴는 그 시점의 보드와 승인 계획을 따릅니다. 전날 Discord에서 건너뛰면 그 아침도 보류합니다.
- 실전에서는 본인 계정의 나와의 채팅방으로 보냅니다. 배우자는 가상 재생에 등장하고, 실전에서는 기존 부부 단톡방에 고정한 보드 링크를 사용합니다.
- 발송 또는 토큰 갱신이 실패하면 Discord에 알리고 해당 카카오 알림의 남은 내용을 건너뜁니다. 재시작 시 발송 여부가 불명확하거나 유효 시각을 넘긴 알림은 다시 보내지 않습니다. 결정과 실제로 전송된 내용은 로컬 판단 기록에 남습니다.

### 카카오 연결 설정

1. 카카오 앱에 카카오 로그인을 켜고 **카카오톡 메시지 전송** 동의 항목(`talk_message`)을 설정합니다. 카카오 로그인 **Redirect URI**에 `http://localhost:8765/kakao/callback`을 그대로 등록합니다. **제품 링크 관리 → 웹 도메인**에 노션 보드 주소의 호스트와 레시피 검색 버튼용 `www.10000recipe.com`을 등록합니다. [카카오 나에게 보내기](https://developers.kakao.com/docs/ko/kakaotalk-message/rest-api#send-me) · [카카오 로그인 REST API](https://developers.kakao.com/docs/ko/kakaologin/rest-api)
2. 맥미니의 저장소 밖에 카카오 전용 `.env` 파일을 만들고 `chmod 600`으로 권한을 맞춥니다. 처음에는 `KAKAO_REST_API_KEY` 한 줄만 적으면 됩니다. 앱에서 클라이언트 시크릿을 사용하면 `KAKAO_CLIENT_SECRET`도 적습니다.
3. 맥미니 화면에서 아래 명령을 실행하고, 열린 브라우저에서 카카오 로그인과 동의를 누릅니다. 도우미가 state를 확인한 뒤 `KAKAO_ACCESS_TOKEN`과 `KAKAO_REFRESH_TOKEN`을 같은 파일에 저장하고 다른 줄은 그대로 둡니다. 화면에는 `저장했습니다.`만 나오고 키·코드·토큰은 출력하지 않습니다. 5분 안에 동의하지 않으면 저장하지 않고 끝납니다. `--test-send`를 붙이면 저장 뒤 본인 카카오톡으로 시험 메시지를 한 통 보냅니다(`KAKAO_BOARD_URL` 필요).

   ```sh
   KAKAO_ENV_FILE=/절대/경로/.env KAKAO_BOARD_URL=https://노션-보드-주소 .venv/bin/python -m meal_alert kakao-login --test-send
   ```

4. 기존 Discord와 노션 연결을 설정한 실행 호스트에서 `KAKAO_ENV_FILE`에 비공개 파일의 절대 경로를, `KAKAO_BOARD_URL`에 공유할 노션 보드의 HTTPS 주소를 지정합니다. 운영 명령은 6절과 같습니다. 이 두 설정을 생략한 환경은 Discord 경로만 실행합니다. 이후 토큰 갱신으로 받은 값도 이 파일에 저장됩니다.

### 키 없는 재생

```sh
kakao_replay_dir=$(mktemp -d)
.venv/bin/python -m meal_alert kakao-replay --data-dir "$kakao_replay_dir"
.venv/bin/python -m meal_alert history --replay --data-dir "$kakao_replay_dir"
.venv/bin/python -m meal_alert kakao-replay --data-dir "$(mktemp -d)" --failure send
.venv/bin/python -m meal_alert kakao-replay --data-dir "$(mktemp -d)" --failure refresh
```

## 12. 모델 호출 실패 재생

모델 호출에 실패하면 이벤트별로 90초 뒤 한 번만 다시 시도합니다. 두 번 모두 실패하면 Discord와 설정된 본인 카카오에 한 줄로 알립니다. 문제 종류만 판단 기록에 남깁니다. 카카오 발송 실패는 판단 기록에 남고 Discord 안내는 한 번만 보냅니다. Gemini는 SDK 요청 횟수를 1회, OpenAI·Anthropic은 SDK 재시도 횟수를 0회로 설정합니다.

```sh
.venv/bin/python -m meal_alert model-failure-replay --scope meal --scenario recovered --data-dir "$(mktemp -d)"
.venv/bin/python -m meal_alert model-failure-replay --scope week --scenario failed --data-dir "$(mktemp -d)"
.venv/bin/python -m meal_alert model-failure-replay --scope meal --scenario kakao-failed --data-dir "$(mktemp -d)"
```
