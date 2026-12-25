# 가족 식단 알리미

**맞벌이 부모가 아이의 일주일 아침·저녁과 장보기를 함께 정하고, 바뀐 일정과 아이 반응을 다음 계획에 반영하는 식단 비서입니다.**

- 일요일 **21:00**에 이미 정한 끼니를 묻고 7일치 계획과 장보기 초안을 준비합니다. 평일 아침은 조리 10분 이내이고, 매일 아침에 2분짜리 늦잠 세트를 둡니다.
- Discord에서 계획을 **승인**하거나 **수정**합니다. 장보기는 별도 승인으로 담습니다. 승인 계획은 날짜·끼니별로 Notion 보드에 공유할 수 있습니다.
- 이미 정했거나 외식하는 끼니는 새로 제안하지 않습니다. 담당이 있는 끼니는 채널별 수신 규칙을 적용합니다. 아이 반응은 다음 주 계획의 입력으로 씁니다.

## 1. 바로 해 보기

Python 3.11 이상과 macOS 또는 Linux 셸에서 저장소 루트로 이동합니다. **가입, API 키, Discord 연결 없이** 체험과 재생을 할 수 있습니다.

**주간 실행 기록 재현** — 저장소 루트에서 다음 두 줄을 실행합니다. 최초 의존성 다운로드에는 인터넷이 필요합니다.

```sh
python3 -m venv .venv && .venv/bin/python -m pip install -r requirements.txt
trace_dir="$(mktemp -d)" && .venv/bin/python -m meal_alert export-traces --output-dir "$trace_dir" && diff -r docs/reference/replay-traces "$trace_dir"
```

재생 성공 메시지 뒤에 `diff` 출력이 없으면 저장소의 Markdown과 JSON이 모두 일치합니다. 주간 계획 사례 6건과 개별 끼니 체험용 사례 7건을 함께 다시 만듭니다.

- 의존성이 설치된 macOS·Python 3.15 환경에서 기록 재생과 파일 비교는 약 2초 걸렸습니다. 저장소 다운로드와 환경 설치는 이 시간에 포함하지 않았습니다.

**개별 끼니 홈페이지 체험** — 설치 없이 아래 명령으로 실행합니다.

```sh
python3 -m meal_alert.demo_web
```

