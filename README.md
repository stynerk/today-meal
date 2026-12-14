# 가족 식단 알리미

서울 시간으로 월~금 당일 07:30에 아침 메뉴 하나, 17:30에 저녁 메뉴 하나를 제안합니다. 아침에는 조리 시간이 10분 이내인 메뉴만 제안합니다. 토·일에는 알림을 보내지 않습니다. LangChain Deep Agents가 재고와 가족 선호, 최근 메뉴 반응을 읽고 메뉴와 이유, 조리 시간과 순서, 있는 재료와 살 재료를 정합니다.

- **이대로 할게요**를 누르면 선택을 기록합니다. 필요한 재료가 있으면 장보기 목록에 담을지 따로 묻습니다.
- **다른 메뉴**를 누르면 앞선 제안과 다른 메뉴 하나를 보냅니다.
- **오늘은 안 해요**를 누르면 보류를 기록하고 해당 끼니에 추가 알림을 보내지 않습니다.
- 메뉴에 제안할 내용이 있으면 Discord의 **답장**으로 글을 보냅니다. 수정한 메뉴 한 개와 다시 계산한 레시피·재료가 표시됩니다.
- 계속 적용할 취향으로 판단하면 같은 제안 끝에 한 줄로 표시합니다. **기억하기**를 누르면 다음 제안에 반영하고, **이번만**을 누르면 지금 수정한 메뉴에만 반영합니다.
- 지정한 Discord 채널에서 이미 정한 끼니, 반복 일정, 재고 변경을 글로 알려 주세요. 추가와 해제·빼기는 각각 **맞아요**를 눌러 확인하면 저장됩니다. **아니에요**를 누르면 거절을 기록합니다. 뜻이 불분명하면 일정이나 재고로 기억할 내용인지 한 번 물어봅니다.
- 장보기 목록은 승인한 재료만 로컬에 저장합니다. 결제와 주문 기능은 없습니다.

## 홈페이지 체험

저장소 루트에서 Python 3.11 이상으로 실행합니다.

```sh
python -m meal_alert.demo_web
```

브라우저에서 `http://127.0.0.1:8000/`을 열고 **오늘 저녁 제안 받아보기**를 누르면 17:30 제안을 체험할 수 있습니다. 샘플 제안의 메뉴 선택, 다른 메뉴, 건너뛰기, 장보기 승인, 글 수정과 취향 선택을 직접 눌러볼 수 있습니다. **왜 이 메뉴?**에는 화면에 쓰인 가상 재생 기록의 근거가 나옵니다.

브라우저 체험은 가입과 API 키 없이 실행됩니다. 샘플 선택은 현재 페이지에만 유지됩니다. `--port 8001`처럼 포트를 지정할 수 있습니다.

체험의 추가 기록인 대체 메뉴와 `이번만`을 다시 만들려면 아래 설치 절차를 마친 뒤 `python -m meal_alert.demo_data`를 실행합니다. 이 명령도 가상 입력을 재생합니다.

## 1. 설치

