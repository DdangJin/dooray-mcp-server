"""Drive id resolution for file-scoped drive tools (B29 as decided in D4)."""

from __future__ import annotations

from ..context import Context
from ..errors import DoorayApiError, InputError, OwnershipMismatch


def _prefix(tool: str) -> str:
    return f"{tool}: " if tool else ""


async def resolve_drive(
    ctx: Context, file_id: str, drive_id: str | None, *, tool: str = "", notices: list[str] | None = None
) -> str:
    """The drive holding ``file_id``, from GET /drive/v1/files/{file_id}?media=meta.

    - drive_id omitted: the metadata ``driveId`` (a failed lookup propagates; no driveId -> InputError).
    - drive_id given: compared with the metadata; a different drive raises OwnershipMismatch. When the
      lookup itself answers non-2xx (root/trash folders answer 500) the given drive_id is used and a notice
      is appended to ``notices``."""
    fid = str(file_id).strip()
    given = str(drive_id).strip() if drive_id is not None and str(drive_id).strip() else None
    try:
        meta = await ctx.http.get(f"/drive/v1/files/{fid}", params={"media": "meta"})
    except DoorayApiError as exc:
        if given is None or exc.soft:
            raise
        if notices is not None:
            notices.append(
                f"drive_id could not be verified against the file metadata (HTTP {exc.status}); proceeding with the "
                "given drive_id."
            )
        return given
    actual = meta.get("driveId") if isinstance(meta, dict) else None
    if not actual:
        if given is not None:
            if notices is not None:
                notices.append(
                    "drive_id could not be verified against the file metadata (it carried no driveId); proceeding "
                    "with the given drive_id."
                )
            return given
        raise InputError(
            f"{_prefix(tool)}the metadata of file {fid} has no driveId; pass drive_id explicitly (drive_list shows the "
            "drives you can access)."
        )
    actual = str(actual)
    if given is not None and given != actual:
        raise OwnershipMismatch(
            f"{_prefix(tool)}drive_id '{given}' does not hold file '{fid}'; the file lives in drive '{actual}'. Omit "
            "drive_id and it is filled in automatically, or pass the right one."
        )
    return actual
