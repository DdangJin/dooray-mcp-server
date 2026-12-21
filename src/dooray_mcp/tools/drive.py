"""Drive tools: drives, files and folders, and shared links."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import ConfigDict, Field

from ..context import Context
from ..errors import DoorayApiError, GuardRefusal, InputError, ToolError
from ..files import extension_of, source_notice
from ..registry import Args, tool
from ..reply import Reply, list_reply
from ..safety import scan_outbound
from ._drive_ref import resolve_drive

DRIVES = "/drive/v1/drives"
MAX_NAME_LOOKUP_PAGES = 20
NAME_LOOKUP_PAGE_SIZE = 100


def _done(result: Any) -> Any:
    """The API result when it carries something, else a small acknowledgement object."""
    return result if result else {"done": True}


def _file_path(drive_id: str, file_id: str) -> str:
    return f"{DRIVES}/{drive_id}/files/{file_id}"


def _links_path(drive_id: str, file_id: str) -> str:
    return f"{_file_path(drive_id, file_id)}/shared-links"


async def _trash_folder_id(ctx: Context, drive_id: str) -> str:
    """Id of the drive's trash folder (the API only deletes files that already sit in it)."""
    items = await ctx.http.get(
        f"{DRIVES}/{drive_id}/files", params={"type": "folder", "subTypes": "trash", "page": 0, "size": 100}
    )
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and item.get("subType") == "trash" and item.get("id"):
            return str(item["id"])
    raise GuardRefusal(
        "This drive exposes no trash folder, and the API only deletes files that are already in the trash. "
        "Delete the file from the Dooray web UI."
    )


async def _move_file(ctx: Context, drive_id: str, file_id: str, destination_id: str) -> Any:
    return await ctx.http.post(
        f"{_file_path(drive_id, file_id)}/move", json={"destinationFileId": destination_id}
    )


async def upload_to_folder(
    ctx: Context, drive_id: str, parent_id: str, source: Path | bytes, filename: str | None
) -> Any:
    """Two-step upload (B20) into a folder; returns the new file's metadata."""
    path = f"{DRIVES}/{drive_id}/files"
    try:
        return await ctx.http.upload(path, source, filename=filename, params={"parentId": parent_id})
    except DoorayApiError as exc:
        second_step = exc.path != path and exc.api_message != "upload endpoint did not redirect"
        if not (isinstance(source, Path) and second_step):
            raise
        raise DoorayApiError(
            exc.status,
            exc.code,
            exc.api_message,
            exc.method,
            exc.path,
            result=exc.result,
            body_text=exc.body_text,
            detail=f"{exc} The local file {source} had already been read and sent when this failure was reported.",
        ) from exc


# ---------------------------------------------------------------------------
# drives


class DriveListArgs(Args):
    project_id: str | None = Field(
        None,
        description="Keep only the drives of this project. Applied to the response; the API has no such filter.",
    )
    type: Literal["private", "project"] | None = Field(
        None, description="'private' = personal drive, 'project' = project drives. Omit to read every drive."
    )
    scope: Literal["private", "public"] | None = Field(
        None, description="Visibility of project drives; meaningful together with type='project'."
    )
    state: Literal["active", "archived"] | None = Field(None, description="Drive state; the server default is active.")


def _project_of(drive: Any) -> str | None:
    project = drive.get("project") if isinstance(drive, dict) else None
    project_id = project.get("id") if isinstance(project, dict) else None
    return None if project_id is None else str(project_id)