Python 3.11 이상에서 저장소를 실행합니다.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
```

## 2. Discord 준비

1. HJ가 [Discord 개발자 포털](https://discord.com/developers/applications)에서 전용 앱을 만듭니다. **Installation**에서 **Guild Install**을 사용해 봇을 서버에 추가합니다. [Discord 봇 설정 가이드](https://docs.discord.com/developers/quick-start/getting-started)
2. HJ 전용 텍스트 채널에서 봇에 **채널 보기**와 **메시지 보내기** 권한을 줍니다. `@everyone`의 채널 보기는 끕니다.
3. Discord의 **사용자 설정 → 고급 → 개발자 모드**를 켭니다. 알림 채널의 ID와 HJ 사용자 ID를 복사합니다.
4. 실행 호스트에서 `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, `DISCORD_OWNER_ID`를 설정합니다. OpenAI 모델을 쓸 경우 호스트에만 `OPENAI_API_KEY`를 설정합니다. 사용량에 따라 모델 요금이 발생합니다.
5. 실제 재고·가족 정보와 상태 DB는 Git 저장소 밖의 HJ 전용 디렉터리에 둡니다. 운영 환경에서 LangSmith 추적은 끄고, 판단 기록은 로컬에 둡니다.
6. 전용 앱의 **Bot → Privileged Gateway Intents → Message Content Intent**를 켠 뒤 저장합니다. 그래야 봇이 제안에 달린 일반 글 답장의 내용을 받을 수 있습니다. [Discord 공식 안내](https://docs.discord.com/developers/events/gateway#message-content-intent)

토큰과 모델 키는 호스트의 비밀 관리 기능에서 주입합니다. GitHub와 Discord에는 올리지 않습니다. 같은 상태 DB를 사용하는 봇 프로세스는 한 개만 실행합니다.

## 3. 평일 07:30·17:30 이벤트 재생

저장소 밖의 임시 경로에서 실행합니다. 실제 Deep Agents 그래프와 읽기 도구를 실행하며, 모델 응답은 가상 데이터로 재생합니다. Discord와 모델 제공자에 연결하지 않습니다. 시나리오별로 빈 디렉터리를 사용하면 같은 시각을 독립적으로 확인할 수 있습니다.

```sh
replay_dir="$(mktemp -d)"
python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario approve --data-dir "$replay_dir"
python -m meal_alert shopping --replay --data-dir "$replay_dir"
python -m meal_alert history --replay --data-dir "$replay_dir"

python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario decline --data-dir "$(mktemp -d)"
python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario skip --data-dir "$(mktemp -d)"
python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario alternate --data-dir "$(mktemp -d)"
python -m meal_alert replay --at 2026-12-15T07:30:00+09:00 --scenario no-shopping --data-dir "$(mktemp -d)"
```

가상 글 답장과 취향 반영까지 재생하려면 다음을 실행합니다. 각 재생은 수정 제안과 이후 끼니의 제안을 출력합니다.

```sh
correction_dir="$(mktemp -d)"
python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario correction-remember --data-dir "$correction_dir"
python -m meal_alert history --replay --data-dir "$correction_dir"
python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario correction-once --data-dir "$(mktemp -d)"
python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario correction-one-off --data-dir "$(mktemp -d)"
```

이미 정한 끼니, 반복 일정, 재고 변경과 외식 음식이 집 재고로 들어가지 않는 사례를 함께 재생합니다.

```sh
updates_dir="$(mktemp -d)"
python -m meal_alert replay --at 2026-12-14T17:30:00+09:00 --scenario household-updates --data-dir "$updates_dir"
python -m meal_alert history --replay --data-dir "$updates_dir"
```

## 4. 제출용 실행 기록

각 Markdown의 첫 문장은 입력과 결과를 요약합니다. 아래에서 판단의 흐름을 읽거나 같은 기록을 JSON으로 확인할 수 있습니다.

| 사례 | Markdown | JSON |
|---|---|---|
| 저녁 메뉴 제안과 선택 | [읽기](docs/reference/replay-traces/01-action.md) | [데이터](docs/reference/replay-traces/01-action.json) |
| 장보기 승인 | [읽기](docs/reference/replay-traces/02-shopping-approved.md) | [데이터](docs/reference/replay-traces/02-shopping-approved.json) |
| 장보기 거절 | [읽기](docs/reference/replay-traces/03-shopping-declined.md) | [데이터](docs/reference/replay-traces/03-shopping-declined.json) |
| 오늘은 안 해요 | [읽기](docs/reference/replay-traces/04-deferred.md) | [데이터](docs/reference/replay-traces/04-deferred.json) |
| 이미 정한 끼니의 침묵 | [읽기](docs/reference/replay-traces/05-silence.md) | [데이터](docs/reference/replay-traces/05-silence.json) |
| 글 답장으로 취향 확인과 다음 끼니 반영 | [읽기](docs/reference/replay-traces/06-preference.md) | [데이터](docs/reference/replay-traces/06-preference.json) |
| 글로 확인한 일정에 따른 침묵 | [읽기](docs/reference/replay-traces/07-text-planned-silence.md) | [데이터](docs/reference/replay-traces/07-text-planned-silence.json) |

1절 설치 후 저장소 루트에서 다음 명령으로 Markdown·JSON 기록 14개를 다시 만듭니다.

```sh
python -m meal_alert export-traces
```

기록은 저장소에 포함된 가상 입력과 사례별 임시 DB로 생성합니다. 메뉴를 판단하는 사례는 Deep Agents 그래프와 로컬 읽기 도구를 실행하며 모델 응답과 Discord 발송은 모의로 처리합니다. 외부 서비스 키 없이 재생할 수 있습니다. 자료에는 재생한 이벤트 시각과 발생 순서가 들어갑니다. 출력을 따로 저장하려면 `--output-dir PATH`를 지정합니다.

## 5. 실전 시작

저장소 밖의 비공개 디렉터리에 `household.json`을 둡니다. 아래는 가상 입력입니다. 확실한 재고와 사진으로만 추정한 재고를 따로 적습니다. 유통기한이나 사용 가능 여부는 실제 재고를 확인해서 입력합니다.

```json
{
  "pantry": {
    "confirmed": ["감자", "당근"],
    "uncertain": ["치즈"],
    "freezer": []
  },
  "preferences": ["맵지 않은 메뉴 선호"],
  "upcoming_needs": [{"name": "양파", "needed_on": "2026-12-15"}],
  "skip_meals": []
}
```

`upcoming_needs`에는 이미 예정된 식사에 필요한 재료와 날짜를 적습니다. 이미 정한 끼니를 건너뛰려면 `skip_meals`에 날짜, `meal`(`dinner` 또는 `breakfast`), `reason`을 넣습니다. 아침은 **먹는 날**의 날짜를 적습니다. 두 목록은 생략할 수 있습니다.

실전 Discord에서는 `오늘 저녁은 카레로 정했어요`, `매주 월요일 저녁에 외식해요`, `지금은 주먹밥 키트 있다`처럼 한 건씩 보낼 수 있습니다. 해제는 `매주 월요일 저녁 반복 일정을 해제해 주세요`, 재고 빼기는 `주먹밥 키트를 다 먹었어요`처럼 적습니다. 확인을 누른 뒤에는 별도 로컬 기록으로 반영되므로 원본 `household.json`은 그대로 둘 수 있습니다.

`미역국은 매주 일요일 점심에 가는 모임에서 주는 거라 집엔 없어`라고 적으면 반복 일정과 미역국의 집 재고 제외를 함께 확인합니다. 주말에는 저장된 일정과 관계없이 알림을 보내지 않습니다. `일요일 점심은 매주 밖에서 먹어`처럼 요일을 먼저 적어도 됩니다.

```sh
export MEAL_MODEL='openai:gpt-5-mini'
python -m meal_alert check --data-dir "$MEAL_DATA_DIR"
python -m meal_alert run --data-dir "$MEAL_DATA_DIR"
```

`MEAL_DATA_DIR`에는 위에서 만든 디렉터리의 절대 경로를 지정합니다. `check`는 로컬 설정만 확인합니다. 평일 07:30 또는 17:30에 자동 제안을 받으려면 그 시각 전에 `run`을 시작하고 실행 호스트와 프로세스를 유지합니다. 실제 판단에는 제공자 모델이 필요하고, 재고와 식단 관련 선호가 모델 입력에 포함됩니다.

시각에 봇이 연결되어 있어야 이벤트를 처리합니다. 발송 결과가 불확실하면 중복 알림을 피하기 위해 보류 사유를 기록합니다.

`history`에서 시간 이벤트, 읽은 자료와 도구, 글 답장, 메뉴를 고친 이유, 취향과 장보기 승인 결과를 확인할 수 있습니다. 승인 목록은 `shopping`으로 조회합니다. 가상 재생은 별도 DB를 쓰며, 조회할 때 `--replay`를 붙입니다. 제출용 증거에는 재생으로 만든 가상 기록을 사용합니다.

## 6. 테스트

```sh
python -m unittest discover -s tests -v
```
