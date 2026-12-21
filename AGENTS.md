# AGENTS.md

AI 코딩 에이전트가 이 레포에서 작업할 때 지킬 것.
사람용 안내는 [CONTRIBUTING.md](CONTRIBUTING.md) 에 있다.

## 구조

- `src/dooray_mcp/`: 서버 본체.
  - `app.py` 디스패치, `http.py` Dooray API 호출, `safety.py`·`files.py` 안전장치, `report.py` 이슈 제보 안내.
- `src/dooray_mcp/tools/`: 도메인별 도구.
  - `@tool(...)` 로 등록한다.
- `tests/`: 네트워크 없이 도는 테스트.
- `scripts/live_check.py`: 실서버 점검.
  - 사람이 준 테스트 자원에서만 돈다.

## 명령

```bash
uv run ruff check .
uv run pytest -q
uv run python scripts/gen_tools_table.py --write
```

변경을 끝내기 전에 앞의 두 명령이 통과해야 한다.

## 가드를 약하게 만들지 않는다

아래 테스트는 사용자 데이터를 지키는 장치를 고정한다.
테스트가 깨지면 가드를 지키는 쪽으로 코드를 고친다.
동작을 일부러 바꿀 때만 테스트를 고치고, 그 이유를 PR 본문에 적는다.

| 지키는 것 | 테스트 |
|---|---|
| 수정·삭제 전에 읽기, 읽은 뒤 바뀌었으면 거부 | `tests/test_tools_*.py` 의 stale·read 테스트 |
| 나가는 본문의 비밀값 검사, 경로·URL 검사, 리다이렉트 허용 호스트 | `tests/test_safety.py`, `tests/test_http.py` |
| 파일 읽기·쓰기 경로 제한 | `tests/test_files.py` |
| 이슈 제보 링크에 오류 원문·인자가 들어가지 않음 | `tests/test_issue_report.py` |
| 도구 이름·종류·스키마 | `tests/test_catalogue.py` |

## 하지 말 것

- 공식 API 문서에 없는 엔드포인트, 웹 UI 내부 경로, 세션 쿠키를 쓰지 않는다.
- 실서버 쓰기는 `live-resources.toml` 의 자원에만 한다.
  - 그 파일이 없으면 쓰기 점검을 하지 않는다.
- 특정 회사·테넌트의 호스트, id, 사람 정보, 토큰을 커밋하지 않는다.
  - 이 레포는 공개다.
- 사용자 대신 GitHub 이슈를 올리지 않는다.
  - 이슈 제보 안내가 나오면 사용자에게 묻는다.
