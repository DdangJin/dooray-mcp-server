"""HTTP access to the Dooray OpenAPI: the response gateway (B21), manual redirects and
two-step uploads (B20), URL checks (B19-2) and the outbound secret scan (B15)."""

from __future__ import annotations

import logging
import os
import unicodedata
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus, urljoin, urlsplit

import httpx

from .errors import DoorayApiError, ToolError
from .safety import reject_suspicious_url, reject_untrusted_host, scan_outbound, url_host
from .settings import Settings

log = logging.getLogger(__name__)

REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 3
_BODY_TEXT_LIMIT = 500


@dataclass
class Download:
    content: bytes
    filename: str | None
    content_type: str | None


def _json_or_none(response: httpx.Response) -> Any:
    if not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        return None


def _header(body: Any) -> dict[str, Any] | None:
    if isinstance(body, dict) and isinstance(body.get("header"), dict):
        return body["header"]
    return None


def _result_code(header: dict[str, Any] | None) -> int | None:
    if header is None:
        return None
    code = header.get("resultCode")
    if isinstance(code, bool):
        return None
    if isinstance(code, int):
        return code
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def reports_failure(body: Any) -> bool:
    """B21 soft-failure axis: a JSON object whose header carries a falsy ``isSuccessful``.
    A missing key, a non-object body or a non-JSON body is not a failure (fail-open)."""
    header = _header(body)
    if header is None or "isSuccessful" not in header:
        return False
    value = header["isSuccessful"]
    return value is not True and value in (False, None, 0)


def filename_from_disposition(value: str | None) -> str | None:
    """File name from a Content-Disposition header (RFC 5987/2231 filename*, then filename, RFC 2047 decoded)."""
    if not value:
        return None
    msg = EmailMessage()
    try:
        msg["Content-Disposition"] = value
        name = msg["Content-Disposition"].params.get("filename")
    except Exception:  # noqa: BLE001 - a malformed header simply yields no name
        return None
    if not name:
        return None
    name = os.path.basename(str(name).replace("\\", "/"))
    name = "".join(c for c in name if not unicodedata.category(c).startswith("C"))
    return name or None


