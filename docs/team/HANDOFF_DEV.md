# 개발PM 인수인계 — LangChain Personal Agent Hackathon

마지막 갱신 2026-12-15

## 1. 지금 상태

- [Issue #28](https://github.com/stynerk/langchain/issues/28)은 `.worktrees/issue-28`의 `issue-28-submission-readme`에서 진행했다. 심사위원용 README 상단에 대상과 문제, 평일 제안 흐름, 키 없이 해 보는 절차를 둔다.
- Deep Agents의 읽기·결정과 승인 뒤 애플리케이션 쓰기를 구분했다. 기록 7건, 기존 자산과 신규 구현, 알려진 한계를 각각 설명한다. 공개 대상 소스와 가상 자료의 식별자를 검사한다.
- [PR #27](https://github.com/stynerk/langchain/pull/27)은 12-14 23:07 KST에 병합됐다. 운영 진행은 [Reed #24](https://github.com/stynerk/langchain/issues/24)에서 확인한다.

## 2. 검증

- macOS Python 3.15.2, 새 가상환경, pip 캐시 미사용 조건에서 설치 13.68초를 측정했다. 390px Chrome 자동 체험 6.44초, 새 가상환경의 `export-traces`와 비교 6.68초였다. 저장소와 Python을 받는 시간은 측정에서 제외했다.
- 깨끗한 ZIP용 소스에서 README 명령만으로 홈페이지와 가상 기록 7건의 재현을 확인했다. Markdown·JSON 14개가 일치했다. Git 작업 트리와 ZIP용 소스에서 테스트 54개가 통과했다. README, 코드·테스트, 예제, 실행 기록과 홈페이지가 개인정보 검사의 대상이다.

## 3. 서비스PM 기술 보고

- 된 것 — 제출용 README와 키 없는 실행 절차, 공개 대상 개인정보 검사.
- 안 된 것 — 서비스PM 검토, 독립 QA, 내부 자료 공개 전 정리.
- 위험 — 설치 시간은 다운로드 환경에 따라 달라진다.
- 서비스PM이 정해야 할 것 — README 문구 검토와 독립 QA 인계.
- 다음 작업 — 승인 뒤 새 환경에서 README 재현과 개인정보 검사를 반복한다.
