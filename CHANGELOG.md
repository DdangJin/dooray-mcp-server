# Changelog

버전 규칙과 릴리즈 절차는 [CONTRIBUTING.md](CONTRIBUTING.md) 에 있다.

## [Unreleased]

## [0.1.0] - 2026-12-22

첫 릴리즈.

### 도구
- Dooray 공식 OpenAPI 와 IMAP 으로 업무·위키·드라이브·캘린더·메신저·메일·자원예약·주소록을 다루는 도구 117개.
  - 전체 목록은 [README](https://github.com/DdangJin/dooray-mcp-server/blob/v0.1.0/README.md#도구) 에 있다.

### 안전장치
- 업무·댓글·일정과 위키 본문을 고치는 도구는 대상을 먼저 읽은 뒤에만 동작하고, 읽은 뒤 내용이 바뀌었으면 거부한다.
  - 덮어쓰려면 `force=true` 를 준다.
- `wiki_page_delete` 는 이번 세션에 읽은 페이지만 지우고, 본문을 스크래치 파일에 먼저 저장한다.
- 나가는 본문에 개인 키 블록이나 사용 중인 API 토큰이 있으면 보내지 않는다.
- 자격증명 파일은 입력 파일로 읽지 않는다.

### 설정
- `DOORAY_API_BASE`·`DOORAY_IMAP_HOST`: 공공·금융 클라우드처럼 주소가 다른 Dooray 에 연결한다.
- 서버 자체 결함으로 보이는 오류에는 이슈 제보 안내를 붙인다.
  - 자동으로 제출하지 않으며 `DOORAY_MCP_ISSUE_PROMPT=0` 으로 끈다.

### 알려진 제한
- 자원예약 도구는 토큰에 권한이 없으면 403 을 돌려준다.
- 프로젝트 태그의 이름·색 수정과 삭제는 Dooray 웹 UI 에서 한다.
- 다음 도구는 실서버에서 확인하지 못했고 가짜 HTTP 테스트만 거쳤다.
  - `hook_create`·`hook_get`·`hook_delete`
  - `reservation_create`·`reservation_update`·`reservation_delete`
  - `tag_create`·`project_member_add`
  - `channel_create`·`channel_join`·`channel_leave`
