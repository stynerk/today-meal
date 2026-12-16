# 개발PM 인수인계 — LangChain Personal Agent Hackathon

마지막 갱신 2026-12-16

## 1. 지금 상태

- [Issue #36](https://github.com/stynerk/langchain/issues/36)은 `.worktrees/issue-36`의 `issue-36-notion-board`에서 진행했다. [Reed #42](https://github.com/stynerk/langchain/issues/42)가 만든 주간 계획 보드를 사용한다.
- 승인 계획은 날짜와 끼니 기준으로 게시한다. 약 5분마다 담당·외식·첫째와 둘째 반응·장보기 체크를 읽는다. 알림을 쉬는 이유는 로컬 판단 기록에 남긴다.
- [PR #43](https://github.com/stynerk/langchain/pull/43)의 주간 계획은 병합됐다. 맥미니 운영 반영과 첫 계획 실행은 서비스PM과 Reed가 담당한다.

## 2. 검증과 반영

- README 10절로 토큰 없이 보드 읽기·쓰기, 칸과 댓글 변경, 장애 시 마지막 값 사용을 재생했다. 테스트 102개, Ruff와 Pyright가 통과했다. 제출 파일 14개는 재생성과 일치했다.
- 장보기의 계란·삶은 달걀 표기는 달걀로 합치고 요거트와 플레인 요거트는 구분한다. 메뉴의 재료 표기는 유지한다.
- 실제 노션 연결은 [설정 #39](https://github.com/stynerk/langchain/issues/39)에서 준비한다. 토큰과 데이터 소스 ID를 운영 호스트의 비공개 환경에 둔다.

## 3. 서비스PM 기술 보고

- 된 것 — 승인 계획 게시와 보드 읽기, 발송 판단, 장애 복구, 가상 재생.
- 안 된 것 — 실제 노션 연결, 서비스PM 검토와 독립 QA.
- 위험 — 공개 댓글의 정해진 표현만 등록된 가족 작성자에 한해 자동 반영한다.
- 서비스PM이 정해야 할 것 — PR 검토와 QA 인계.
- 다음 작업 — 연결 설정 뒤 운영 보드의 실제 읽기와 쓰기를 확인한다.
