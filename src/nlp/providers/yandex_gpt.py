import json
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from src.config import Settings
from src.nlp.contracts import ParsedCommand

logger = logging.getLogger(__name__)


class YandexGptProvider:
    name = "yandex"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._general_prompt_path = Path(settings.llm_general_prompt_path)
        self._general_tools_path = Path(settings.llm_general_tools_path)
        self._card_prompt_path = Path(settings.llm_card_prompt_path)
        self._debug_dir = Path("debug_logs/llm_requests")
        self._debug_dir.mkdir(parents=True, exist_ok=True)
        self._general_tools = self._load_general_tools()
        self._headers = {
            "Authorization": f"Api-Key {settings.yandex_gpt_api_key}",
            "x-folder-id": settings.yandex_gpt_folder_id,
            "Content-Type": "application/json",
        }

    def _load_general_tools(self) -> list[dict[str, Any]]:
        try:
            raw = self._general_tools_path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ValueError(f"Tools file not found: {self._general_tools_path}") from exc
        except OSError as exc:
            raise ValueError(f"Failed to read tools file: {self._general_tools_path}") from exc

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Tools file is not valid JSON: {self._general_tools_path}") from exc
        if isinstance(parsed, dict):
            if isinstance(parsed.get("tools"), list):
                return [item for item in parsed["tools"] if isinstance(item, dict)]
            raise ValueError(f"Tools file has invalid format: {self._general_tools_path}")
        if isinstance(parsed, list):
            return [item for item in parsed if isinstance(item, dict)]
        raise ValueError(f"Tools file has invalid format: {self._general_tools_path}")

    async def parse(self, text: str, llm_context: dict[str, Any] | None = None) -> ParsedCommand:
        context = llm_context or {}
        prompt_mode = str(context.get("mode") or "general")
        system_prompt = self._build_system_prompt(prompt_mode, context)
        history_messages = _build_history_messages(context.get("history"))
        payload = self._build_payload(
            system_prompt=system_prompt,
            history_messages=history_messages,
            user_text=text,
        )
        use_tool_calls_protocol = prompt_mode in {"general", "card_context"}
        if use_tool_calls_protocol:
            payload["tools"] = self._general_tools
            payload["tool_choice"] = "required"
        logger.info("LLM_REQUEST_PAYLOAD=%s", json.dumps(payload, ensure_ascii=False))
        data = await self._call_llm(payload)
        primary_text = _extract_text_from_response(data)

        if use_tool_calls_protocol:
            command = _extract_command_from_tool_response(data, raw_text=text)
            # Переходная совместимость для старых карточных ответов в JSON-тексте.
            if (
                prompt_mode == "card_context"
                and command.action == "unknown"
                and not command.operations
                and primary_text.strip().startswith("{")
            ):
                try:
                    command = _extract_command_from_text(primary_text, text)
                except Exception:
                    pass
            _write_debug_trace(
                debug_dir=self._debug_dir,
                mode=prompt_mode,
                request_parts=_collect_request_parts(payload, context),
                request_user_text=text,
                response_raw=data,
                response_text=primary_text,
                repaired_response_text="",
            )
            return command

        command = _extract_command_from_text(primary_text, text)

        _write_debug_trace(
            debug_dir=self._debug_dir,
            mode=prompt_mode,
            request_parts=_collect_request_parts(payload, context),
            request_user_text=text,
            response_raw=data,
            response_text=primary_text,
            repaired_response_text="",
        )
        return command

    def _build_payload(
        self,
        *,
        system_prompt: str,
        history_messages: list[dict[str, str]],
        user_text: str,
        extra_system_notice: str = "",
    ) -> dict[str, Any]:
        messages: list[dict[str, str]] = [{"role": "system", "text": system_prompt}, *history_messages]
        if extra_system_notice.strip():
            messages.append({"role": "system", "text": extra_system_notice.strip()})
        messages.append({"role": "user", "text": user_text})
        return {
            "modelUri": self._settings.yandex_gpt_model_uri,
            "completionOptions": {"stream": False, "temperature": 0.1, "maxTokens": 2000},
            "messages": messages,
        }

    async def _call_llm(self, payload: dict[str, Any]) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=self._settings.http_timeout_seconds) as client:
            response = await client.post(
                self._settings.yandex_gpt_api_url,
                headers=self._headers,
                json=payload,
            )
            response.raise_for_status()
            data = response.json()
        logger.info("LLM_RAW_RESPONSE=%s", json.dumps(data, ensure_ascii=False))
        return data

    def _build_system_prompt(self, mode: str, context: dict[str, Any]) -> str:
        prompt_path = self._card_prompt_path if mode == "card_context" else self._general_prompt_path
        try:
            template = prompt_path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ValueError(f"Prompt file not found: {prompt_path}") from exc
        except OSError as exc:
            raise ValueError(f"Failed to read prompt file: {prompt_path}") from exc

        placeholders = {
            "board_snapshot": str(context.get("board_snapshot") or ""),
            "labels_list": str(context.get("labels_list") or "—"),
            "card_context": str(context.get("card_context") or "Контекст карточки не передан."),
            "card_title": str(context.get("card_title") or ""),
            "card_snapshot": str(context.get("card_snapshot") or ""),
            "lists": str(context.get("lists") or "—"),
        }
        for key, value in placeholders.items():
            template = template.replace(f"{{{key}}}", value)
        return template