@tool(
    "drive_list",
    kind="read",
    description=(
        "List the drives you can access, personal drive included. Use it to find a drive id; with no type or scope "
        "it merges the personal drive and every public and private project drive. The API ignores paging, so the "
        "whole list comes back at once. It does not return a drive's members (use drive_get) or its files "
        "(use drive_file_list)."
    ),
)
async def drive_list(ctx: Context, args: DriveListArgs) -> Reply:
    state = {"state": args.state}
    if args.type is None and args.scope is None:
        queries: list[dict[str, Any]] = [
            {**state},
            {"type": "project", **state},
            {"type": "project", "scope": "public", **state},
        ]
    else:
        queries = [{"type": args.type, "scope": args.scope, **state}]
    drives: list[Any] = []
    seen: set[str] = set()
    for query in queries:
        result = await ctx.http.get(DRIVES, params=query)
        for item in result if isinstance(result, list) else []:
            key = str(item.get("id")) if isinstance(item, dict) else None
            if key is not None and key in seen:
                continue
            if key is not None:
                seen.add(key)
            drives.append(item)
    notices: list[str] = []
    if args.project_id is not None:
        drives = [d for d in drives if _project_of(d) == args.project_id]
        if not drives:
            if args.type is not None or args.scope is not None:
                applied = ", ".join(f"{k}={v}" for k, v in (("type", args.type), ("scope", args.scope)) if v)
                notices.append(
                    f"No drive of project {args.project_id} matched this filter ({applied}). The filter may exclude "
                    "the project's drive; drop type/scope to search every drive you can access."
                )
            else:
                notices.append(
                    f"No drive was found for project {args.project_id} among the drives you can access. The project "
                    "may have no drive, or you may not be a member."
                )
    return Reply(data=drives, notices=notices)


class DriveGetArgs(Args):
    drive_id: str = Field(description="Drive id, as returned by drive_list.")


@tool(
    "drive_get",
    kind="read",
    description=(
        "Read one drive with its member list (organizationMemberId and role). Use it after drive_list when you "
        "need the members; it does not list the drive's files (use drive_file_list)."
    ),
)
async def drive_get(ctx: Context, args: DriveGetArgs) -> Reply:
    return Reply(data=await ctx.http.get(f"{DRIVES}/{args.drive_id}"))


# ---------------------------------------------------------------------------
# files


class DriveFileListArgs(Args):
    drive_id: str = Field(description="Drive id.")
    parent_id: str | None = Field(
        None,
        description=(
            "Return only the direct children of this folder. Omitted, the whole drive comes back flattened at every "
            "depth (root folder included), which is large: pass it whenever you can. The root folder id is the id "
            "of the item drive_file_list returns for sub_types='root'; the trash folder is sub_types='trash'."
        ),
    )
    type: str | None = Field(None, description="Filter by item type: 'folder' or 'file'.")
    sub_types: str | None = Field(
        None, description="Filter by sub type; verified values are 'root' (root folder) and 'trash' (trash folder)."
    )
    page: int = Field(0, description="Zero-based page number.")
    size: int = Field(
        20,
        description=(
            "Page size. Walk pages until an empty page comes back instead of trusting a short page: the server may "
            "cut the size."
        ),
    )


@tool(
    "drive_file_list",
    kind="read",
    description=(
        "List the files and folders of a drive (not only folders), optionally the children of one folder. Use it "
        "to find file, folder, root and trash ids. It does not return file contents (use drive_file_get). Pass "
        "parent_id whenever possible: without it the whole drive is returned at every depth."
    ),
)
async def drive_file_list(ctx: Context, args: DriveFileListArgs) -> Reply:
    result, total = await ctx.http.get_page(
        f"{DRIVES}/{args.drive_id}/files",
        params={
            "page": args.page,
            "size": args.size,
            "type": args.type,
            "subTypes": args.sub_types,
            "parentId": args.parent_id,
        },
    )
    return list_reply(result, total)


class DriveFileGetArgs(Args):
    file_id: str = Field(description="File id.")
    drive_id: str | None = Field(
        None,
        description=(
            "Drive holding the file. Omitted, it is looked up from the file's metadata; a root or trash folder id "
            "has no metadata, so pass drive_id for those."
        ),
    )
    media: str = Field("meta", description="'meta' returns the file metadata; 'raw' downloads the content.")
    output_file: str | None = Field(
        None,
        description=(
            "media='raw' only: absolute path to save the downloaded bytes to. Must be under the scratch directory "
            "or an operator-allowed output root, and must not exist yet."
        ),
    )


def _saved_pointer(path: Path, size: int, content_type: str | None) -> str:
    return (
        f"Drive file saved to: {path}\n"
        f"Bytes: {size} | Content-Type: {content_type or 'unknown'}\n"
        "The saved copy is byte-identical to the server's; nothing was decoded to text."
    )


