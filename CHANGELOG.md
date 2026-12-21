# Changelog

버전 규칙과 릴리즈 절차는 [CONTRIBUTING.md](CONTRIBUTING.md) 에 있다.

## [Unreleased]

### 추가
- `wiki_page_delete`: 위키 페이지 삭제.
  - 이번 세션에 읽은 페이지만 지우고, 본문을 스크래치 파일에 먼저 저장한다.
  - 하위 페이지는 지워지지 않고 삭제한 페이지의 상위 페이지 아래로 옮겨진다.
- `wiki_page_move`: 위키 페이지를 다른 상위 페이지(또는 다른 위키) 아래로 옮긴다.
  - 옮긴 뒤 다시 읽어 실제 위치를 돌려준다.
- `drive_file_copy`: 드라이브 파일 복사.
- `tag_group_update`: 태그 그룹의 필수(`mandatory`)·하나만 선택(`select_one`) 설정 변경.
- `DOORAY_API_BASE`·`DOORAY_IMAP_HOST`: 공공·금융 클라우드처럼 주소가 다른 Dooray 에 연결한다.
- 서버 자체 결함으로 보이는 오류에 이슈 제보 안내를 붙인다(`DOORAY_MCP_ISSUE_PROMPT=0` 으로 끈다).

### 수정
- 일정 수정·삭제의 최신성 검사가 같은 1초 안에 들어온 다른 사람의 수정을 놓쳤다.
  - `updatedAt` 만 비교하던 것을 읽은 일정 전체와 비교하도록 바꿨다.

## [0.1.0] - 2026-12-21

- 첫 공개: Dooray 공식 OpenAPI·IMAP 도구 113개.
