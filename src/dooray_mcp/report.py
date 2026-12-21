"""The issue-report notice for failures that point at this server's own code.

The link is opened in the user's browser, and the browser sends its query string to GitHub (and keeps it in history)
before anyone presses submit. So it carries only values from fixed sets or from the runtime: never the error message,
the arguments, the response, paths, ids or hosts."""

from __future__ import annotations

import platform
from importlib.metadata import PackageNotFoundError, version
from urllib.parse import urlencode

from .errors import ResponseShapeError

ISSUE_URL = "https://github.com/DdangJin/dooray-mcp-server/issues/new"

# Exception classes whose bare name is named in the code; any other class becomes E-INTERNAL-other.
_NAMED = (
    "AssertionError",
    "AttributeError",
    "IndexError",
    "KeyError",
    "LookupError",
    "NotImplementedError",
    "OverflowError",
    "RecursionError",
    "RuntimeError",
    "TypeError",
    "UnicodeDecodeError",
    "UnicodeEncodeError",
    "ValueError",
    "ZeroDivisionError",
)
DIAGNOSTIC_CODES = frozenset({"E-SHAPE", "E-INTERNAL-other", *(f"E-INTERNAL-{n}" for n in _NAMED)})
_OS = frozenset({"Darwin", "Linux", "Windows"})


def diagnostic_code(exc: BaseException) -> str:
    if isinstance(exc, ResponseShapeError):
        return "E-SHAPE"
    name = type(exc).__name__
    if type(exc).__module__ == "builtins" and name in _NAMED:
        return f"E-INTERNAL-{name}"
    return "E-INTERNAL-other"


def _package_version(name: str) -> str:
    try:
        return version(name)
    except PackageNotFoundError:
        return "unknown"


def issue_link(tool: str, exc: BaseException, server_version: str) -> str:
    code = diagnostic_code(exc)
    system = platform.system()
    body = "\n".join(
        [
            "<!-- 아래 값만 자동으로 채워졌다. 오류 원문·인자·응답은 들어 있지 않다. -->",
            f"- server: {server_version}",
            f"- tool: {tool}",
            f"- code: {code}",
            f"- python: {platform.python_version()}",
            f"- mcp: {_package_version('mcp')}",
            f"- os: {system if system in _OS else 'other'}",
            "",
            "## 무엇을 하려 했나",
            "",
            "## 오류 내용",
            "필요하면 오류 문구를 붙인다. 붙이기 전에 사내 주소·프로젝트 이름·id·메일 주소·토큰·본문 내용을 지운다.",
        ]
    )
    query = urlencode({"title": f"[{code}] {tool}", "body": body, "labels": "bug"})
    return f"{ISSUE_URL}?{query}"


def issue_notice(tool: str, exc: BaseException, server_version: str) -> str:
    return (
        "This failure looks like a defect in dooray-mcp-server itself (not a Dooray error, a refused guard or a "
        "bad argument). Ask the user whether to report it. Only if they agree, give them this link to open: "
        f"{issue_link(tool, exc, server_version)} . The link holds only the server version, tool name, a fixed "
        "diagnostic code and the Python, mcp and OS versions. Never add the error text, arguments, Dooray content "
        "or ids to it; the user may paste details into the issue themselves after removing internal and personal "
        "information. Do not submit an issue on the user's behalf."
    )