@tool(
    "drive_file_get",
    kind="read",
    description=(
        "Read a drive file's metadata (media='meta', the default) or download its content (media='raw'). Raw "
        "content that is valid UTF-8 text comes back inline; anything else, or any download with output_file, is "
        "saved byte for byte to a new file whose path is returned. It does not list folders (use drive_file_list)."
    ),
)
async def drive_file_get(ctx: Context, args: DriveFileGetArgs) -> Reply:
    if args.media not in ("meta", "raw"):
        raise InputError(
            f"drive_file_get: media must be 'meta' (metadata) or 'raw' (download the bytes); got {args.media}. "
            "No request was made."
        )
    notices: list[str] = []
    if args.media == "meta":
        if args.output_file:
            raise InputError(
                "drive_file_get: output_file applies only to media='raw'. Drop it to receive the metadata."
            )
        drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_file_get", notices=notices)
        result = await ctx.http.get(_file_path(drive_id, args.file_id), params={"media": "meta"})
        return Reply(data=result, notices=notices)
    if args.output_file:
        ctx.files.check_output_target(args.output_file)
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_file_get", notices=notices)
    download = await ctx.http.download(_file_path(drive_id, args.file_id), params={"media": "raw"})
    if not args.output_file:
        try:
            return Reply(text=download.content.decode("utf-8"), notices=notices)
        except UnicodeDecodeError:
            pass
    saved = ctx.files.export(
        download.content,
        stem=f"drivefile-{args.file_id}",
        suffix=extension_of(download.filename),
        output_file=args.output_file,
    )
    return Reply(text=_saved_pointer(saved, len(download.content), download.content_type), notices=notices)


class DriveFileUploadArgs(Args):
    drive_id: str = Field(description="Target drive id.")
    parent_id: str = Field(description="Target folder id inside the drive (the root folder id for the top level).")
    file_path: str | None = Field(
        None,
        description=(
            "Absolute path of a local file to upload; its real (symlink-resolved) base name becomes the file name. "
            "Cannot be combined with content/file_name."
        ),
    )
    content: str | None = Field(
        None, description="UTF-8 text to upload as a new file; needs file_name. Upload binaries with file_path."
    )
    file_name: str | None = Field(None, description="File name for a content upload; unused with file_path.")


@tool(
    "drive_file_upload",
    kind="write",
    idempotent=False,
    description=(
        "Upload a new file into a drive folder from a local file (file_path) or from text (content with "
        "file_name). A file with the same name already in that folder is refused with HTTP 409; use "
        "drive_file_replace to overwrite. It returns the new file's metadata including its id."
    ),
)
async def drive_file_upload(ctx: Context, args: DriveFileUploadArgs) -> Reply:
    has_name = bool(args.file_name)
    if args.file_path:
        if args.content is not None or has_name:
            raise InputError("drive_file_upload: Provide exactly one of file_path or the pair content and file_name.")
        source = ctx.files.upload_source(args.file_path, "file_path")
        result = await upload_to_folder(ctx, args.drive_id, args.parent_id, source, None)
        return Reply(data=result, notices=[source_notice(source)])
    if args.content is None and not has_name:
        raise InputError("drive_file_upload: Provide exactly one of file_path or the pair content and file_name.")
    if args.content is None:
        raise InputError(
            "drive_file_upload: content is required when file_name is given; pass the text to save, or upload a "
            "local file with file_path."
        )
    if not has_name:
        raise InputError("drive_file_upload: file_name is required when uploading content.")
    scan_outbound(args.content, ctx.settings.token)
    result = await upload_to_folder(
        ctx, args.drive_id, args.parent_id, args.content.encode("utf-8"), args.file_name
    )
    return Reply(data=result)


class DriveFileRenameArgs(Args):
    file_id: str = Field(description="File id.")
    name: str = Field(description="New file name.")
    drive_id: str | None = Field(None, description="Drive holding the file; omitted, it is looked up from the file.")