def _build_history_messages(raw_history: Any) -> list[dict[str, str]]:
    if not isinstance(raw_history, list):
        return []
    output: list[dict[str, str]] = []
    for row in raw_history:
        if not isinstance(row, dict):
            continue
        role = str(row.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        output.append({"role": role, "text": text})
    return output


def _collect_request_parts(payload: dict[str, Any], context: dict[str, Any]) -> list[str]:
    parts = ["system_prompt", "user_message"]
    if isinstance(payload.get("tools"), list) and payload.get("tools"):
        parts.append("tools")
    messages = payload.get("messages")
    if isinstance(messages, list):
        has_history = any(isinstance(item, dict) and item.get("role") in {"user", "assistant"} for item in messages[:-1])
        if has_history:
            parts.append("dialog_history")
    if context.get("board_snapshot"):
        parts.append("board_snapshot")
    if context.get("labels_list"):
        parts.append("labels_list")
    if context.get("card_context"):
        parts.append("card_context")
    return parts


def _extract_text_from_response(response_data: dict[str, Any]) -> str:
    if "result" not in response_data:
        return ""
    alternatives = response_data.get("result", {}).get("alternatives", [])
    if not alternatives:
        return ""
    return str(alternatives[0].get("message", {}).get("text", ""))


def _extract_command_from_tool_response(response_data: dict[str, Any], raw_text: str) -> ParsedCommand:
    alternatives = response_data.get("result", {}).get("alternatives", [])
    if not isinstance(alternatives, list) or not alternatives:
        raise ValueError("Yandex GPT returned empty alternatives")
    alternative = alternatives[0] if isinstance(alternatives[0], dict) else {}
    status = str(alternative.get("status") or "")
    message = alternative.get("message")
    if not isinstance(message, dict):
        message = {}

    if status == "ALTERNATIVE_STATUS_TOOL_CALLS":
        tool_list = message.get("toolCallList")
        tool_calls = []
        if isinstance(tool_list, dict) and isinstance(tool_list.get("toolCalls"), list):
            tool_calls = [row for row in tool_list["toolCalls"] if isinstance(row, dict)]
        return _build_command_from_tool_calls(tool_calls, raw_text=raw_text)

    if status == "ALTERNATIVE_STATUS_FINAL":
        text = str(message.get("text") or "").strip()
        if text:
            logger.warning("LLM returned text instead of tool calls: %s", text[:400])
        # Жестко держим единый контракт: когда tools переданы, ответ должен быть через tool calls.
        raise ValueError("LLM_TOOL_CALLS_REQUIRED_BUT_GOT_TEXT")

    text = str(message.get("text") or "").strip()
    if text:
        safe = text
        return ParsedCommand(
            action="unknown",
            hint=safe,
            llm_reply=safe,
            raw_text=raw_text,
        )
    raise ValueError(f"Unsupported Yandex GPT response status: {status or 'unknown'}")


def _build_command_from_tool_calls(tool_calls: list[dict[str, Any]], raw_text: str) -> ParsedCommand:
    if not tool_calls:
        return ParsedCommand(
            action="unknown",
            hint="Нужны уточнения по запросу.",
            raw_text=raw_text,
        )

    operations: list[dict[str, Any]] = []
    confirmation_text: str | None = None
    dialog_text: str | None = None

    for row in tool_calls:
        function_call = row.get("functionCall")
        if not isinstance(function_call, dict):
            continue
        name = str(function_call.get("name") or "").strip()
        if not name:
            continue
        arguments = _parse_tool_call_arguments(function_call.get("arguments"))
        if name == "request_confirmation":
            plan = str(arguments.get("plan") or "").strip()
            if plan:
                confirmation_text = plan
            continue
        if name == "ask_user":
            q = str(arguments.get("question") or "").strip()
            if q:
                dialog_text = q
            continue
        if name == "reply":
            m = str(arguments.get("message") or "").strip()
            if m:
                dialog_text = m
            continue
        payload = dict(arguments)
        payload["action"] = name
        operations.append(_normalize_action_payload(payload))

    if not operations:
        return ParsedCommand(
            action="unknown",
            hint=dialog_text or confirmation_text or "Нужны уточнения по запросу.",
            needs_confirmation=bool(confirmation_text),
            llm_reply=dialog_text or confirmation_text,
            raw_text=raw_text,
        )

    if len(operations) == 1:
        command = ParsedCommand.model_validate(operations[0])
    else:
        command = ParsedCommand(
            action="multi_action",
            operations=operations,
            raw_text=raw_text,
        )

    if confirmation_text:
        command.needs_confirmation = True
        command.llm_reply = confirmation_text
    if dialog_text:
        command.llm_reply = dialog_text
    command.raw_text = raw_text
    return command


def _parse_tool_call_arguments(raw_arguments: Any) -> dict[str, Any]:
    if isinstance(raw_arguments, dict):
        return raw_arguments
    if isinstance(raw_arguments, str):
        payload = raw_arguments.strip()
        if not payload:
            return {}
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            logger.warning("Invalid tool arguments JSON: %s", payload[:400])
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def _write_debug_trace(
    debug_dir: Path,
    mode: str,
    request_parts: list[str],
    request_user_text: str,
    response_raw: dict[str, Any],
    response_text: str,
    repaired_response_text: str = "",
) -> None:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    file_path = debug_dir / f"{stamp}_{uuid4().hex[:8]}.md"
    lines = [
        f"# LLM Request Trace",
        "",
        f"- mode: {mode}",
        f"- request_parts: {', '.join(request_parts)}",
        "",
        "## Request",
        "",
        "### User text",
        request_user_text,
        "",
        "## Response",
        "",
        "### Full response text",
        response_text or "(empty)",
        "",
        "### Repaired response text",
        repaired_response_text or "(no repair needed)",
        "",
        "### Raw API response",
        "```json",
        json.dumps(response_raw, ensure_ascii=False, indent=2),
        "```",
        "",
    ]
    try:
        file_path.write_text("\n".join(lines), encoding="utf-8")
        logger.info("LLM_TRACE_FILE=%s", str(file_path))
    except OSError:
        logger.exception("Failed to write LLM trace file")


def _extract_command_from_text(raw_text_out: str, raw_text: str) -> ParsedCommand:
    if not raw_text_out:
        raise ValueError("Yandex GPT returned empty response")
    logger.info("LLM_TEXT_RESPONSE=%s", raw_text_out)
    try:
        parsed = _parse_json_payload(raw_text_out)
    except json.JSONDecodeError:
        logger.warning("Yandex GPT returned non-JSON payload: %s", raw_text_out[:500])
        if _looks_like_plain_text_response(raw_text_out):
            excerpt = _short_excerpt(raw_text_out)
            raise ValueError(f"LLM_PLAIN_TEXT_RESPONSE: {excerpt}")
        raise ValueError("Yandex GPT response is not valid JSON")
    logger.info("LLM_PARSED_JSON=%s", json.dumps(parsed, ensure_ascii=False))

    cmd = _build_command(parsed, raw_text=raw_text)
    cmd.raw_text = raw_text
    return cmd


def _parse_json_payload(raw_text: str) -> dict[str, Any]:
    payload = raw_text.strip()
    if payload.startswith("```"):
        payload = re.sub(r"^```(?:json)?\s*", "", payload, flags=re.IGNORECASE)
        payload = re.sub(r"\s*```$", "", payload)
    return json.loads(payload)


def _looks_like_plain_text_response(raw_text: str) -> bool:
    payload = raw_text.strip()
    if not payload:
        return False
    if payload.startswith("{") or payload.startswith("```"):
        return False
    return True


def _short_excerpt(raw_text: str, max_len: int = 160) -> str:
    compact = " ".join(raw_text.strip().split())
    if len(compact) <= max_len:
        return compact
    return f"{compact[:max_len].rstrip()}..."


def _build_command(parsed: dict[str, Any], raw_text: str) -> ParsedCommand:
    reply = str(parsed.get("reply") or "").strip() or None
    if isinstance(parsed.get("actions"), list):
        actions = [item for item in parsed["actions"] if isinstance(item, dict)]
        normalized_actions = [_normalize_action_payload(item) for item in actions]
        need_confirmation = bool(parsed.get("need_confirmation", False))
        if not normalized_actions:
            return ParsedCommand(
                action="unknown",
                hint=reply or "Нужны уточнения по запросу.",
                needs_confirmation=False,
                llm_reply=reply,
                raw_text=raw_text,
            )
        if len(normalized_actions) == 1:
            command = ParsedCommand.model_validate(normalized_actions[0])
            command.needs_confirmation = need_confirmation
            command.llm_reply = reply
            return command
        return ParsedCommand(
            action="multi_action",
            operations=normalized_actions,
            needs_confirmation=need_confirmation,
            llm_reply=reply,
            raw_text=raw_text,
        )

    normalized = _normalize_action_payload(parsed)
    command = ParsedCommand.model_validate(normalized)
    if reply:
        command.llm_reply = reply
    return command


def _normalize_action_payload(raw: dict[str, Any]) -> dict[str, Any]:
    payload = dict(raw)
    if "action" not in payload and len(payload) == 1:
        first_key = next(iter(payload.keys()))
        nested = payload.get(first_key)
        if isinstance(first_key, str) and isinstance(nested, dict):
            payload = dict(nested)
            payload["action"] = first_key

    action_aliases = {
        "edit_comment": "update_comment",
        "checklist_delete_list": "checklist_remove",
        "checklist_add": "checklist_add_item",
        "checklist_create_list": "checklist_create",
        "checklist_remove_list": "checklist_remove",
        "view_card": "show_card",
        "get_card": "show_card",
        "rename_list": "update_list",
        "update_column": "update_list",
        "rename_column": "update_list",
        "remove_list": "delete_list",
        "delete_column": "delete_list",
    }
    action_name = str(payload.get("action") or "unknown")
    payload["action"] = action_aliases.get(action_name, action_name)

    if "comment_search" in payload and not payload.get("comment"):
        payload["comment"] = payload.get("comment_search")
    if "new_comment" in payload and not payload.get("comment_new_text"):
        payload["comment_new_text"] = payload.get("new_comment")
    if "item" in payload and not payload.get("checklist_item_name"):
        payload["checklist_item_name"] = payload.get("item")
    if "new_item" in payload and not payload.get("checklist_item_new_name"):
        payload["checklist_item_new_name"] = payload.get("new_item")
    if "card_name" in payload:
        if payload.get("action") == "create_card" and not payload.get("title"):
            payload["title"] = payload.get("card_name")
        elif not payload.get("card_title"):
            payload["card_title"] = payload.get("card_name")
    if "card" in payload and not payload.get("card_title"):
        payload["card_title"] = payload.get("card")
    if "title" in payload and payload.get("action") == "show_card" and not payload.get("card_title"):
        payload["card_title"] = payload.get("title")
    if "list" in payload and not payload.get("column"):
        payload["column"] = payload.get("list")
    if "new_list_name" in payload and not payload.get("list_new_name"):
        payload["list_new_name"] = payload.get("new_list_name")
    if payload.get("action") in {"update_list", "delete_list"} and not payload.get("list_name"):
        if payload.get("column"):
            payload["list_name"] = payload.get("column")
        elif payload.get("list"):
            payload["list_name"] = payload.get("list")
    if payload.get("action") == "update_list" and not payload.get("list_new_name"):
        if payload.get("new_name"):
            payload["list_new_name"] = payload.get("new_name")
        elif payload.get("title"):
            payload["list_new_name"] = payload.get("title")

    for forbidden_key in ("card_id", "list_id", "label_id", "new_card_id", "status_text"):
        payload.pop(forbidden_key, None)
    if "items" in payload and not payload.get("checklist"):
        items = payload.get("items")
        if isinstance(items, list):
            payload["checklist"] = items

    raw_operations = payload.get("operations")
    if isinstance(raw_operations, list):
        payload["operations"] = [
            _normalize_action_payload(item) for item in raw_operations if isinstance(item, dict)
        ]
    return payload
