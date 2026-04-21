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


def _default_llm_debug_dir() -> Path:
    """Каталог логов рядом с проектом, не зависит от текущей рабочей директории процесса."""
    return Path(__file__).resolve().parent.parent.parent.parent / "debug_logs" / "llm_requests"


def _empty_response_summary() -> dict[str, Any]:
    return {
        "choices_count": 0,
        "finish_reason": "",
        "message_content_preview": "",
        "tool_calls_count": 0,
        "tool_call_names": [],
        "tool_calls_sequence": [],
        "usage": None,
        "note": "",
    }


def _format_llm_transport_error(exc: BaseException) -> str:
    """Текст для лога: сеть, HTTP-код, фрагмент тела ответа при ошибке."""
    if isinstance(exc, httpx.HTTPStatusError):
        parts = [f"HTTP {exc.response.status_code}", str(exc.request.url)]
        try:
            body = exc.response.text
            if body:
                snippet = body.strip()[:1200]
                parts.append(f"body: {snippet}")
        except Exception:
            pass
        return " | ".join(parts)
    if isinstance(exc, httpx.RequestError):
        return f"{type(exc).__name__}: {exc}"
    return f"{type(exc).__name__}: {exc}"


class YandexGptProvider:
    name = "yandex"

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._general_prompt_path = Path(settings.llm_general_prompt_path)
        self._general_tools_path = Path(settings.llm_general_tools_path)
        self._card_prompt_path = Path(settings.llm_card_prompt_path)
        self._snapshot_structure_prompt_path = Path(settings.llm_snapshot_structure_prompt_path)
        self._board_diff_report_prompt_path = Path(settings.llm_board_diff_report_prompt_path)
        self._debug_dir = _default_llm_debug_dir()
        self._debug_dir.mkdir(parents=True, exist_ok=True)
        self._general_tools = self._load_general_tools()
        self._snapshot_structure_prompt = self._load_snapshot_structure_prompt()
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

        tools_raw: list[dict[str, Any]]
        if isinstance(parsed, dict) and isinstance(parsed.get("tools"), list):
            tools_raw = [item for item in parsed["tools"] if isinstance(item, dict)]
        elif isinstance(parsed, list):
            tools_raw = [item for item in parsed if isinstance(item, dict)]
        else:
            raise ValueError(f"Tools file has invalid format: {self._general_tools_path}")

        tools_out: list[dict[str, Any]] = []
        for item in tools_raw:
            # Поддержка двух форматов: {"type":"function","function":...} и {"function":...}.
            if item.get("type") == "function" and isinstance(item.get("function"), dict):
                tools_out.append(item)
                continue
            fn = item.get("function")
            if isinstance(fn, dict):
                tools_out.append({"type": "function", "function": fn})
        if not tools_out:
            raise ValueError(f"No valid tools after parsing: {self._general_tools_path}")
        for i, t in enumerate(tools_out):
            if not isinstance(t, dict) or t.get("type") != "function" or not isinstance(t.get("function"), dict):
                raise ValueError(f"Invalid tool entry at index {i}: must be object with type=function and function object")
        return tools_out

    def _load_snapshot_structure_prompt(self) -> str:
        try:
            return self._snapshot_structure_prompt_path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ValueError(f"Snapshot structure prompt file not found: {self._snapshot_structure_prompt_path}") from exc
        except OSError as exc:
            raise ValueError(f"Failed to read snapshot structure prompt file: {self._snapshot_structure_prompt_path}") from exc

    async def parse(self, text: str, llm_context: dict[str, Any] | None = None) -> ParsedCommand:
        context = llm_context or {}
        ptr = context.get("pipeline_trace")
        mode = str(context.get("mode") or "general")
        system_prompt, prompt_meta = self._build_system_prompt_with_meta(mode, context)
        history_messages = _build_history_messages(context.get("history"))
        payload = self._build_payload(system_prompt=system_prompt, history_messages=history_messages, user_text=text)

        logger.info("LLM_REQUEST_PAYLOAD=%s", json.dumps(payload, ensure_ascii=False))

        request_summary = _build_request_summary(
            endpoint=self._settings.yandex_gpt_api_url,
            mode=mode,
            payload=payload,
            context=context,
            prompt_meta=prompt_meta,
            tools_path=self._general_tools_path,
        )

        if ptr is not None and hasattr(ptr, "add"):
            msgs = payload.get("messages")
            nmsg = len(msgs) if isinstance(msgs, list) else 0
            ptr.add(
                "02a_llm_payload_ready",
                True,
                f"messages={nmsg} tools_count={len(self._general_tools)} endpoint_set=yes",
            )

        try:
            response_data = await self._call_llm(payload)
        except Exception as exc:
            transport_err = _format_llm_transport_error(exc)
            if ptr is not None and hasattr(ptr, "add"):
                ptr.add("02b_yandex_http", False, f"нет ответа или ошибка сети/HTTP: {transport_err}")
            rs = _empty_response_summary()
            rs["note"] = "Ответ от API не получен (ошибка до разбора JSON тела)."
            _write_debug_trace(
                debug_dir=self._debug_dir,
                request_summary=request_summary,
                response_summary=rs,
                routing_summary={
                    "parse_error": transport_err,
                    "text_source": "transport_failure",
                },
                request_payload=payload,
            )
            raise

        if ptr is not None and hasattr(ptr, "add"):
            ptr.add("02b_yandex_http", True, "ответ от Yandex получен (HTTP OK, тело JSON)")
        top_keys = list(response_data.keys())[:12] if isinstance(response_data, dict) else []
        if ptr is not None and hasattr(ptr, "add"):
            ptr.add("02c_yandex_response_received", True, f"json_top_keys={top_keys}")

        response_summary = _build_response_summary(response_data)
        try:
            command, routing = _extract_command_from_openai_response(response_data, raw_text=text)
        except Exception as exc:
            if ptr is not None and hasattr(ptr, "add"):
                extra = ""
                seq_err = response_summary.get("tool_calls_sequence") or []
                if isinstance(seq_err, list) and seq_err:
                    parts_err = [str(x.get("name") or "?") for x in seq_err if isinstance(x, dict)]
                    extra = " | llm_tools_order=" + " → ".join(parts_err)[:320]
                ptr.add("02d_parse_llm_response", False, f"{exc!s}{extra}")
            _write_debug_trace(
                debug_dir=self._debug_dir,
                request_summary=request_summary,
                response_summary=response_summary,
                routing_summary={"parse_error": str(exc)},
                request_payload=payload,
                response_data=response_data,
            )
            raise

        if ptr is not None and hasattr(ptr, "add"):
            detail_ok = f"routing={routing.get('text_source', '')} actions={routing.get('actions_count', 0)}"
            seq_ok = response_summary.get("tool_calls_sequence") or []
            if isinstance(seq_ok, list) and seq_ok:
                parts_ok = [str(x.get("name") or "?") for x in seq_ok if isinstance(x, dict)]
                detail_ok += " llm_tools_order=" + " → ".join(parts_ok)[:400]
            ptr.add("02d_parse_llm_response", True, detail_ok)

        _write_debug_trace(
            debug_dir=self._debug_dir,
            request_summary=request_summary,
            response_summary=response_summary,
            routing_summary=routing,
            request_payload=payload,
            response_data=response_data,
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
        messages: list[dict[str, str]] = [{"role": "system", "content": system_prompt}, *history_messages]
        if extra_system_notice.strip():
            messages.append({"role": "system", "content": extra_system_notice.strip()})
        messages.append({"role": "user", "content": user_text})
        return {
            "model": self._settings.yandex_gpt_model_uri,
            "messages": messages,
            "tools": self._general_tools,
            "tool_choice": "auto",
            "temperature": 0.1,
            "max_tokens": 4096,
            "stream": False,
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

    def _build_system_prompt_with_meta(self, mode: str, context: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        prompt_path = self._card_prompt_path if mode == "card_context" else self._general_prompt_path
        try:
            template = prompt_path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ValueError(f"Prompt file not found: {prompt_path}") from exc
        except OSError as exc:
            raise ValueError(f"Failed to read prompt file: {prompt_path}") from exc

        placeholders = {
            "board_snapshot": str(context.get("board_snapshot") or ""),
            "card_context": str(context.get("card_context") or "Контекст карточки не передан."),
            "card_title": str(context.get("card_title") or ""),
            "card_snapshot": str(context.get("card_snapshot") or ""),
            "lists": str(context.get("lists") or "—"),
            "labels_list": str(context.get("labels_list") or ""),
        }
        keys_in_template = _unique_placeholder_keys_in_template(template)
        mode_log = "card" if mode == "card_context" else "general"
        prompt_meta: dict[str, Any] = {
            "mode_log": mode_log,
            "mode_internal": mode,
            "system_prompt_file": str(prompt_path.as_posix()),
            "snapshot_structure_prompt_file": str(self._snapshot_structure_prompt_path.as_posix()),
            "template_placeholder_keys": keys_in_template,
            "substitution_details": [],
        }
        for key in keys_in_template:
            raw = placeholders.get(key, "")
            subst = str(raw)
            prompt_meta["substitution_details"].append(
                {
                    "key": key,
                    "in_template": True,
                    "chars_after_subst": len(subst),
                    "empty": len(subst.strip()) == 0,
                }
            )
        keys_in_template_set = set(keys_in_template)
        prompt_meta["context_fields_not_in_prompt_template"] = [
            {"key": k, "chars": len(str(placeholders.get(k, "")))}
            for k in placeholders
            if k not in keys_in_template_set
        ]
        for key, value in placeholders.items():
            template = template.replace(f"{{{key}}}", str(value))
        addon = str(self._snapshot_structure_prompt or "").strip()
        if addon:
            template = (
                f"{template.rstrip()}\n\n"
                "ДОПОЛНИТЕЛЬНАЯ ИНСТРУКЦИЯ ПО СТРУКТУРЕ СНИМКА ДОСКИ:\n"
                f"{addon}\n"
            )
            prompt_meta["snapshot_structure_prompt_chars"] = len(addon)
        else:
            prompt_meta["snapshot_structure_prompt_chars"] = 0
        prompt_meta["system_prompt_chars"] = len(template)
        return template, prompt_meta

    async def board_diff_report(
        self,
        *,
        snapshot_before: str,
        snapshot_after: str,
        executor_notes: str,
        pipeline_trace: Any | None = None,
    ) -> str:
        """Один запрос chat/completions без tools: отчёт по разнице двух снимков доски."""
        try:
            system_prompt = self._board_diff_report_prompt_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError as exc:
            raise ValueError(f"Board diff prompt not found: {self._board_diff_report_prompt_path}") from exc
        except OSError as exc:
            raise ValueError(f"Failed to read board diff prompt: {self._board_diff_report_prompt_path}") from exc

        user_payload = (
            "--- Снимок «ДО» ---\n"
            f"{snapshot_before}\n\n"
            "--- Снимок «ПОСЛЕ» ---\n"
            f"{snapshot_after}\n\n"
            "--- Комментарий исполнителя ---\n"
            f"{executor_notes}"
        )
        payload: dict[str, Any] = {
            "model": self._settings.yandex_gpt_model_uri,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_payload},
            ],
            "temperature": 0.1,
            "max_tokens": 8192,
            "stream": False,
        }
        if pipeline_trace is not None and hasattr(pipeline_trace, "add"):
            pipeline_trace.add(
                "07b_board_diff_llm",
                True,
                f"before_chars={len(snapshot_before)} after_chars={len(snapshot_after)} notes_chars={len(executor_notes)}",
            )
        data = await self._call_llm(payload)
        text = _extract_assistant_plain_text(data)
        if not text.strip():
            raise ValueError("Board diff LLM returned empty assistant content")
        return text.strip()


def _extract_assistant_plain_text(response_data: dict[str, Any]) -> str:
    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("OpenAI response has no choices")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message")
    if not isinstance(message, dict):
        raise ValueError("OpenAI response has no message in first choice")
    return str(message.get("content") or "")


def _unique_placeholder_keys_in_template(template: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for m in re.finditer(r"\{([a-z_]+)\}", template):
        key = m.group(1)
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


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
        output.append({"role": role, "content": text})
    return output


_PLACEHOLDER_RU = {
    "board_snapshot": "снимок доски",
    "card_context": "контекст карточки (строка)",
    "card_title": "название карточки",
    "card_snapshot": "снимок одной карточки",
    "lists": "списки колонок",
    "labels_list": "лейблы доски (строка)",
}


def _compose_request_parts_lines(
    *,
    prompt_meta: dict[str, Any],
    tools_path: Path,
    payload: dict[str, Any],
) -> list[str]:
    messages = payload.get("messages")
    history_count = 0
    if isinstance(messages, list) and len(messages) > 2:
        history_count = len(messages) - 2
    tools_present = bool(payload.get("tools"))
    lines: list[str] = []
    sp_file = str(prompt_meta.get("system_prompt_file") or "(unknown)")
    lines.append(f"- system_prompt_file: {sp_file} — основной текст системной инструкции из этого файла")
    snapshot_file = str(prompt_meta.get("snapshot_structure_prompt_file") or "(unknown)")
    snapshot_chars = int(prompt_meta.get("snapshot_structure_prompt_chars") or 0)
    lines.append(
        f"- snapshot_structure_prompt_file: {snapshot_file} — доп. инструкция по структуре снимка, {snapshot_chars} симв."
    )
    tmpl_keys = prompt_meta.get("template_placeholder_keys") or []
    details = prompt_meta.get("substitution_details") or []
    if tmpl_keys:
        lines.append("- placeholders_in_system_prompt: в файле промпта есть {…}, ниже что подставлено в итоговый текст:")
        for d in details:
            key = str(d.get("key") or "")
            ru = _PLACEHOLDER_RU.get(key, key)
            n = int(d.get("chars_after_subst") or 0)
            empty = bool(d.get("empty"))
            if empty:
                lines.append(f"  - {key} ({ru}): подставлено пустое значение")
            else:
                lines.append(f"  - {key} ({ru}): подставлено, {n} симв.")
    else:
        lines.append(
            "- placeholders_in_system_prompt: в файле нет плейсхолдеров вида {board_snapshot} — данные доски/карты в системный текст не подмешиваются из шаблона"
        )
    not_in_tmpl = prompt_meta.get("context_fields_not_in_prompt_template") or []
    if not_in_tmpl:
        lines.append(
            "- context_not_embedded_in_system_prompt: эти поля есть в контексте бота, но в шаблоне промпта их нет — в системный текст не попадают:"
        )
        for row in not_in_tmpl:
            k = str(row.get("key") or "")
            ru = _PLACEHOLDER_RU.get(k, k)
            n = int(row.get("chars") or 0)
            lines.append(f"  - {k} ({ru}): {n} симв. в контексте")
    lines.append(
        f"- tools_file: {tools_path.as_posix()} — описание функций (tools) для API; "
        f"{'передано' if tools_present else 'не передано'}"
    )
    if history_count:
        lines.append(
            f"- dialog_history: {history_count} сообщ. (роли user/assistant между системным промптом и текущей репликой)"
        )
    else:
        lines.append("- dialog_history: нет (только системный промпт и текущая реплика пользователя)")
    lines.append("- user_message: последнее сообщение role=user в запросе (текущая реплика)")
    return lines


def _build_request_summary(
    *,
    endpoint: str,
    mode: str,
    payload: dict[str, Any],
    context: dict[str, Any],
    prompt_meta: dict[str, Any],
    tools_path: Path,
) -> dict[str, Any]:
    messages = payload.get("messages")
    has_history = False
    if isinstance(messages, list) and len(messages) > 2:
        has_history = any(
            isinstance(item, dict) and item.get("role") in {"user", "assistant"} for item in messages[1:-1]
        )
    mode_log = str(prompt_meta.get("mode_log") or ("card" if mode == "card_context" else "general"))
    request_parts_lines = _compose_request_parts_lines(
        prompt_meta=prompt_meta,
        tools_path=tools_path,
        payload=payload,
    )
    return {
        "endpoint": endpoint,
        "mode": mode,
        "mode_log": mode_log,
        "request_parts_lines": request_parts_lines,
        "model": payload.get("model"),
        "params": {
            "temperature": payload.get("temperature"),
            "max_tokens": payload.get("max_tokens"),
            "tool_choice": payload.get("tool_choice"),
            "stream": payload.get("stream"),
        },
        "parts_sent": {
            "system": True,
            "history": has_history,
            "user": True,
            "tools": bool(payload.get("tools")),
            "board_snapshot": bool(context.get("board_snapshot")),
            "card_context": bool(context.get("card_context")),
        },
        "messages_count": len(messages) if isinstance(messages, list) else 0,
        "system_prompt_chars": prompt_meta.get("system_prompt_chars"),
    }


def _build_response_summary(response_data: dict[str, Any]) -> dict[str, Any]:
    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices:
        return {
            "choices_count": 0,
            "finish_reason": "",
            "message_content_preview": "",
            "tool_calls_count": 0,
            "tool_call_names": [],
            "tool_calls_sequence": [],
            "usage": response_data.get("usage"),
        }
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = str(message.get("content") or "").strip()
    tool_calls = message.get("tool_calls")
    tool_calls_list = tool_calls if isinstance(tool_calls, list) else []
    names: list[str] = []
    sequence: list[dict[str, Any]] = []
    for pos, item in enumerate(tool_calls_list, start=1):
        if not isinstance(item, dict):
            sequence.append({"position": pos, "name": "(invalid tool_calls entry)"})
            continue
        fn = item.get("function")
        name = ""
        if isinstance(fn, dict):
            name = str(fn.get("name") or "").strip()
        entry: dict[str, Any] = {"position": pos, "name": name or "(no function name)"}
        tid = str(item.get("id") or "").strip()
        if tid:
            entry["id"] = tid
        sequence.append(entry)
        if name:
            names.append(name)
    return {
        "choices_count": len(choices),
        "finish_reason": str(first.get("finish_reason") or ""),
        "message_content_preview": _preview(content),
        "tool_calls_count": len(tool_calls_list),
        "tool_call_names": names,
        "tool_calls_sequence": sequence,
        "usage": response_data.get("usage"),
    }


def _extract_command_from_openai_response(
    response_data: dict[str, Any], raw_text: str
) -> tuple[ParsedCommand, dict[str, Any]]:
    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("OpenAI response has no choices")

    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message")
    if not isinstance(message, dict):
        raise ValueError("OpenAI response has no message in first choice")

    content_text = str(message.get("content") or "").strip()
    raw_tool_calls = message.get("tool_calls")
    tool_calls = raw_tool_calls if isinstance(raw_tool_calls, list) else []

    ask_user_text: str | None = None
    reply_text: str | None = None
    operations: list[dict[str, Any]] = []

    for row in tool_calls:
        if not isinstance(row, dict):
            continue
        function_data = row.get("function")
        if not isinstance(function_data, dict):
            continue
        name = str(function_data.get("name") or "").strip()
        if not name:
            continue
        arguments = _parse_tool_call_arguments(function_data.get("arguments"))
        if name == "ask_user":
            q = str(arguments.get("question") or "").strip()
            if q:
                ask_user_text = q
            continue
        if name == "reply":
            m = str(arguments.get("message") or "").strip()
            if m:
                reply_text = m
            continue
        payload = dict(arguments)
        payload["action"] = name
        operations.append(_normalize_action_payload(payload))

    if ask_user_text:
        command = ParsedCommand(
            action="unknown",
            hint=ask_user_text,
            llm_reply=ask_user_text,
            raw_text=raw_text,
        )
        return command, {
            "text_source": "tool.ask_user",
            "user_text": _preview(ask_user_text),
            "actions_count": 0,
            "actions": [],
            "has_message_content": bool(content_text),
        }

    if not operations:
        visible_text = reply_text or content_text
        if visible_text:
            command = ParsedCommand(
                action="unknown",
                hint=visible_text,
                llm_reply=visible_text,
                raw_text=raw_text,
            )
            return command, {
                "text_source": "tool.reply" if reply_text else "message.content",
                "user_text": _preview(visible_text),
                "actions_count": 0,
                "actions": [],
                "has_message_content": bool(content_text),
            }
        command = ParsedCommand(
            action="unknown",
            hint="Нужны уточнения по запросу.",
            raw_text=raw_text,
        )
        return command, {
            "text_source": "none",
            "user_text": "",
            "actions_count": 0,
            "actions": [],
            "has_message_content": False,
        }

    if len(operations) == 1:
        command = ParsedCommand.model_validate(operations[0])
    else:
        command = ParsedCommand(action="multi_action", operations=operations, raw_text=raw_text)

    display_text = reply_text or content_text
    if display_text:
        command.llm_reply = display_text
    command.raw_text = raw_text

    action_names = [str(item.get("action") or "") for item in operations if isinstance(item, dict)]
    return command, {
        "text_source": "tool.reply" if reply_text else ("message.content" if content_text else "none"),
        "user_text": _preview(display_text),
        "actions_count": len(action_names),
        "actions": action_names,
        "has_message_content": bool(content_text),
    }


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


_MAX_ASSISTANT_LOG_CONTENT_CHARS = 200_000


def _truncate_assistant_content_for_log(text: str) -> str:
    if len(text) <= _MAX_ASSISTANT_LOG_CONTENT_CHARS:
        return text
    total = len(text)
    half = _MAX_ASSISTANT_LOG_CONTENT_CHARS // 2
    return (
        text[:half]
        + f"\n\n… [текст обрезан для лога: всего символов {total}, в файле не более {_MAX_ASSISTANT_LOG_CONTENT_CHARS}] …\n\n"
        + text[total - half :]
    )


def _assistant_message_full_log(response_data: dict[str, Any]) -> dict[str, Any] | None:
    """Снимок ответа assistant: полный content + все tool_calls с сырыми и разобранными arguments (порядок как в API)."""
    choices = response_data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    raw_tool_calls = message.get("tool_calls")
    tool_calls_list = raw_tool_calls if isinstance(raw_tool_calls, list) else []
    content = _truncate_assistant_content_for_log(str(message.get("content") or ""))
    detail: list[dict[str, Any]] = []
    for pos, item in enumerate(tool_calls_list, start=1):
        if not isinstance(item, dict):
            detail.append({"position": pos, "note": "invalid tool_calls entry", "raw": str(item)[:800]})
            continue
        fn = item.get("function")
        name = ""
        raw_args: Any = None
        if isinstance(fn, dict):
            name = str(fn.get("name") or "").strip()
            raw_args = fn.get("arguments")
        parsed = _parse_tool_call_arguments(raw_args)
        if isinstance(raw_args, str):
            raw_str = raw_args
        elif raw_args is not None:
            try:
                raw_str = json.dumps(raw_args, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                raw_str = str(raw_args)
        else:
            raw_str = ""
        detail.append(
            {
                "position": pos,
                "id": str(item.get("id") or ""),
                "type": str(item.get("type") or ""),
                "function_name": name or "(no function name)",
                "arguments_raw": raw_str,
                "arguments_parsed": parsed,
            }
        )
    return {
        "role": "assistant",
        "finish_reason": str(first.get("finish_reason") or ""),
        "content": content,
        "tool_calls": detail,
    }


def _json_body_for_log(obj: Any) -> str:
    """Полный JSON для файла лога (как уходит в httpx json=...)."""
    try:
        return json.dumps(obj, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        return json.dumps({"_serialization_error": repr(obj)}, ensure_ascii=False, indent=2)


def _write_debug_trace(
    *,
    debug_dir: Path,
    request_summary: dict[str, Any],
    response_summary: dict[str, Any],
    routing_summary: dict[str, Any],
    request_payload: dict[str, Any] | None = None,
    response_data: dict[str, Any] | None = None,
) -> None:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    file_path = debug_dir / f"{stamp}_{uuid4().hex[:8]}.md"
    mode_log = str(request_summary.get("mode_log") or request_summary.get("mode") or "")
    parts_lines = request_summary.get("request_parts_lines")
    if not isinstance(parts_lines, list):
        parts_lines = []
    header: list[str] = [
        "# LLM Request Log",
        "",
        f"mode: {mode_log}",
        "request_parts:",
        *[str(line) for line in parts_lines],
        "",
        "## Параметры запроса",
        f"- request.endpoint: {request_summary.get('endpoint', '')}",
        f"- request.mode_internal: {request_summary.get('mode', '')}",
        f"- request.model: {request_summary.get('model', '')}",
        f"- request.params.temperature: {request_summary.get('params', {}).get('temperature', '')}",
        f"- request.params.max_tokens: {request_summary.get('params', {}).get('max_tokens', '')}",
        f"- request.params.tool_choice: {request_summary.get('params', {}).get('tool_choice', '')}",
        f"- request.params.stream: {request_summary.get('params', {}).get('stream', '')}",
        f"- request.messages_count: {request_summary.get('messages_count', 0)}",
        f"- request.system_prompt_chars: {request_summary.get('system_prompt_chars', '')}",
        f"- request.parts_sent: {json.dumps(request_summary.get('parts_sent', {}), ensure_ascii=False)}",
        "",
    ]
    if request_payload is not None:
        header.extend(
            [
                "## Тело HTTP-запроса к API (как есть, json=…)",
                "",
                "Ниже — тот же объект, который сериализуется в тело POST (Yandex completion).",
                "",
                "```json",
                _json_body_for_log(request_payload),
                "```",
                "",
            ]
        )
    header.append("## Response")
    resp_note = str(response_summary.get("note") or "").strip()
    response_block = [
        f"- response.choices_count: {response_summary.get('choices_count', 0)}",
        f"- response.finish_reason: {response_summary.get('finish_reason', '')}",
        f"- response.message.content: {response_summary.get('message_content_preview', '')}",
        f"- response.message.tool_calls.count: {response_summary.get('tool_calls_count', 0)}",
        f"- response.message.tool_calls.names: {', '.join(response_summary.get('tool_call_names', [])) or '(none)'}",
    ]
    seq = response_summary.get("tool_calls_sequence")
    if isinstance(seq, list) and seq:
        response_block.append(
            f"- response.message.tool_calls.sequence_json: {json.dumps(seq, ensure_ascii=False)}"
        )
        response_block.append("- response.message.tool_calls.order (как в ответе API, сверху вниз):")
        for entry in seq:
            if not isinstance(entry, dict):
                continue
            nm = str(entry.get("name") or "")
            pos = entry.get("position", "")
            tid = str(entry.get("id") or "").strip()
            suffix = f" id={tid}" if tid else ""
            response_block.append(f"  {pos}. {nm}{suffix}")
    else:
        response_block.append("- response.message.tool_calls.order: (нет вызовов инструментов)")
    response_block.append(f"- response.usage: {json.dumps(response_summary.get('usage'), ensure_ascii=False)}")
    if resp_note:
        response_block.append(f"- response.note: {resp_note}")
    assistant_full = (
        _assistant_message_full_log(response_data)
        if isinstance(response_data, dict)
        else None
    )
    if assistant_full and (
        str(assistant_full.get("content") or "").strip() or assistant_full.get("tool_calls")
    ):
        response_block.append("")
        response_block.append("## Response — assistant (полный текст и параметры tools, порядок как в API)")
        response_block.append("")
        response_block.append("```json")
        response_block.append(_json_body_for_log(assistant_full))
        response_block.append("```")
    routing_lines: list[str] = [
        "## Routing",
        f"- routing.text_source: {routing_summary.get('text_source', '')}",
        f"- routing.user_text: {routing_summary.get('user_text', '')}",
        f"- routing.actions_count: {routing_summary.get('actions_count', 0)}",
        f"- routing.actions: {json.dumps(routing_summary.get('actions', []), ensure_ascii=False)}",
        f"- routing.parse_error: {routing_summary.get('parse_error', '')}",
    ]
    llm_seq_routing = response_summary.get("tool_calls_sequence")
    if isinstance(llm_seq_routing, list) and llm_seq_routing:
        routing_lines.append(
            f"- routing.llm_tool_calls_sequence_json: {json.dumps(llm_seq_routing, ensure_ascii=False)}"
        )
    routing_lines.append("")
    lines = [
        *header,
        *response_block,
        "",
        *routing_lines,
    ]
    try:
        file_path.write_text("\n".join(lines), encoding="utf-8")
        logger.info("LLM_TRACE_FILE=%s", str(file_path))
    except OSError:
        logger.exception("Failed to write LLM trace file")


def _preview(value: str | None, max_len: int = 220) -> str:
    text = str(value or "").strip()
    if len(text) <= max_len:
        return text
    return f"{text[:max_len - 1].rstrip()}…"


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

    if str(payload.get("action") or "") in {"create_label", "update_label"}:
        if payload.get("color") and not payload.get("label_color"):
            payload["label_color"] = payload.get("color")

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
