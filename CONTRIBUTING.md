# 기여 안내

## 개발

```bash
uv sync
uv run ruff check .
uv run pytest -q
uv run python scripts/gen_tools_table.py --write   # README 도구 표 갱신
```

테스트는 네트워크와 토큰 없이 돈다.
모든 HTTP 는 `httpx.MockTransport` 로 대신한다.

## 도구를 추가하거나 바꿀 때

- `src/dooray_mcp/tools/<도메인>.py` 에 `@tool(...)` 로 등록한다.
  - 인자 이름은 snake_case 다.
- `tests/test_catalogue.py` 의 `CATALOGUE` 에 이름과 종류(`read`·`write`·`destructive`)를 넣는다.
- README 도구 표는 `scripts/gen_tools_table.py --write` 로 다시 만든다.
  - `tests/test_readme_tools.py` 가 어긋남을 잡는다.
- [Dooray 공식 API 문서](https://helpdesk.dooray.com/share/pages/9wWo-xwiR66BO5LGshgVTg/2939987647631384419)에 있는 엔드포인트만 쓴다.
  - 웹 UI 내부 경로나 세션 쿠키는 쓰지 않는다.
- Dooray 응답이 코드가 예상한 형태가 아니면 `ResponseShapeError` 를 낸다.
  - 이 오류에는 이슈 제보 안내가 붙는다(`src/dooray_mcp/report.py`).
- 사용자에게 보이는 변경은 `CHANGELOG.md` 의 `[Unreleased]` 에 적는다.

## 실서버 점검

단위 테스트는 가짜 HTTP 위에서 돈다.
Dooray 가 실제로 그렇게 동작하는지는 `scripts/live_check.py` 로 본다.

```bash
uv run python scripts/live_check.py                          # 읽기만 하는 기본 점검
cp live-resources.example.toml live-resources.toml           # 테스트 전용 자원 id 를 채운다(gitignore 됨)
uv run python scripts/live_check.py --write                  # 쓰기 점검 전체
uv run python scripts/live_check.py --only calendar          # 한 구역만
```

- 쓰기 점검은 `live-resources.toml` 의 자원에만 쓴다.
  - 실제 업무에 쓰는 프로젝트·위키·드라이브를 넣지 않는다.
- 업무는 API 로 지울 수 없어서 `tasks` 구역은 실행할 때마다 닫힌 업무 하나를 남긴다.
  - 나머지는 지우거나 원래 값으로 되돌린다.
- 출력에는 도구 이름과 판정만 찍히고 응답 값은 찍히지 않는다.
- 런타임 동작을 바꾸는 PR 은 관련 구역을 돌린 결과(통과 수)를 PR 본문에 적는다.

## 버전 규칙

[Semantic Versioning](https://semver.org/lang/ko/) 을 따른다.
기준은 MCP 클라이언트와 에이전트가 이미 쓰는 호출이 그대로 동작하는가다.

| 올리는 자리 | 언제 |
|---|---|
| major | 도구를 빼거나 이름을 바꿀 때, 기존 인자의 뜻을 바꾸거나 필수로 만들 때, 성공 응답의 형식을 바꿀 때 |
| minor | 도구·선택 인자·환경변수를 더할 때 |
| patch | 버그 수정, 문서·테스트만 바뀔 때 |

## 릴리즈

1. `CHANGELOG.md` 의 `## [Unreleased]` 를 `## [X.Y.Z] - YYYY-MM-DD` 로 바꾼다.
   - 그 위에 빈 `## [Unreleased]` 를 다시 둔다.
2. `pyproject.toml` 의 `version` 을 `X.Y.Z` 로 바꾸고 `uv lock` 을 돌린다.
   - `tests/test_release.py` 가 그 버전의 CHANGELOG 절이 있는지 확인한다.
3. `uv run ruff check . && uv run pytest -q` 가 통과하면 커밋하고 `main` 에 push 한다.
   - CI 가 통과하는지 본다.
4. 태그를 만들어 push 한다.
   ```bash
   git tag -s vX.Y.Z -m vX.Y.Z && git push origin vX.Y.Z
   ```
5. `.github/workflows/release.yml` 이 GitHub Release 를 만든다.
   - 태그와 `pyproject.toml` 버전이 같은지 확인하고, 검사를 다시 돌린 뒤, CHANGELOG 의 그 절을 릴리즈 노트로 쓴다.

사용자는 버전을 고정해 설치할 수 있다.

```bash
uvx --from git+https://github.com/DdangJin/dooray-mcp-server@vX.Y.Z dooray-mcp-server
```

## 공개 레포에 넣지 않는 것

- 특정 회사·테넌트의 호스트 이름, 프로젝트·위키·드라이브 id, 사람 이름, 메일 주소.
- 토큰과 IMAP 비밀번호.
  - 테스트의 키 모양 문자열은 실행할 때 조립한다(`tests/conftest.py`).
