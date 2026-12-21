"""The tool catalogue: exact names, kinds and input-schema conventions of every registered tool."""

import re

import dooray_mcp.tools  # noqa: F401  (registers every tool)
from dooray_mcp.registry import REGISTRY, input_schema

CATALOGUE = {
    "time_now": "read",
    "member_get": "read",
    "member_search": "read",
    "hook_create": "write",
    "hook_get": "read",
    "hook_delete": "destructive",
    "contact_list": "read",
    "contact_get": "read",
    "contact_search": "read",
    "calendar_list": "read",
    "calendar_get": "read",
    "calendar_create": "write",
    "calendar_members_set": "destructive",
    "event_list": "read",
    "event_get": "read",
    "event_create": "write",
    "event_update": "write",
    "event_delete": "destructive",
    "mail_folder_list": "read",
    "mail_list": "read",
    "mail_get": "read",
    "mail_mark": "write",
    "mail_move": "write",
    "task_list": "read",
    "task_list_by_member": "read",
    "task_get": "read",
    "task_create": "write",
    "task_update": "write",
    "task_set_workflow": "write",
    "task_complete": "write",
    "task_set_parent": "write",
    "task_clear_parent": "write",
    "task_move": "write",
    "task_comment_list": "read",
    "task_comment_get": "read",
    "task_comment_create": "write",
    "task_comment_update": "write",
    "task_comment_delete": "destructive",
    "task_file_list": "read",
    "task_file_get": "read",
    "task_file_upload": "write",
    "task_file_delete": "destructive",
    "project_list": "read",
    "project_get": "read",
    "project_find": "read",
    "project_category_list": "read",
    "workflow_list": "read",
    "workflow_create": "write",
    "workflow_update": "write",
    "workflow_delete": "destructive",
    "project_member_list": "read",
    "project_member_get": "read",
    "project_member_add": "write",
    "member_group_list": "read",
    "member_group_get": "read",
    "template_list": "read",
    "template_get": "read",
    "template_create": "write",
    "template_update": "write",
    "template_delete": "destructive",
    "tag_list": "read",
    "tag_get": "read",
    "tag_create": "write",
    "tag_group_update": "write",
    "milestone_list": "read",
    "milestone_get": "read",
    "milestone_create": "write",
    "milestone_update": "write",
    "milestone_delete": "destructive",
    "drive_list": "read",
    "drive_get": "read",
    "drive_file_list": "read",
    "drive_file_get": "read",
    "drive_file_upload": "write",
    "drive_file_rename": "write",
    "drive_file_delete": "destructive",
    "drive_file_replace": "destructive",
    "drive_file_move": "write",
    "drive_file_copy": "write",
    "drive_folder_create": "write",
    "drive_link_list": "read",
    "drive_link_get": "read",
    "drive_link_create": "write",
    "drive_link_update": "write",
    "drive_link_delete": "destructive",
    "wiki_list": "read",
    "wiki_personal_get": "read",
    "wiki_page_list": "read",
    "wiki_page_get": "read",
    "wiki_page_create": "write",
    "wiki_page_update": "write",
    "wiki_page_move": "write",
    "wiki_page_delete": "destructive",
    "wiki_file_upload": "write",
    "wiki_file_delete": "destructive",
    "wiki_comment_list": "read",
    "wiki_comment_get": "read",
    "wiki_comment_create": "write",
    "wiki_comment_update": "write",
    "wiki_comment_delete": "destructive",
    "wiki_link_list": "read",
    "resource_category_list": "read",
    "resource_list": "read",
    "resource_get": "read",
    "reservation_list": "read",
    "reservation_get": "read",
    "reservation_create": "write",
    "reservation_update": "write",
    "reservation_delete": "destructive",
    "channel_list": "read",
    "channel_create": "write",
    "channel_join": "write",
    "channel_leave": "destructive",
    "message_list": "read",
    "message_send": "write",
    "message_update": "write",
    "message_delete": "destructive",
}

_SNAKE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def test_registry_matches_catalogue():
    assert len(CATALOGUE) == 117
    assert set(REGISTRY) == set(CATALOGUE)


def test_kinds_match_catalogue():
    wrong = {name: defn.kind for name, defn in REGISTRY.items() if defn.kind != CATALOGUE.get(name)}
    assert wrong == {}


def test_input_schemas_are_flat_and_snake_case():
    for name, defn in REGISTRY.items():
        schema = input_schema(defn)
        assert schema.get("type") == "object", name
        bad = [key for key in schema.get("properties", {}) if not _SNAKE.match(key)]
        assert bad == [], (name, bad)
        refs = [node for node in _walk(schema) if "$ref" in node or "$defs" in node]
        assert refs == [], name


def test_descriptions_are_present():
    empty = [name for name, defn in REGISTRY.items() if not defn.description.strip()]
    assert empty == []
