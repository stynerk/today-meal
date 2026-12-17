가상 가족이 월요일 저녁 외식을 알려 와 기존 메뉴를 화요일로 옮긴 초안을 만들고, 확인을 받은 뒤 월요일 알림을 보류했습니다.

## 재생 결과

가상 가족 데이터와 모의 Discord·Notion·모델 응답을 사용했습니다.

- 입력 · 오늘 저녁 외식
- 글 답장 처리 응답 · 바뀐 끼니와 장보기 날짜를 확인해 주세요.
- 보류한 끼니 · 2026-12-21:dinner
- 옮긴 메뉴 · 두부 밥
- 바뀐 끼니 · 2026-12-22:dinner

## 판단 기록

1. tool_called · read_board
2. tool_called · read_week_context
3. weekly_draft_prepared · 2026-12-21:week
4. weekly_change_prepared · 외식하는 끼니의 제안을 쉬어요.
5. weekly_plan_approved · 2026-12-21:week
6. weekly_change_approved · 외식하는 끼니의 제안을 쉬어요.
7. event_received · 2026-12-21:dinner
8. held · 외식 일정

[전체 판단 기록과 입력](./10-away-rescheduled.json)