@tool(
    "drive_file_rename",
    kind="write",
    idempotent=True,
    description=(
        "Rename a drive file. It fails when another active file in the same folder already has that name. It does "
        "not move the file (use drive_file_move)."
    ),
)
async def drive_file_rename(ctx: Context, args: DriveFileRenameArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_file_rename", notices=notices)
    result = await ctx.http.put(_file_path(drive_id, args.file_id), params={"media": "meta"}, json={"name": args.name})
    return Reply(data=_done(result), notices=notices)


class DriveFileDeleteArgs(Args):
    file_id: str = Field(description="File id.")
    permanent: bool = Field(
        False,
        description="true erases the file for good (cannot be undone); false (default) moves it to the trash.",
    )
    drive_id: str | None = Field(None, description="Drive holding the file; omitted, it is looked up from the file.")


@tool(
    "drive_file_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Move a drive file to the drive's trash (recoverable, the default) or erase it for good with "
        "permanent=true (cannot be undone). The API only deletes files already in the trash, so the file is moved "
        "there first. It does not restore trashed files (use drive_file_move)."
    ),
)
async def drive_file_delete(ctx: Context, args: DriveFileDeleteArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_file_delete", notices=notices)
    meta = await ctx.http.get(_file_path(drive_id, args.file_id), params={"media": "meta"})
    parent = meta.get("parentFile") if isinstance(meta, dict) else None
    in_trash = isinstance(parent, dict) and parent.get("path") == "trash"
    if not in_trash:
        trash_id = await _trash_folder_id(ctx, drive_id)
        await _move_file(ctx, drive_id, args.file_id, trash_id)
    if not args.permanent:
        if in_trash:
            notices.append("The file is already in the trash; nothing to do. Pass permanent=true to erase it for good.")
            outcome = "already_in_trash"
        else:
            notices.append(
                "Moved the file to the drive's trash; it is still recoverable there. Pass permanent=true to erase "
                "it for good."
            )
            outcome = "moved_to_trash"
        return Reply(data={"file_id": args.file_id, "result": outcome}, notices=notices)
    await ctx.http.delete(_file_path(drive_id, args.file_id))
    return Reply(data={"file_id": args.file_id, "result": "permanently_deleted"}, notices=notices)


class DriveFileReplaceArgs(Args):
    file_path: str = Field(description="Absolute path of the local file whose content becomes the new content.")
    file_id: str | None = Field(
        None, description="File to replace. Mutually exclusive with parent_id and name."
    )
    parent_id: str | None = Field(
        None,
        description=(
            "Folder holding the file to replace, used together with name. Replacing changes the file id, so "
            "addressing by name keeps your reference valid."
        ),
    )
    name: str | None = Field(None, description="Exact name of the file directly under parent_id; pairs with parent_id.")
    drive_id: str | None = Field(
        None,
        description=(
            "Drive holding the file. Required when addressing by parent_id and name; with file_id it is looked up "
            "when omitted."
        ),
    )


async def _find_by_name(ctx: Context, drive_id: str, parent_id: str, name: str) -> str:
    """The id of the single file called ``name`` directly under the folder; refuses unless it is unambiguous."""
    matches: list[dict[str, Any]] = []
    exhausted = False
    for page in range(MAX_NAME_LOOKUP_PAGES + 1):
        items = await ctx.http.get(
            f"{DRIVES}/{drive_id}/files",
            params={"parentId": parent_id, "page": page, "size": NAME_LOOKUP_PAGE_SIZE},
        )
        if not items:
            exhausted = True
            break
        matches += [
            i for i in items if isinstance(i, dict) and i.get("type") == "file" and i.get("name") == name
        ]
    if not exhausted:
        raise GuardRefusal(
            f"drive_file_replace: Could not resolve '{name}' in folder {parent_id}: the lookup reads at most "
            f"{MAX_NAME_LOOKUP_PAGES} pages of {NAME_LOOKUP_PAGE_SIZE} entries and the folder did not end within "
            "them, so a same-name duplicate could hide and the wrong file could be replaced. Find the id with "
            "drive_file_list and pass file_id."
        )
    if not matches:
        raise InputError(
            f"drive_file_replace: No file named '{name}' sits directly under folder {parent_id}. If an earlier "
            "replace stopped half way, the content is there under a temporary name ending in "
            "'.replacing-<suffix>'; check with drive_file_list and finish with drive_file_rename. Otherwise use "
            "drive_file_upload to create it."
        )
    if len(matches) > 1:
        listed = "; ".join(
            f"{m.get('id')}, updatedAt {m.get('updatedAt')}, size {m.get('size')}, mimeType {m.get('mimeType')}"
            for m in matches
        )
        raise InputError(
            f"drive_file_replace: Folder {parent_id} holds more than one file named '{name}'; pass file_id from "
            f"these candidates: {listed}."
        )
    return str(matches[0]["id"])


@tool(
    "drive_file_replace",
    kind="destructive",
    idempotent=False,
    description=(
        "Replace a drive file's content with a local file, keeping its name and folder. The file id CHANGES: the "
        "new content is uploaded under a temporary name, the old file goes to the trash (recoverable), and the new "
        "file takes the original name, so links to the old id elsewhere must be updated. Address the file by "
        "file_id, or by drive_id + parent_id + name. It does not edit a file in place or create missing files "
        "(use drive_file_upload)."
    ),
)
async def drive_file_replace(ctx: Context, args: DriveFileReplaceArgs) -> Reply:
    by_name = args.parent_id is not None or args.name is not None
    if args.file_id is not None and by_name:
        raise InputError("drive_file_replace: Address the file with file_id OR with parent_id and name, not both.")
    if args.file_id is None and (args.parent_id is None or args.name is None):
        raise InputError("drive_file_replace: Provide file_id, or both parent_id and name.")
    if args.file_id is None and not args.drive_id:
        raise InputError(
            "drive_file_replace: drive_id is required when addressing by parent_id and name (the folder lookup is "
            "per drive); or pass file_id and let the drive be derived."
        )
    source = ctx.files.upload_source(args.file_path, "file_path")
    notices: list[str] = []
    if args.file_id is None:
        drive_id = str(args.drive_id)
        file_id = await _find_by_name(ctx, drive_id, str(args.parent_id), str(args.name))
    else:
        file_id = args.file_id
        drive_id = await resolve_drive(ctx, file_id, args.drive_id, tool="drive_file_replace", notices=notices)
    meta = await ctx.http.get(_file_path(drive_id, file_id), params={"media": "meta"})
    parent = meta.get("parentFile") if isinstance(meta, dict) else None
    name = meta.get("name") if isinstance(meta, dict) else None
    parent_id = parent.get("id") if isinstance(parent, dict) else None
    if not name or not parent_id:
        raise InputError(
            f"drive_file_replace: File {file_id} has no name or parent folder in its metadata, so the replacement "
            "cannot be put back in the same place."
        )
    parent_id = str(parent_id)
    if parent.get("path") == "trash":
        raise GuardRefusal(
            f"drive_file_replace: File {file_id} is already in the trash; a replacement would be uploaded into the "
            "trash too. Its original folder is not recoverable from the metadata. Pick the target folder with "
            "drive_file_list(type='folder'), then either restore the file with drive_file_move and retry, or upload "
            "it as a new file with drive_file_upload."
        )
    temp_name = f"{name}.replacing-{file_id[-6:]}"
    uploaded = await upload_to_folder(ctx, drive_id, parent_id, source, temp_name)
    new_id = uploaded.get("id") if isinstance(uploaded, dict) else None
    if not new_id:
        raise InputError(
            "drive_file_replace: The upload succeeded but returned no file id, so the new file cannot be renamed "
            f"to '{name}'. A file named '{temp_name}' is left in folder {parent_id}; the original {file_id} is "
            "untouched. Clean up with drive_file_list + drive_file_delete."
        )
    new_id = str(new_id)
    try:
        trash_id = await _trash_folder_id(ctx, drive_id)
        await _move_file(ctx, drive_id, file_id, trash_id)
    except (ToolError, httpx.HTTPError) as exc:
        raise ToolError(
            f"drive_file_replace: Nothing was replaced: the original {file_id} still holds the name '{name}' but "
            f"moving it to the trash failed: {exc}. The uploaded replacement remains in folder {parent_id} as file "
            f"{new_id} named '{temp_name}'. Remove it with drive_file_delete(drive_id='{drive_id}', "
            f"file_id='{new_id}', permanent=true), then retry once the cause is resolved."
        ) from exc
    try:
        await ctx.http.put(_file_path(drive_id, new_id), params={"media": "meta"}, json={"name": name})
    except (ToolError, httpx.HTTPError) as exc:
        raise ToolError(
            f"drive_file_replace: Half done: the original {file_id} is already in the trash and the new file "
            f"{new_id} still carries the temporary name '{temp_name}', so no file in folder {parent_id} is named "
            f"'{name}' right now. The rename failed: {exc}. Finish with drive_file_rename(drive_id='{drive_id}', "
            f"file_id='{new_id}', name='{name}')."
        ) from exc
    notices += [
        f"Replaced '{name}': file {new_id} now holds that name in folder {parent_id}. The previous file {file_id} is "
        "in the drive's trash and is still recoverable.",
        f"The file id CHANGED ({file_id} -> {new_id}); links to the old id in wiki pages, tasks and messenger still "
        "point at the old file and must be updated by the caller.",
        source_notice(source),
    ]
    return Reply(
        data={"file_id": new_id, "previous_file_id": file_id, "name": name, "parent_id": parent_id}, notices=notices
    )


class DriveFileMoveArgs(Args):
    file_id: str = Field(description="File id to move.")
    destination_folder_id: str = Field(
        description=(
            "Destination folder id (the same kind of id as parent_id). The root folder id comes from "
            "drive_file_list(sub_types='root'); moving into the trash folder trashes the file."
        )
    )
    drive_id: str | None = Field(None, description="Drive holding the file; omitted, it is looked up from the file.")


@tool(
    "drive_file_move",
    kind="write",
    idempotent=False,
    description=(
        "Move a drive file into another folder of the same drive; moving it into the trash folder trashes it. "
        "Moving a file that is already in the trash into the trash again fails. It does not change the file name "
        "(use drive_file_rename)."
    ),
)
async def drive_file_move(ctx: Context, args: DriveFileMoveArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_file_move", notices=notices)
    result = await _move_file(ctx, drive_id, args.file_id, args.destination_folder_id)
    return Reply(data=_done(result), notices=notices)


class DriveFileCopyArgs(Args):
    file_id: str = Field(description="File id to copy.")
    destination_folder_id: str = Field(
        description=(
            "Folder to copy into (the same kind of id as parent_id). The root folder id comes from "
            "drive_file_list(sub_types='root')."
        )
    )
    drive_id: str | None = Field(None, description="Drive holding the file; omitted, it is looked up from the file.")
    destination_drive_id: str | None = Field(
        None,
        description=(
            "Drive of the destination folder; omitted, the file's own drive. Copying into another drive is "
            "documented by Dooray but was not exercised by this server's live checks."
        ),
    )


@tool(
    "drive_file_copy",
    kind="write",
    idempotent=False,
    description=(
        "Copy a drive file into a folder; the original stays where it is. The API returns no id for the copy: "
        "find it with drive_file_list on the destination folder. Each call makes another copy."
    ),
)
async def drive_file_copy(ctx: Context, args: DriveFileCopyArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_file_copy", notices=notices)
    destination_drive = (args.destination_drive_id or "").strip() or drive_id
    result = await ctx.http.post(
        f"{_file_path(drive_id, args.file_id)}/copy",
        json={"destinationDriveId": destination_drive, "destinationFileId": args.destination_folder_id},
    )
    notices.append(
        "The copy's id is not in the API response: list the destination folder with drive_file_list "
        f"(drive_id='{destination_drive}', parent_id='{args.destination_folder_id}') to find it."
    )
    return Reply(data=_done(result), notices=notices)


class DriveFolderCreateArgs(Args):
    drive_id: str = Field(description="Target drive id.")
    parent_id: str = Field(description="Parent folder id; the root folder id to create at the top level.")
    name: str = Field(description="Name of the new folder.")


@tool(
    "drive_folder_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a folder inside a drive folder. Find the parent with drive_file_list (the root folder is "
        "sub_types='root'). It does not upload files (use drive_file_upload)."
    ),
)
async def drive_folder_create(ctx: Context, args: DriveFolderCreateArgs) -> Reply:
    result = await ctx.http.post(
        f"{DRIVES}/{args.drive_id}/files/{args.parent_id}/create-folder", json={"name": args.name}
    )
    return Reply(data=_done(result))


# ---------------------------------------------------------------------------
# shared links


class LinkSettings(Args):
    """Shared link settings. Keys beyond the two named ones are passed to the API unchanged."""

    model_config = ConfigDict(extra="allow")

    expiredAt: str | None = Field(  # noqa: N815 - API body key
        None,
        description=(
            "Expiry as an ISO 8601 UTC timestamp such as 2026-11-09T23:59:59Z. The server requires it and answers "
            "HTTP 400 without it."
        ),
    )
    scope: str | None = Field(
        None, description="Who may open the link; observed values 'member' and 'memberAndGuest'."
    )


class DriveLinkListArgs(Args):
    file_id: str = Field(description="File id.")
    drive_id: str | None = Field(None, description="Drive holding the file; omitted, it is looked up from the file.")


@tool(
    "drive_link_list",
    kind="read",
    description=(
        "List all shared links of a drive file (empty when there are none). It does not create or change links "
        "(use drive_link_create, drive_link_update)."
    ),
)
async def drive_link_list(ctx: Context, args: DriveLinkListArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_link_list", notices=notices)
    return Reply(data=await ctx.http.get(_links_path(drive_id, args.file_id)), notices=notices)


class DriveLinkGetArgs(Args):
    file_id: str = Field(description="File id.")
    link_id: str = Field(description="Shared link id, as returned by drive_link_list.")
    drive_id: str | None = Field(
        None, description="Drive holding the file; compared with the file's actual drive when given."
    )


@tool(
    "drive_link_get",
    kind="read",
    description=(
        "Read one shared link of a drive file. Use drive_link_list to find link ids. A wrong drive_id is refused "
        "before the link is requested."
    ),
)
async def drive_link_get(ctx: Context, args: DriveLinkGetArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_link_get", notices=notices)
    result = await ctx.http.get(f"{_links_path(drive_id, args.file_id)}/{args.link_id}")
    return Reply(data=result, notices=notices)


class DriveLinkCreateArgs(Args):
    file_id: str = Field(description="File id.")
    link: LinkSettings = Field(description="Link settings; the server requires expiredAt.")
    drive_id: str | None = Field(None, description="Drive holding the file; omitted, it is looked up from the file.")


@tool(
    "drive_link_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a shared link for a drive file. Include expiredAt in link: the server answers HTTP 400 without it. "
        "When the organization has link sharing turned off the server answers HTTP 500 whatever the body is. It "
        "does not modify existing links (use drive_link_update)."
    ),
)
async def drive_link_create(ctx: Context, args: DriveLinkCreateArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_link_create", notices=notices)
    result = await ctx.http.post(_links_path(drive_id, args.file_id), json=args.link.model_dump(exclude_none=True))
    return Reply(data=result, notices=notices)


class DriveLinkUpdateArgs(Args):
    file_id: str = Field(description="File id.")
    link_id: str = Field(description="Shared link id.")
    link: LinkSettings = Field(
        description=(
            "The complete link settings (scope and expiredAt). Whether the server keeps omitted keys is unverified, "
            "so send both; read the current values first with drive_link_get."
        )
    )
    drive_id: str | None = Field(
        None, description="Drive holding the file; compared with the file's actual drive when given."
    )


@tool(
    "drive_link_update",
    kind="write",
    idempotent=True,
    description=(
        "Change a shared link of a drive file by sending its full settings. Read the current values with "
        "drive_link_get first and send every setting, because omitted keys are not merged. It does not create or "
        "delete links."
    ),
)
async def drive_link_update(ctx: Context, args: DriveLinkUpdateArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_link_update", notices=notices)
    result = await ctx.http.put(
        f"{_links_path(drive_id, args.file_id)}/{args.link_id}", json=args.link.model_dump(exclude_none=True)
    )
    return Reply(data=_done(result), notices=notices)


class DriveLinkDeleteArgs(Args):
    file_id: str = Field(description="File id.")
    link_id: str = Field(description="Shared link id to delete.")
    drive_id: str | None = Field(
        None, description="Drive holding the file; compared with the file's actual drive when given."
    )


@tool(
    "drive_link_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete one shared link of a drive file; the link stops working and cannot be restored. A wrong drive_id "
        "is refused before anything is deleted. It does not delete the file itself."
    ),
)
async def drive_link_delete(ctx: Context, args: DriveLinkDeleteArgs) -> Reply:
    notices: list[str] = []
    drive_id = await resolve_drive(ctx, args.file_id, args.drive_id, tool="drive_link_delete", notices=notices)
    result = await ctx.http.delete(f"{_links_path(drive_id, args.file_id)}/{args.link_id}")
    return Reply(data=_done(result), notices=notices)