로컬 홈페이지에서 **오늘 저녁 제안 받아보기 → 왜 이 메뉴? → 이대로 할게요 → 담기**를 누르면 기존 개별 끼니 흐름을 볼 수 있습니다. 판단 근거는 이 흐름의 실행 기록에서 읽습니다. 끝나면 서버 터미널에서 Ctrl+C를 누릅니다. [로컬 홈페이지](http://127.0.0.1:8000/)

## 2. Deep Agents가 하는 일

```mermaid
flowchart TD
    A["일요일 질문 또는 수동 주간 계획"] --> B["Deep Agents 주간 계획 그래프"]
    B --> C["read_week_context · 확정 끼니, 재고, 아이 반응"]
    C --> B
    B --> D{"앱의 구조화 응답 검증"}
    D -->|실패| E["사유 기록 · 보류"]
    D -->|통과| F["Discord에 7일치 계획과 장보기 초안"]
    F -->|수정| G["입력 창 · 기존 메뉴 재배치 · 새 초안"]
    G --> F
    F -->|계획 승인| H["계획 저장 · Notion 보드 공유"]
    H -->|별도 장보기 승인| I["목록과 재고에 반영"]
    H --> J{"예약 시각 · 끼니와 담당 확인"}
    J -->|안내 대상| K["조리 순서와 레시피 검색 링크 안내"]
    J -->|외식·확정·담당으로 보류| L["발송하지 않은 이유 기록"]
    H --> M["보드의 아이 반응"]
    M --> C
```

- Deep Agents는 `read_week_context`로 이번 주 확정 끼니, 재고·승인 장보기, 아이 반응을 읽고 아침·저녁을 구성합니다.
- 앱은 읽기 도구 호출과 끼니 누락과 중복, 평일 아침 10분 제한을 확인합니다. 판단 근거, 승인, 보류 사유를 로컬에 기록합니다.
- 편집과 승인, 예약 발송은 앱이 처리합니다. 서울 시간 **17:30** 저녁, **22:00** 다음 날 아침, **07:30** 아침 리마인드의 조건을 확인하고 채널별 수신 규칙을 적용합니다.

## 3. 실행 기록

승인, 보류, 수정부터 다음 계획 반영까지 가상 가족으로 재생합니다. 각 기록의 첫 줄에서 입력과 결과를 읽고 JSON에서 도구 호출과 판단 기록을 확인할 수 있습니다.

| 심사 항목 | 가상 사례 | 기록 |
|---|---|---|
| 실제 유용성 (30) | 이미 정한 끼니를 반영한 7일 계획을 준비하고, 승인으로 활성화합니다. | [Markdown](docs/reference/replay-traces/08-weekly-approved.md) · [JSON](docs/reference/replay-traces/08-weekly-approved.json) |
| 판단 정확성 (25) | 보드에 담당이 있는 끼니의 Discord 알림을 보류합니다. | [Markdown](docs/reference/replay-traces/09-assigned-silence.md) · [JSON](docs/reference/replay-traces/09-assigned-silence.json) |
| 작업 완수 (20) | 외식을 반영해 기존 메뉴를 옮기고 장보기 날짜를 다시 계산합니다. | [Markdown](docs/reference/replay-traces/10-away-rescheduled.md) · [JSON](docs/reference/replay-traces/10-away-rescheduled.json) |
| 통제·추적 (10) | 장보기 수정에서 뺀 재료를 구매 대상에서 제외합니다. | [Markdown](docs/reference/replay-traces/11-weekly-shopping-declined.md) · [JSON](docs/reference/replay-traces/11-weekly-shopping-declined.json) |
| 개인화 (15) | 아이 반응을 읽고 다음 주 계획에 반영합니다. | [Markdown](docs/reference/replay-traces/12-child-feedback.md) · [JSON](docs/reference/replay-traces/12-child-feedback.json) |
| 통제·추적 (10) | 수정 버튼의 입력 창으로 바꾼 끼니를 확인하고 새 초안을 승인합니다. | [Markdown](docs/reference/replay-traces/13-weekly-button-edit.md) · [JSON](docs/reference/replay-traces/13-weekly-button-edit.json) |

개별 끼니 체험에서 장보기를 명시적으로 거절하면 구매 목록이 비어 있습니다. [장보기 거절 Markdown](docs/reference/replay-traces/03-shopping-declined.md) · [JSON](docs/reference/replay-traces/03-shopping-declined.json)

### LangSmith 제출용 실행

맥미니의 비공개 `secrets.env`에 `LANGSMITH_API_KEY`와 `LANGSMITH_PROJECT_ID`를 설정합니다. `LANGSMITH_PROJECT_ID`에는 LangSmith에서 추적 프로젝트를 열었을 때 주소의 `/projects/p/` 뒤에 표시되는 프로젝트 UUID를 넣습니다. `LANGSMITH_PROJECT`에는 같은 프로젝트의 이름을 넣습니다. 이름을 생략하면 `default`의 UUID를 사용합니다. 저장소 루트에서 다음 한 줄을 실행합니다.

```sh
(set +x; set -a; . "$HOME/work/langchain-private/meal-alert/secrets.env" && set +a && unset MEAL_DATA_DIR && trace_dir="$(mktemp -d)" && .venv/bin/python -m meal_alert export-traces --langsmith --output-dir "$trace_dir")
```

- 주간 계획 승인·실행, 담당 끼니의 침묵, 외식에 따른 보류, 장보기 승인 거절, 수정 후 승인에 해당하는 가상 재생 5건을 전송합니다. 각 실행 이름과 로그인 없이 열 수 있는 공개 링크를 출력합니다.
- 먼저 로컬 기록을 작성합니다. 선택한 가상 사례의 Deep Agents를 다시 실행하는 동안만 그래프를 추적하고, 각 사례의 루트를 공유합니다. 그래프에서 모의 모델·읽기 도구·미들웨어 단계와 읽기 결과를, 루트에서 최종 조치나 보류 사유를 확인할 수 있습니다. 링크를 아는 사람이라면 기록을 볼 수 있습니다.
- 기본 내보내기와 운영에서는 전송이 꺼져 있습니다. `MEAL_DATA_DIR`이 설정된 상태에서는 공유 옵션이 거부됩니다. 공유가 실패하면 생성한 로컬 기록을 사용합니다.
- 공유 링크는 LangSmith v2 API로 만들고 조회합니다. 설정한 UUID가 추적 프로젝트와 일치하는지 확인하려면 LangSmith 프로젝트 주소에서 이름과 UUID를 함께 확인합니다.

### 실제 Claude로 가상 가족 재생

맥미니에 설정된 Claude 및 LangSmith 키를 사용합니다. 아래 명령은 가상 가족과 새 임시 DB로 08 주간 계획 승인과 10 외식 재배치를 실행합니다. 운영 데이터가 연결된 상태에서는 실행이 거부됩니다.

```sh
(set +x; set -a; . "$HOME/work/langchain-private/meal-alert/secrets.env" && set +a && unset MEAL_DATA_DIR && .venv/bin/python -m meal_alert export-traces --langsmith --live-model)
```

14끼니, 평일 아침 10분, 늦잠 세트, 읽기 도구 호출과 사례별 결정을 확인합니다. 통과한 사례만 `(실제 모델)` 표시가 붙은 LangSmith 공개 링크를 출력합니다. 실제 결과는 저장소의 결정적 재생 기록과 분리됩니다. 08만 먼저 실행하려면 같은 명령의 `--live-model` 뒤에 `--live-case 08-weekly-approved`를 붙입니다.

### 가상 가족 평가 세트

평가 입력과 기대 판단은 [평가 사례](meal_alert/eval_cases.json)에 있습니다. 주간 계획, 아이 반응, 다른 메뉴, 침묵·보류, 정정·거절을 확인합니다. 첫 30건에 다섯 유형의 최소 사례가 들어 있습니다. 사례별 통과·실패와 이유를 Markdown 표와 JSON에 남기며, 요약에서 Claude가 호출된 사례와 규칙만 실행한 사례를 구분합니다.

키 없이 같은 평가 흐름을 재현합니다.

```sh
.venv/bin/python -m meal_alert eval --limit 30 --output-dir "$(mktemp -d)"
```

맥미니의 승인된 평가 브랜치에서 기존 비공개 모델 설정을 불러오고 운영 데이터 설정을 비운 하위 셸로 실행합니다. 기한이 촉박하면 `--limit 30`을 사용합니다.

```sh
(set +x; set -a; . "$HOME/work/langchain-private/meal-alert/secrets.env" && set +a && unset MEAL_DATA_DIR && .venv/bin/python -m meal_alert eval --live-model --limit 50 --jobs 2)
```

실제 실행 결과는 `docs/reference/eval/live.md`와 `live.json`에서 확인합니다. 실패 사례도 집계에 포함합니다. 제출 통과율에는 실제 Claude 평가 결과만 인용합니다. 평가 실행에는 가상 가족 데이터와 임시 DB를 사용합니다.

## 4. 기존 자산과 새로 만든 범위

- **기존 자산** — LangChain Deep Agents와 LangChain의 구조화 응답, Pydantic 검증, Discord API와 `discord.py`, OpenAI 모델 연결 라이브러리, Python과 SQLite를 사용했습니다. 홈페이지는 Python 표준 라이브러리와 HTML·CSS·JavaScript로 동작합니다.
- **대회 기간에 새로 만든 것** — 7일 계획과 검증, 승인·수정 입력 창, 메뉴 재배치와 장보기 계산, Notion 보드 연동, 끼니 알림과 리마인드, 로컬 판단 기록과 가상 재생을 구현했습니다.

## 5. 알려진 한계

- 제출용 기록은 가상 가족 데이터와 모의 모델·채널 응답으로 재생합니다. 실제 모델 정확도와 운영 성능은 실사용에서 별도로 확인합니다.
- 글로 받은 일정과 재고는 지원하는 문구로 해석합니다. 이해하지 못한 변경은 다시 확인합니다.
- 재고 판단은 확인된 입력과 승인 내역에 의존합니다. 조리 시간은 모델 추정치입니다.
- 보드와 알림 채널은 별도 연결 설정이 필요합니다. 운영 카카오는 설정을 마친 본인의 나와의 채팅방에 보내며, 배우자는 공유 보드로 확인합니다.
- 장보기 승인 결과는 목록에 담습니다. 실제 구매는 가족이 합니다.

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

### 모바일 보기 전용 보드

오늘과 내일 끼니를 휴대폰에서 확인합니다. 접근 제한과 Vercel 배포는 별도 프로젝트에서 설정합니다. [모바일 보드 배포 안내](mobile-board/README.md)

## 11. 카카오톡 알림

- 주간 계획 승인 시 끼니별 메뉴, 승인 날짜까지 필요한 장보기 후보, 노션 보드 버튼을 보냅니다. 22:00에는 다음 날 아침을, 07:30과 17:30에는 당일 아침과 저녁을 보냅니다. 글 형식의 끼니 알림에는 조리 시간과 순서가 포함됩니다. 기본 텍스트 템플릿의 200자 한도에 맞춰 긴 내용은 여러 메시지로 나뉩니다. [카카오 메시지 템플릿](https://developers.kakao.com/docs/ko/message-template/default#text)
- 끼니 시각에 노션 보드의 담당을 확인하고 해당 담당에게 보냅니다. 보드를 읽지 못했거나 외식이거나 수신자를 특정할 수 없는 담당 댓글은 보류합니다. 07:30 카카오 알림의 담당과 메뉴는 그 시점의 보드와 승인 계획을 따릅니다. 전날 Discord에서 건너뛰면 그 아침도 보류합니다.
- 실전에서는 본인 계정의 나와의 채팅방으로 보냅니다. 배우자는 가상 재생에 등장하고, 실전에서는 기존 부부 단톡방에 고정한 보드 링크를 사용합니다.
- 사용자 템플릿을 설정하면 끼니 알림은 한 끼니, 주간 계획은 날짜별 아침과 저녁을 리스트 카드에 담습니다. 월요일 아침을 일요일 22:00에 보내도 카드에는 월요일이 표시됩니다. 주간 장보기 정보는 글로 함께 보냅니다.
- 레시피 검색 링크는 그대로 사용하며 검색 결과의 이미지는 읽지 않습니다. 사용할 수 있는 직접 레시피 페이지에서는 5초 안에 대표 이미지 주소를 확인하고, 없으면 이미지 없이 보냅니다.
- 카드 발송이 실패하면 해당 끼니나 날짜의 기존 글로 전환합니다. 글도 실패하면 Discord 한 줄 안내를 보내고 남은 내용을 건너뜁니다. 재시작 시 발송 여부가 불명확하거나 유효 시각을 넘긴 알림은 다시 보내지 않습니다. 카드 판단 기록에는 템플릿 번호, 인자 이름, 이미지 사용 여부를 남깁니다.

### 카카오 연결 설정

1. 카카오 앱에 카카오 로그인을 켜고 **카카오톡 메시지 전송** 동의 항목(`talk_message`)을 설정합니다. 카카오 로그인 **Redirect URI**에 `http://localhost:8765/kakao/callback`을 그대로 등록합니다. **제품 링크 관리 → 웹 도메인**에 노션 보드 주소의 호스트와 레시피 검색 버튼용 `www.10000recipe.com`을 등록합니다. [카카오 나에게 보내기](https://developers.kakao.com/docs/ko/kakaotalk-message/rest-api#send-me) · [카카오 로그인 REST API](https://developers.kakao.com/docs/ko/kakaologin/rest-api)
2. 맥미니의 저장소 밖에 카카오 전용 `.env` 파일을 만들고 `chmod 600`으로 권한을 맞춥니다. 처음에는 `KAKAO_REST_API_KEY` 한 줄만 적으면 됩니다. 앱에서 클라이언트 시크릿을 사용하면 `KAKAO_CLIENT_SECRET`도 적습니다.
3. 맥미니 화면에서 아래 명령을 실행하고, 열린 브라우저에서 카카오 로그인과 동의를 누릅니다. 도우미가 state를 확인한 뒤 `KAKAO_ACCESS_TOKEN`과 `KAKAO_REFRESH_TOKEN`을 같은 파일에 저장하고 다른 줄은 그대로 둡니다. 화면에는 `저장했습니다.`만 나오고 키·코드·토큰은 출력하지 않습니다. 5분 안에 동의하지 않으면 저장하지 않고 끝납니다. `--test-send`를 붙이면 저장 뒤 본인 카카오톡으로 시험 메시지를 한 통 보냅니다(`KAKAO_BOARD_URL` 필요).

   ```sh
   KAKAO_ENV_FILE=/절대/경로/.env KAKAO_BOARD_URL=https://노션-보드-주소 .venv/bin/python -m meal_alert kakao-login --test-send
   ```

4. 기존 Discord와 노션 연결을 설정한 실행 호스트에서 `KAKAO_ENV_FILE`에 비공개 파일의 절대 경로를, `KAKAO_BOARD_URL`에 공유할 노션 보드의 HTTPS 주소를 지정합니다. 운영 명령은 6절과 같습니다. 이 두 설정을 생략한 환경은 Discord 경로만 실행합니다. 이후 토큰 갱신으로 받은 값도 이 파일에 저장됩니다.
5. 리스트 카드가 승인되면 같은 카카오 전용 파일에 `KAKAO_TEMPLATE_ID`를 추가합니다. 값을 비우면 기존 글 형식으로 보냅니다. 3칸 템플릿 `140080`은 가상 재생에서 사용했습니다. 실제 카카오의 빈 슬롯 표시와 외부 레시피 도메인 동작은 연결 후 확인해야 합니다. [카카오 사용자 정의 템플릿 발송](https://developers.kakao.com/docs/ko/kakaotalk-message/rest-api#send-me-custom)

### 키 없는 재생

```sh
kakao_replay_dir=$(mktemp -d)
.venv/bin/python -m meal_alert kakao-replay --data-dir "$kakao_replay_dir"
.venv/bin/python -m meal_alert history --replay --data-dir "$kakao_replay_dir"
.venv/bin/python -m meal_alert kakao-replay --data-dir "$(mktemp -d)" --failure send
.venv/bin/python -m meal_alert kakao-replay --data-dir "$(mktemp -d)" --failure refresh
```

카드 성공(검색 링크, 이미지 없음), 글 전환, Discord 안내는 키 없이 각각 재생합니다.

```bash
for scenario in success text-fallback discord-fallback; do
  .venv/bin/python -m meal_alert kakao-replay --data-dir "$(mktemp -d)" --card-scenario "$scenario"
done
```

## 12. 모델 호출 실패 재생

모델 호출에 실패하면 이벤트별로 90초 뒤 한 번만 다시 시도합니다. 두 번 모두 실패하면 Discord와 설정된 본인 카카오에 한 줄로 알립니다. 문제 종류만 판단 기록에 남깁니다. 카카오 발송 실패는 판단 기록에 남고 Discord 안내는 한 번만 보냅니다. Gemini는 SDK 요청 횟수를 1회, OpenAI·Anthropic은 SDK 재시도 횟수를 0회로 설정합니다.

```sh
.venv/bin/python -m meal_alert model-failure-replay --scope meal --scenario recovered --data-dir "$(mktemp -d)"
.venv/bin/python -m meal_alert model-failure-replay --scope week --scenario failed --data-dir "$(mktemp -d)"
.venv/bin/python -m meal_alert model-failure-replay --scope meal --scenario kakao-failed --data-dir "$(mktemp -d)"
```
