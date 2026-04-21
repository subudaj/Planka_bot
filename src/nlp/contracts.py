from typing import Literal

from pydantic import BaseModel, Field


class ParsedCommand(BaseModel):
    action: Literal[
        "create_card",
        "update_card",
        "delete_card",
        "move_card",
        "add_comment",
        "update_comment",
        "delete_comment",
        "checklist_create",
        "checklist_rename",
        "checklist_remove",
        "checklist_add_item",
        "checklist_update",
        "checklist_delete",
        "checklist_complete",
        "checklist_uncomplete",
        "show_card",
        "create_list",
        "update_list",
        "delete_list",
        "create_label",
        "update_label",
        "delete_label",
        "multi_action",
        "unknown",
    ] = "unknown"
    title: str | None = None
    list_name: str | None = None
    list_new_name: str | None = None
    description: str | None = None
    column: str | None = None
    labels: list[str] = Field(default_factory=list)
    label_name: str | None = None
    label_new_name: str | None = None
    label_color: str | None = None
    checklist: list[str] = Field(default_factory=list)
    checklist_name: str | None = None
    checklist_new_name: str | None = None
    status: str | None = None
    card_title: str | None = None
    card_titles: list[str] = Field(default_factory=list)
    checklist_item_name: str | None = None
    checklist_item_new_name: str | None = None
    checklist_completed: list[bool] = Field(default_factory=list)
    comment: str | None = None
    comment_new_text: str | None = None
    hint: str | None = None
    confidence: float = 0.0
    needs_confirmation: bool = False
    confirmed: bool = False
    missing_fields: list[str] = Field(default_factory=list)
    operations: list[dict] = Field(default_factory=list)
    llm_reply: str | None = None
    raw_text: str = ""


class ParserResult(BaseModel):
    command: ParsedCommand
    provider: str
