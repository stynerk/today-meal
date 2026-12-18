# 모바일 식단 보드

보드의 첫 화면에서 서울 시간 기준 오늘·내일의 아침과 저녁, 담당, 외식을 확인합니다. 나머지 이번 주 계획은 펼쳐서 봅니다. 담당은 Notion의 담당 선택 칸에서 확인합니다. 변경이나 아이 반응 입력은 기존 Notion 보드에서 합니다.

## 1. 개발 확인

저장소 루트에서 `node --test mobile-board/test/board.test.js`를 실행합니다. 테스트는 가상 Notion 응답을 사용합니다.

## 2. 배포 담당자 설정

1. Notion에서 읽기 전용 내부 연결을 만들고 승인 계획을 게시하는 `주간 계획` 데이터 소스에만 연결합니다. 연결 권한은 콘텐츠 읽기만 켭니다. 초안은 기존대로 Discord에서 승인합니다. 모바일 화면은 이 Notion 데이터 소스의 게시된 계획을 읽습니다. [Notion 연결 권한](https://developers.notion.com/reference/capabilities) · [데이터 소스 ID 확인](https://developers.notion.com/guides/get-started/upgrade-guide-2025-09-03)
2. Vercel에서 별도 프로젝트로 이 비공개 저장소를 가져옵니다. Root Directory는 `mobile-board`, Framework Preset은 `Other`, Node.js는 `22.x`를 선택합니다. 별도 빌드 명령 없이 저장소에 있는 라우팅 설정을 사용합니다. [Vercel 프로젝트 설정](https://vercel.com/docs/builds/configure-a-build)
3. 서버 환경변수에 `MOBILE_BOARD_NOTION_TOKEN`, `MOBILE_BOARD_NOTION_DATA_SOURCE_ID`, `MOBILE_BOARD_PASSWORD`를 추가합니다. 배포하려는 환경에만 입력합니다. 비밀번호는 `openssl rand -hex 24`처럼 생성한 강한 값으로 정합니다. 값과 실제 보드 주소는 저장소나 Issue에 적지 않습니다. [Vercel 환경변수](https://vercel.com/docs/environment-variables)
4. 승인 커밋을 배포합니다. 새 브라우저 세션에서 주소를 열면 인증 창이 떠야 합니다. 사용자 이름에 `board`, 비밀번호에 3단계의 값을 입력합니다. 휴대폰에서 오늘·내일 네 끼니와 이번 주 식단을 확인합니다. 인증 없이 열면 `/`와 `/api/board` 모두 `401`을 반환합니다.

## 3. 운영 확인

- 모든 식단 응답은 서버 인증 뒤 생성되고 캐시를 사용하지 않습니다. 접속 주소와 비밀번호는 가족에게 따로 전달합니다. 가족 외에 비밀번호가 알려지면 Vercel에서 값을 바꾸고 재배포합니다.
- 날짜·끼니·메뉴·상태·담당만 조회합니다. 같은 날짜·끼니 행이 두 개면 해당 칸을 비워 둡니다. 열린 화면은 3분마다, 숨겼던 화면은 다시 보일 때 새로 읽습니다.
- 실제 보드 반영을 확인하려면 Notion에서 담당을 바꾼 뒤 휴대폰의 열린 페이지에서 5분 내 새 값으로 바뀌는지 봅니다. 테스트가 끝나면 담당을 원래대로 돌립니다.
