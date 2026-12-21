# dooray-mcp-server

[Dooray](https://dooray.com) 의 업무·위키·드라이브·캘린더·메신저·메일을 다루는 [MCP](https://modelcontextprotocol.io) 서버다.

- Dooray 공식 OpenAPI 와 공식 IMAP 만 사용한다. 기본 주소는 `https://api.dooray.com`, `imap.dooray.com:993` 이다.
- 공공·금융 클라우드처럼 주소가 다른 Dooray 는 `DOORAY_API_BASE`·`DOORAY_IMAP_HOST` 로 바꾼다.
- NHN Dooray 의 공식 제품이 아니다.

## 설치

Python 3.12 이상과 [uv](https://docs.astral.sh/uv/) 가 필요하다.

```bash
uvx --from git+https://github.com/DdangJin/dooray-mcp-server dooray-mcp-server
```

MCP 클라이언트 설정 예(Claude Desktop·Claude Code 등):

```json
{
  "mcpServers": {
    "dooray": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/DdangJin/dooray-mcp-server", "dooray-mcp-server"],
      "env": { "DOORAY_API_TOKEN": "<API 토큰>" }
    }
  }
}
```

전송 방식은 stdio 하나다.

## 인증

Dooray 개인 설정의 「API」 메뉴에서 API 토큰을 발급한다.

1. 환경변수 `DOORAY_API_TOKEN` 이 있으면 그 값을 쓴다.
2. 없고 macOS 이면 키체인의 일반 암호 항목(서비스 이름 `dooray-api-token`, `DOORAY_API_TOKEN_KEYCHAIN` 으로 변경 가능)을 읽는다.

```bash
security add-generic-password -U -s dooray-api-token -a "$USER" -w
```

토큰을 찾지 못하면 서버는 안내 문구를 표준 오류로 쓰고 종료 코드 1로 끝난다.

### 메일(IMAP)

메일 도구 5개만 IMAP 자격증명이 필요하다.
Dooray 메일 설정에서 IMAP 을 켜고 IMAP 비밀번호를 만든 뒤 `DOORAY_IMAP_USERNAME`·`DOORAY_IMAP_PASSWORD` 를 설정한다.
설정하지 않으면 메일 도구는 설정 방법을 알려 주는 오류를 돌려주고, 다른 도구는 그대로 동작한다.

- 조회 도구는 메일을 읽음으로 바꾸지 않는다.
- 쓰기는 읽음 표시 변경과 메일함 이동뿐이며 삭제·발송은 하지 않는다.

## 환경변수

| 이름 | 기본값 | 설명 |
|---|---|---|
| `DOORAY_API_TOKEN` | 없음 | Dooray API 토큰 |
| `DOORAY_API_TOKEN_KEYCHAIN` | `dooray-api-token` | macOS 키체인 서비스 이름 |
| `DOORAY_API_BASE` | `https://api.dooray.com` | API 주소(https, 경로 없이). 예: `https://api.gov-dooray.com`. 파일 리다이렉트는 이 주소의 호스트와 `api.` 를 `file-api.` 로 바꾼 호스트만 따라간다 |
| `DOORAY_IMAP_HOST` | `imap.dooray.com` | IMAP 호스트(포트 993 고정) |
| `DOORAY_IMAP_USERNAME` | 없음 | IMAP 로그인(메일 주소 전체) |
| `DOORAY_IMAP_PASSWORD` | 없음 | IMAP 비밀번호 |
| `DOORAY_INLINE_MAX_CHARS` | `25000` | 응답이 이 글자 수를 넘으면 파일로 저장하고 경로를 돌려준다. `0` 이면 끈다 |
| `DOORAY_SCRATCH_DIR` | 시스템 임시 디렉터리 아래 `dooray-mcp` | 자동 저장 파일을 두는 곳. 시작할 때 7일 지난 파일을 지운다 |
| `DOORAY_OUTPUT_ALLOWED_ROOTS` | 없음 | `output_file` 인자가 추가로 쓸 수 있는 디렉터리(`:` 구분, 절대 경로) |
| `DOORAY_INPUT_ALLOWED_ROOTS` | 없음 | 설정하면 `body_file`·`content_file`·`file_path` 읽기를 이 디렉터리와 스크래치 디렉터리로 제한 |
| `DOORAY_MCP_ISSUE_PROMPT` | `1` | `0` 이면 서버 결함으로 보이는 오류에 이슈 제보 안내를 붙이지 않는다 |
| `LOG_LEVEL` | `INFO` | 로그 수준 |

## 안전장치

- 수정 도구는 대상을 먼저 읽은 뒤에만 동작하고, 읽은 뒤 서버 쪽 내용이 바뀌었으면 거부한다(`force=true` 로 덮어쓸 때는 버려지는 내용을 스크래치 디렉터리에 남긴다).
- 나가는 본문에 개인 키 블록이나 사용 중인 API 토큰이 있으면 보내지 않는다.
- 자격증명 파일(`~/.ssh`, `.env` 등)은 `body_file` 등으로 읽지 않는다.
- 공식 API 에 없는 기능(프로젝트 태그 이름·색 수정과 태그 삭제)은 제공하지 않는다. Dooray 웹 UI 에서 한다.
- 서버 자체 결함으로 보이는 오류(예상하지 못한 예외, Dooray 응답 형태가 코드의 예상과 다름)에는 이슈 제보 안내를 붙인다.
  - 에이전트가 사용자에게 제보할지 묻고, 사용자가 원하면 링크를 연다. 자동으로 제출하지 않는다.
  - 링크에는 서버 버전·도구 이름·고정 진단 코드·Python·mcp·OS 종류만 들어간다. 오류 문구·인자·응답 내용은 넣지 않는다.
  - Dooray API 오류, 안전장치 거부, 잘못된 인자에는 붙이지 않는다.

## 도구

<!-- tools:start -->
도구 117개.

#### 공통·주소록

| 도구 | 종류 | 설명 |
|---|---|---|
| `contact_get` | 읽기 | Read one personal address-book contact in full (name, company, job title, phones, e-mails, note). |
| `contact_list` | 읽기 | List the caller's personal address-book contacts page by page, including phones, e-mails and notes. |
| `contact_search` | 읽기 | Search the caller's personal address book by keyword and return matching contact summaries (id, name, nickname, company, department, jobTitle, emailAddress). |
| `hook_create` | 쓰기 | Create an incoming webhook that lets an external service (GitHub, Jenkins, Jira, a generic sender, ...) post messages into the given projects. |
| `hook_delete` | 삭제·교체 | Delete an incoming webhook; external services that still post to its URL will stop reaching Dooray. |
| `hook_get` | 읽기 | Read one incoming webhook: its name, service type, connected projects and webhook URL. |
| `member_get` | 읽기 | Read one organization member (name, userCode, nickname, e-mail, locale, time zone) by organizationMemberId; without member_id it returns the member record of the API token's owner, which is how to learn your own member id. |
| `member_search` | 읽기 | Search organization members by part of their name to find an organizationMemberId for assignee, mention or messenger arguments of other tools. |
| `time_now` | 읽기 | Return the current local date and time of the machine running this server as an ISO 8601 string with a UTC offset and second precision (for example 2026-12-21T14:05:09+09:00). |

#### 캘린더

| 도구 | 종류 | 설명 |
|---|---|---|
| `calendar_create` | 쓰기 | Create a new private calendar owned by the caller. |
| `calendar_get` | 읽기 | Read one calendar including its calendarMemberList, and remember that read so calendar_members_set may replace the member list. |
| `calendar_list` | 읽기 | List the calendars the caller can see, with the caller's role in each (me.role: owner, all, view, ...) and no member lists. |
| `calendar_members_set` | 삭제·교체 | Replace the ENTIRE member list of a calendar with the given list; every current member you leave out is removed and the current owner cannot be removed or demoted. |
| `event_create` | 쓰기 | Create one event in one calendar; call once per calendar to create it in several. |
| `event_delete` | 삭제·교체 | Delete one event or a range of a recurring series; this cannot be undone. |
| `event_get` | 읽기 | Read one event in full (body, attendees, files) and remember that read so event_update and event_delete may change it. |
| `event_list` | 읽기 | List events in a time range across all visible calendars or the given calendar_ids. |
| `event_update` | 쓰기 | Update one event or a range of a recurring series with the full new event. |

#### 메일

| 도구 | 종류 | 설명 |
|---|---|---|
| `mail_folder_list` | 읽기 | List the account's Dooray mail folders (IMAP mailboxes) with total and unread mail counts and their special-use role (\Trash, \Junk, \Drafts, \Sent, \Archive), in server order. |
| `mail_get` | 읽기 | Read one mail: headers, the plain-text body (an HTML-only body is converted to text) and the attachment list (file name, type, size; attachment content is never downloaded). |
| `mail_list` | 읽기 | List the mails of one mailbox, newest first by UID, one page at a time: UID, Date header, server arrival time, sender, subject and read state, optionally filtered to unread mails and by subject and sender text (both filters together must match). |
| `mail_mark` | 쓰기 | Mark mails read or unread by UID; changes only the \Seen flag (IMAP UID STORE +/-FLAGS.SILENT) and never deletes, moves or sends mail. |
| `mail_move` | 쓰기 | Move mails by UID to another mailbox of the same account (IMAP UID MOVE). |

#### 업무

| 도구 | 종류 | 설명 |
|---|---|---|
| `task_clear_parent` | 쓰기 | Detach a task from its parent so it becomes a top-level task. |
| `task_complete` | 쓰기 | Mark a task as done (its project's completed workflow). |
| `task_create` | 쓰기 | Create a task in a project with subject, body (inline or body_file), assignees, CC, due date, milestone, tags (names or ids; mandatory tag groups are checked) and priority. |
| `task_get` | 읽기 | Read one task in full (subject, body, assignees, tags with names, milestone, workflow, dates, attachments) by task id, task URL, or project_id plus task number. |
| `task_list` | 읽기 | List one page of a project's tasks, filtered by author, assignee, CC, tags, parent task, number, workflow, milestone, subject or dates. |
| `task_list_by_member` | 읽기 | Collect the tasks a member is assigned to and/or CC'd on, across the given projects or across every project you can access, newest first, closed tasks included. |
| `task_move` | 쓰기 | Move a task to another project. |
| `task_set_parent` | 쓰기 | Make a task a subtask of another task. |
| `task_set_workflow` | 쓰기 | Change a task's workflow (status), or with member_id the workflow of one assignee only. |
| `task_update` | 쓰기 | Change a task's subject, body, assignees, CC, tags, milestone, due date or priority. |

#### 업무 댓글

| 도구 | 종류 | 설명 |
|---|---|---|
| `task_comment_create` | 쓰기 | Add a comment to a task, from inline content or a local file, optionally attaching files already uploaded with task_file_upload. |
| `task_comment_delete` | 삭제·교체 | Delete one task comment permanently (cannot be undone). |
| `task_comment_get` | 읽기 | Read one task comment with its attached files. |
| `task_comment_list` | 읽기 | List a task's comments page by page (oldest first unless order=-createdAt), optionally only those written by given members. |
| `task_comment_update` | 쓰기 | Replace the entire body of an existing task comment. |

#### 업무 첨부

| 도구 | 종류 | 설명 |
|---|---|---|
| `task_file_delete` | 삭제·교체 | Delete a task attachment permanently. |
| `task_file_get` | 읽기 | Read a task attachment's metadata (media='meta') or download it (media='raw'). |
| `task_file_list` | 읽기 | List the files attached to a task (id, name, size, mime type, creator, creation time). |
| `task_file_upload` | 쓰기 | Attach a local file to a task. |

#### 프로젝트

| 도구 | 종류 | 설명 |
|---|---|---|
| `member_group_get` | 읽기 | Get one member group with its members (id and name). |
| `member_group_list` | 읽기 | List a project's member groups (id, code, project). |
| `milestone_create` | 쓰기 | Create a milestone in a project. |
| `milestone_delete` | 삭제·교체 | Delete a milestone from a project. |
| `milestone_get` | 읽기 | Get one milestone's status and period (startedAt, endedAt, closedAt, createdAt, updatedAt). |
| `milestone_list` | 읽기 | List a project's milestones with status and period. |
| `milestone_update` | 쓰기 | Change a milestone's name, status or period; at least one of name, status, started_at, ended_at is required. |
| `project_category_list` | 읽기 | List the project categories defined on the Dooray admin page (id, name, order, parent category id). |
| `project_find` | 읽기 | Find one of your active projects by its code and return its summary with the project id. |
| `project_get` | 읽기 | Get one project's details by id, including its wiki and drive ids. |
| `project_list` | 읽기 | List the active projects you belong to, personal workspaces included. |
| `project_member_add` | 쓰기 | Add an organization member to a project as a member or an admin. |
| `project_member_get` | 읽기 | Get one project member's role by organization member id; the name is looked up separately and is null when that lookup failed. |
| `project_member_list` | 읽기 | List a project's members with their role (admin, member, postuser or leaver), optionally filtered by roles. |
| `tag_create` | 쓰기 | Create a tag in a project. |
| `tag_get` | 읽기 | Get one tag's name, color and tag group (null when the tag has no group). |
| `tag_group_update` | 쓰기 | Set a project tag group's mandatory and/or select-one flag; a flag that is not passed keeps its value. |
| `tag_list` | 읽기 | List a project's tags with color and tag group. |
| `template_create` | 쓰기 | Create a task template in a project. |
| `template_delete` | 삭제·교체 | Delete a task template from a project. |
| `template_get` | 읽기 | Get one task template with its body and guide, assignees, tags, milestone and due date. |
| `template_list` | 읽기 | List a project's task templates. |
| `template_update` | 쓰기 | Update a task template; fields you omit keep their current value. |
| `workflow_create` | 쓰기 | Create a workflow (task status) in a project. |
| `workflow_delete` | 삭제·교체 | Delete a workflow (task status) and move the tasks in it to the status given by move_tasks_to. |
| `workflow_list` | 읽기 | List a project's workflows (task statuses) with id, name, order, per-locale names and class: backlog (waiting), registered (to do), working (in progress) or closed (done). |
| `workflow_update` | 쓰기 | Change a workflow's name, order, class or locale names. |

#### 드라이브

| 도구 | 종류 | 설명 |
|---|---|---|
| `drive_file_copy` | 쓰기 | Copy a drive file into a folder; the original stays where it is. |
| `drive_file_delete` | 삭제·교체 | Move a drive file to the drive's trash (recoverable, the default) or erase it for good with permanent=true (cannot be undone). |
| `drive_file_get` | 읽기 | Read a drive file's metadata (media='meta', the default) or download its content (media='raw'). |
| `drive_file_list` | 읽기 | List the files and folders of a drive (not only folders), optionally the children of one folder. |
| `drive_file_move` | 쓰기 | Move a drive file into another folder of the same drive; moving it into the trash folder trashes it. |
| `drive_file_rename` | 쓰기 | Rename a drive file. |
| `drive_file_replace` | 삭제·교체 | Replace a drive file's content with a local file, keeping its name and folder. |
| `drive_file_upload` | 쓰기 | Upload a new file into a drive folder from a local file (file_path) or from text (content with file_name). |
| `drive_folder_create` | 쓰기 | Create a folder inside a drive folder. |
| `drive_get` | 읽기 | Read one drive with its member list (organizationMemberId and role). |
| `drive_link_create` | 쓰기 | Create a shared link for a drive file. |
| `drive_link_delete` | 삭제·교체 | Delete one shared link of a drive file; the link stops working and cannot be restored. |
| `drive_link_get` | 읽기 | Read one shared link of a drive file. |
| `drive_link_list` | 읽기 | List all shared links of a drive file (empty when there are none). |
| `drive_link_update` | 쓰기 | Change a shared link of a drive file by sending its full settings. |
| `drive_list` | 읽기 | List the drives you can access, personal drive included. |

#### 위키

| 도구 | 종류 | 설명 |
|---|---|---|
| `wiki_comment_create` | 쓰기 | Add one comment to a wiki page. |
| `wiki_comment_delete` | 삭제·교체 | Permanently delete one comment of a wiki page. |
| `wiki_comment_get` | 읽기 | Read one comment of a wiki page and mark it as read, which wiki_comment_update and wiki_comment_delete require. |
| `wiki_comment_list` | 읽기 | Read one page of a wiki page's comments (id, page, createdAt, modifiedAt, creator, body) and mark each returned comment as read, which wiki_comment_update requires. |
| `wiki_comment_update` | 쓰기 | Replace a wiki comment's entire text. |
| `wiki_file_delete` | 삭제·교체 | Permanently delete one file attached to a wiki page. |
| `wiki_file_upload` | 쓰기 | Attach one local file to a wiki page and return {id, pageFileId, attachFileId}. |
| `wiki_link_list` | 읽기 | List the shared links of a wiki page (id, scope, includeDescendants, sharedLink). |
| `wiki_list` | 읽기 | List the wikis this token can access (project wikis and the personal wiki), one page at a time. |
| `wiki_page_create` | 쓰기 | Create a new page in a wiki under the given parent page, with a subject and a markdown body (inline in page.body or from content_file). |
| `wiki_page_delete` | 삭제·교체 | Delete one wiki page. |
| `wiki_page_get` | 읽기 | Read one wiki page: metadata (subject, wikiId, version, parentPageId, files with their pageFileId ids) and its body. |
| `wiki_page_list` | 읽기 | List the pages one level below a parent page of a wiki (id, subject, creator, wikiId, version, parentPageId, root, createdAt, updatedAt). |
| `wiki_page_move` | 쓰기 | Move a wiki page under another parent page, optionally into another wiki and to a given sibling position. |
| `wiki_page_update` | 쓰기 | Replace a wiki page's whole body and/or rename it. |
| `wiki_personal_get` | 읽기 | Find the caller's personal (private) wiki among the wikis this token can see and return that one wiki object (same shape as a wiki_list item). |

#### 자원 예약

| 도구 | 종류 | 설명 |
|---|---|---|
| `reservation_create` | 쓰기 | Reserve one resource for a time range, optionally repeating. |
| `reservation_delete` | 삭제·교체 | Delete a reservation. |
| `reservation_get` | 읽기 | Read one reservation (or one occurrence of a repeating one). |
| `reservation_list` | 읽기 | List resource reservations that fall inside a time range, optionally limited to some resources. |
| `reservation_update` | 쓰기 | Change a reservation. |
| `resource_category_list` | 읽기 | List the categories of reservable resources (meeting rooms, office equipment, vehicles, ...). |
| `resource_get` | 읽기 | Read one resource's settings: operating hours, reservation unit, whether approval is required, repeat limits, and its users and managers. |
| `resource_list` | 읽기 | List reservable resources, optionally of one category. |

#### 메신저

| 도구 | 종류 | 설명 |
|---|---|---|
| `channel_create` | 쓰기 | Create a messenger channel with the given members and optionally send a first message. |
| `channel_join` | 쓰기 | Join a messenger channel by id. |
| `channel_leave` | 삭제·교체 | Leave a messenger channel. |
| `channel_list` | 읽기 | List the messenger channels I belong to. |
| `message_delete` | 삭제·교체 | Delete a message I sent. |
| `message_list` | 읽기 | Read messages of a messenger channel or thread page by page with message-id cursors: by default the newest messages first, or with after_log_id the messages newer than that id, oldest first. |
| `message_send` | 쓰기 | Send a plain-text message to a channel, directly to a member, or as the first message of a new thread. |
| `message_update` | 쓰기 | Replace the text of a message I sent. |
<!-- tools:end -->

## 개발

개발 명령, 실서버 점검, 버전 규칙, 릴리즈 절차는 [CONTRIBUTING.md](CONTRIBUTING.md) 에 있다.
변경 이력은 [CHANGELOG.md](CHANGELOG.md) 에 있다.

## 라이선스

[Apache-2.0](LICENSE)