class DoorayHttp:
    def __init__(self, settings: Settings, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.settings = settings
        self._base = settings.api_base.rstrip("/")
        self._extra_hosts = (url_host(self._base),)
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=False,
            headers={"Authorization": "dooray-api " + settings.token},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # -- plumbing ----------------------------------------------------------

    def _url(self, path: str) -> str:
        if not path.startswith("/") or "?" in path:
            raise ToolError(f"Internal error: API path must start with '/' and carry no query (got {path!r}).")
        reject_suspicious_url(path)
        return self._base + path

    @staticmethod
    def _params(params: dict[str, Any] | None) -> dict[str, Any] | None:
        if not params:
            return None
        return {k: v for k, v in params.items() if v is not None}

    def _api_error(self, response: httpx.Response, method: str, path: str, body: Any) -> DoorayApiError:
        header = _header(body)
        code = _result_code(header)
        status = response.status_code
        if 200 <= status < 300:
            message = header.get("resultMessage") if header else None
            return DoorayApiError(
                status, code, str(message) if message is not None else None, method, path,
                result=body.get("result") if isinstance(body, dict) else None,
            )
        text = response.text[:_BODY_TEXT_LIMIT]
        message = header.get("resultMessage") if header else None
        if isinstance(message, str) and message:
            if path.startswith("/wiki/v1/"):
                message = unquote_plus(message)
        elif body is None and "application/x-www-form-urlencoded" in response.headers.get("content-type", ""):
            message = unquote_plus(text)
        else:
            message = text or None
        return DoorayApiError(status, code, message, method, path, body_text=text)

    def check_response(self, response: httpx.Response, method: str, path: str) -> Any:
        """B21 for a ``raw=True`` response (or internal use): raise on non-2xx or on a 2xx whose header
        reports failure; return the parsed body."""
        body = _json_or_none(response)
        if not 200 <= response.status_code < 300 or reports_failure(body):
            raise self._api_error(response, method, path, body)
        return body

    async def _send(
        self, method: str, url: str, *, params: dict[str, Any] | None = None, json_body: Any = None, **kw: Any
    ) -> httpx.Response:
        if json_body is not None:
            scan_outbound(json_body, self.settings.token)
            kw["json"] = json_body
        response = await self._client.request(method, url, params=self._params(params), **kw)
        log.debug("%s %s -> %s", method, urlsplit(url).path, response.status_code)
        return response

    async def _follow(self, response: httpx.Response, current: str) -> str:
        location = response.headers.get("location")
        if not location:
            raise ToolError("Redirect response had no Location header.")
        target = urljoin(current, location)
        reject_untrusted_host(target, self._extra_hosts)
        reject_suspicious_url(target)
        return target

    # -- JSON API ----------------------------------------------------------

    async def request(
        self, method: str, path: str, *, params: dict[str, Any] | None = None, json: Any = None, raw: bool = False
    ) -> Any:
        """Send one API call. Returns the response ``result`` (or the httpx response when ``raw``;
        raw callers judge both failure axes themselves)."""
        method = method.upper()
        response = await self._send(method, self._url(path), params=params, json_body=json)
        if raw:
            return response
        body = self.check_response(response, method, path)
        return body.get("result") if isinstance(body, dict) else body

    async def get(self, path: str, *, params: dict[str, Any] | None = None) -> Any:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, *, params: dict[str, Any] | None = None, json: Any = None) -> Any:
        return await self.request("POST", path, params=params, json=json)

    async def put(self, path: str, *, params: dict[str, Any] | None = None, json: Any = None) -> Any:
        return await self.request("PUT", path, params=params, json=json)

    async def delete(self, path: str, *, params: dict[str, Any] | None = None, json: Any = None) -> Any:
        return await self.request("DELETE", path, params=params, json=json)

    async def get_page(self, path: str, *, params: dict[str, Any] | None = None) -> tuple[Any, int | None]:
        """GET a list endpoint: (result, totalCount or None). A numeric-string totalCount is converted."""
        response = await self._send("GET", self._url(path), params=params)
        body = self.check_response(response, "GET", path)
        if not isinstance(body, dict):
            return body, None
        total = body.get("totalCount")
        if isinstance(total, bool):
            total = None
        elif isinstance(total, str):
            total = int(total) if total.strip().isdecimal() else None
        elif not isinstance(total, int):
            total = None
        return body.get("result"), total

    # -- B20: uploads and downloads ------------------------------------------

    async def upload(
        self,
        path: str,
        source: Path | bytes,
        *,
        filename: str | None = None,
        params: dict[str, Any] | None = None,
        data: dict[str, str] | None = None,
        method: str = "POST",
    ) -> Any:
        """Two-step upload: an empty request to ``path`` must redirect; the multipart body (field ``file``,
        plus form fields ``data``) then goes to the Location. Returns the second response's ``result``."""
        method = method.upper()
        url = self._url(path)
        if isinstance(source, bytes):
            if not filename:
                raise ToolError("Internal error: an in-memory upload needs a file name.")
            content = source
            name = filename
        else:
            content = None
            name = filename or source.name
        first = await self._send(method, url, params=params)
        if first.status_code not in REDIRECT_STATUSES:
            body = _json_or_none(first)
            if not 200 <= first.status_code < 300 or reports_failure(body):
                raise self._api_error(first, method, path, body)
            raise DoorayApiError(
                first.status_code, _result_code(_header(body)), "upload endpoint did not redirect", method, path,
                detail=f"The upload endpoint did not redirect (HTTP {first.status_code}), so the file was not sent.",
            )
        target = await self._follow(first, url)
        if content is None:
            with open(source, "rb") as fh:
                second = await self._client.request(method, target, files={"file": (name, fh)}, data=data or None)
        else:
            second = await self._client.request(method, target, files={"file": (name, content)}, data=data or None)
        target_path = urlsplit(target).path
        log.debug("%s %s -> %s", method, target_path, second.status_code)
        body = _json_or_none(second)
        if not 200 <= second.status_code < 300 or reports_failure(body):
            raise self._api_error(second, method, target_path, body)
        if isinstance(body, dict):
            return body.get("result")
        return second.text

    async def download(self, path: str, *, params: dict[str, Any] | None = None) -> Download:
        """GET a file (normally ``params={"media": "raw"}``), following redirects by hand with the
        Authorization header kept. Content-Disposition marks a real file; without it a JSON body whose
        header reports failure is an error."""
        url = self._url(path)
        response = await self._send("GET", url, params=params)
        current = url
        hops = 0
        while response.status_code in REDIRECT_STATUSES:
            hops += 1
            if hops > _MAX_REDIRECTS:
                raise ToolError(f"Too many redirects while downloading {path}.")
            current = await self._follow(response, current)
            response = await self._send("GET", current)
        current_path = urlsplit(current).path
        disposition = response.headers.get("content-disposition")
        if not 200 <= response.status_code < 300:
            raise self._api_error(response, "GET", current_path, _json_or_none(response))
        if not disposition:
            body = _json_or_none(response)
            if reports_failure(body):
                raise self._api_error(response, "GET", current_path, body)
        return Download(
            content=response.content,
            filename=filename_from_disposition(disposition),
            content_type=response.headers.get("content-type"),
        )

