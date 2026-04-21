from collections import defaultdict
from dataclasses import dataclass, field, replace
import re
from typing import Any, Literal

from src.nlp.contracts import ParsedCommand
from src.planka.client import PlankaClient
from src.planka.label_colors import (
    format_label_with_color_slug,
    is_allowed_label_color_slug,
    slug_for_planka_api,
)
from src.planka.snapshot_render import (
    format_checklist_block,
    format_comments_block,
    format_description_block,
    format_labels_on_card_line,
    format_update_card_labels_delta_line,
    format_update_card_labels_report_line,
)


@dataclass
class ActionOutcome:
    text: str
    action: str
    success: bool
    card_id: str | None = None
    card_title: str | None = None
    sync_topic_title: bool = False
    affected_cards: list[tuple[str, str | None]] = field(default_factory=list)
    disambiguation: dict | None = None
    scope: str = "card"
    report_lines: list[str] = field(default_factory=list)
    report_events: list["ReportEvent"] = field(default_factory=list)


@dataclass
class ReportEvent:
    section: Literal["created", "added", "removed", "renamed", "changed", "moved"]
    scope: Literal["board", "card"]
    entity: str
    lines: list[str]
    success: bool = True
    card_id: str | None = None
    card_title: str | None = None
    error: str | None = None


class ActionExecutor:
    def __init__(self, planka_client: PlankaClient) -> None:
        self._planka = planka_client

    @property
    def _planka_req(self) -> PlankaClient:
        scoped = getattr(self, "_ctx_planka", None)
        return scoped if scoped is not None else self._planka

    def _is_general_mode(self, context: dict) -> bool:
        return str(context.get("_runtime_mode") or "").strip().lower() == "general"

    async def _resolve_column_name(
        self,
        command: ParsedCommand,
        raw_col: str,
        context: dict,
        card_id_for_msg: str | None,
    ) -> tuple[str | None, ActionOutcome | None]:
        """Только точное совпадение имени колонки."""
        raw_col = (raw_col or "").strip()
        if not raw_col:
            return None, None
        list_id = await self._planka_req.resolve_list_id_by_name(raw_col)
        if list_id is not None:
            return str(list_id), None
        return None, ActionOutcome(
            text=f"Не нашёл колонку: {raw_col}",
            action=command.action,
            success=False,
            card_id=card_id_for_msg,
            card_title=context.get("last_card_title"),
        )

    async def _resolve_target_cards(self, command: ParsedCommand, context: dict) -> list[tuple[str, str | None]]:
        # В режиме темы карточки (_runtime_mode != "general") привязка к карточке уже есть в сессии
        # (current_card_id / last_card_id из темы). Не ищем карточку по имени в снимке GET /boards:
        # там список карточек у Planka бывает неполным, из‑за этого ломались чеклисты и переносы.
        if not self._is_general_mode(context):
            fallback_card_id = str(
                context.get("current_card_id")
                or context.get("last_card_id")
                or ""
            ).strip()
            if fallback_card_id:
                fallback_title = str(context.get("last_card_title") or "").strip() or None
                live_title: str | None = None
                try:
                    payload = await self._planka_req.get_card(fallback_card_id)
                    item = payload.get("item") or {}
                    live_title = str(item.get("name") or "").strip() or None
                except Exception:
                    live_title = None
                return [(fallback_card_id, live_title or fallback_title)]

        resolved: list[tuple[str, str | None]] = []
        seen_ids: set[str] = set()

        titles = [title for title in command.card_titles if title]
        if titles:
            for title in titles:
                found = await self._planka_req.find_card_by_title(title)
                if not found:
                    continue
                cid = found.get("id")
                if cid is None:
                    continue
                cid_str = str(cid)
                if cid_str in seen_ids:
                    continue
                seen_ids.add(cid_str)
                resolved.append((cid_str, str(found.get("name") or title)))
            return resolved

        if command.card_title:
            found = await self._planka_req.find_card_by_title(command.card_title)
            if found and found.get("id") is not None:
                return [(str(found.get("id")), str(found.get("name") or command.card_title))]
            return []

        return []

    async def _resolve_card_id(self, command: ParsedCommand, context: dict) -> str | None:
        targets = await self._resolve_target_cards(command, context)
        if not targets:
            return None
        return targets[0][0]

    async def _find_task_for_checklist_item(self, command: ParsedCommand, card_id: str) -> dict[str, Any] | None:
        """Пункт чек-листа: при указанном имени списка ищем только внутри него, иначе — по всей карточке."""
        item = str(command.checklist_item_name or "").strip()
        if not item:
            return None
        cl = str(command.checklist_name or "").strip()
        if cl:
            return await self._planka_req.find_task_in_checklist_by_name(card_id, cl, item)
        return await self._planka_req.find_task_on_card_by_name(card_id, item)

    def _remember_card(self, context: dict, card_id: str | None, title: str | None) -> None:
        if self._is_general_mode(context):
            return
        if card_id:
            context["last_card_id"] = card_id
        if title:
            context["last_card_title"] = title

    async def _live_card_name(self, card_id: str | None) -> str | None:
        """Актуальное имя карточки из Planka (GET /cards/:id)."""
        if not card_id:
            return None
        try:
            data = await self._planka_req.get_card(str(card_id))
            item = data.get("item") or {}
            name = str(item.get("name") or "").strip()
            return name or None
        except Exception:
            return None

    async def _hydrate_outcome_card_titles(self, outcome: ActionOutcome, context: dict) -> ActionOutcome:
        """Имена для отчёта и темы — из API по id карточки; кэш чата только как запасной вариант."""
        fb = str(context.get("last_card_title") or "").strip() or None
        last_id = str(context.get("last_card_id") or "").strip() or None

        pairs = list(outcome.affected_cards or [])
        if not pairs:
            if not outcome.card_id:
                return outcome
            live = await self._live_card_name(outcome.card_id)
            title = (
                (live and live.strip())
                or (str(outcome.card_title or "").strip() or None)
                or fb
            )
            return replace(
                outcome,
                card_title=title,
                affected_cards=[(str(outcome.card_id), title)] if outcome.card_id else [],
            )

        new_pairs: list[tuple[str, str | None]] = []
        for cid, old in pairs:
            live = await self._live_card_name(cid)
            t = (live and str(live).strip()) or (old and str(old).strip()) or None
            if not t and (len(pairs) == 1 or (last_id and str(cid) == last_id)):
                t = fb
            new_pairs.append((str(cid), t))

        main_id = outcome.card_id
        if main_id:
            main_title = next((x for c, x in new_pairs if c == str(main_id)), None) or outcome.card_title or fb
        else:
            main_id = new_pairs[0][0] if new_pairs else outcome.card_id
            main_title = (new_pairs[0][1] if new_pairs else None) or outcome.card_title or fb

        return replace(
            outcome,
            card_id=main_id or outcome.card_id,
            card_title=main_title,
            affected_cards=new_pairs,
        )

    @staticmethod
    def _preview_text(value: str | None, max_len: int = 120) -> str:
        s = (value or "").strip()
        if len(s) <= max_len:
            return s
        return s[: max_len - 1] + "…"

    async def _list_display_name(self, list_id: str | None) -> str:
        if not list_id:
            return "не указана"
        for lst in await self._planka_req.get_board_lists():
            if str(lst.get("id")) == str(list_id):
                name = str(lst.get("name") or "").strip()
                return name or str(list_id)
        return str(list_id)

    async def _resolve_task_list_id(self, card_id: str, command: ParsedCommand) -> str | None:
        if command.checklist_name:
            found = await self._planka_req.find_task_list_on_card_by_name(card_id, command.checklist_name)
            if found and found.get("id"):
                return str(found["id"])
            return None
        return None

    @staticmethod
    def _label_names_from_card_payload(data: dict[str, Any], card_id: str) -> list[str]:
        """Имена лейблов на карточке из ответа GET /api/cards/{id} (item + included)."""
        cid = str(card_id or "").strip()
        included = data.get("included")
        if not isinstance(included, dict):
            included = {}
        labels_raw = included.get("labels")
        labels_list: list[Any] = labels_raw if isinstance(labels_raw, list) else []
        by_id: dict[str, str] = {}
        for row in labels_list:
            if not isinstance(row, dict):
                continue
            lid = str(row.get("id") or "").strip()
            if not lid:
                continue
            nm = str(row.get("name") or "").strip()
            if nm:
                by_id[lid] = nm
        cr_raw = included.get("cardLabels")
        rows: list[Any] = cr_raw if isinstance(cr_raw, list) else []
        names: list[str] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("cardId") or "").strip() != cid:
                continue
            lid = str(row.get("labelId") or "").strip()
            nm = by_id.get(lid, "").strip()
            if nm:
                names.append(nm)
        return sorted(set(names), key=str.lower)

    @staticmethod
    def _flatten_lines(lines: list[str]) -> list[str]:
        out: list[str] = []
        for row in lines:
            for part in str(row or "").splitlines():
                s = part.strip()
                if s:
                    out.append(s)
        return out

    @staticmethod
    def _quoted(value: str) -> list[str]:
        return re.findall(r"«([^»]+)»", str(value or ""))

    @staticmethod
    def _line_after_prefix(line: str, prefix: str) -> str:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
        return ""

    def _report_events_from_outcome(self, outcome: ActionOutcome) -> list[ReportEvent]:
        if outcome.report_events:
            return outcome.report_events

        body = (
            self._flatten_lines(outcome.report_lines)
            if outcome.report_lines
            else self._flatten_lines([outcome.text])
        )
        if not body:
            return []

        card_id = outcome.card_id
        card_title = outcome.card_title
        if outcome.affected_cards:
            card_id = outcome.affected_cards[0][0]
            card_title = outcome.affected_cards[0][1]

        action = str(outcome.action or "")

        if not outcome.success:
            section_map = {
                "move_card": "moved",
                "update_card": "changed",
                "update_comment": "changed",
                "add_comment": "added",
                "delete_comment": "removed",
                "checklist_rename": "renamed",
                "checklist_update": "changed",
                "checklist_complete": "changed",
                "checklist_uncomplete": "changed",
                "checklist_delete": "removed",
                "checklist_remove": "removed",
                "delete_card": "removed",
                "delete_list": "removed",
                "delete_label": "removed",
                "update_list": "renamed",
                "update_label": "renamed",
            }
            section = section_map.get(action, "changed")
            scope: Literal["board", "card"] = "board" if outcome.scope == "board" else "card"
            return [
                ReportEvent(
                    section=section,  # type: ignore[arg-type]
                    scope=scope,
                    entity=action or "action",
                    lines=[outcome.text.strip() or "Не удалось выполнить действие."],
                    success=False,
                    card_id=card_id,
                    card_title=card_title,
                    error=outcome.text.strip() or "Ошибка выполнения",
                )
            ]

        events: list[ReportEvent] = []

        if action in {"create_label", "update_label", "delete_label"}:
            section = "created" if action == "create_label" else ("renamed" if action == "update_label" else "removed")
            return [ReportEvent(section=section, scope="board", entity="board_label", lines=body)]  # type: ignore[arg-type]

        if action in {"create_list", "update_list", "delete_list"}:
            section = "created" if action == "create_list" else ("renamed" if action == "update_list" else "removed")
            return [ReportEvent(section=section, scope="board", entity="board_column", lines=body)]  # type: ignore[arg-type]

        if action == "move_card":
            col = ""
            for line in body:
                if line.startswith("📁 (Перемещена"):
                    qm = self._quoted(line)
                    if qm:
                        col = qm[0]
                    break
                if line.startswith("📁 КОЛОНКА:"):
                    col = self._line_after_prefix(line, "📁 КОЛОНКА:")
                    break
            for cid, title in (outcome.affected_cards or [(card_id or "", card_title)]):
                nm = str(title or "Без названия").strip()
                lines = [f"📋 КАРТОЧКА: {nm}"]
                if col:
                    lines.append(f"📁 КОЛОНКА: {col}")
                events.append(
                    ReportEvent(
                        section="moved",
                        scope="card",
                        entity="card_move",
                        lines=lines,
                        card_id=str(cid or "") or None,
                        card_title=nm,
                    )
                )
            return events

        if action == "delete_card":
            for cid, title in (outcome.affected_cards or [(card_id or "", card_title)]):
                nm = str(title or "Без названия").strip()
                events.append(
                    ReportEvent(
                        section="removed",
                        scope="card",
                        entity="card",
                        lines=[f"📋 КАРТОЧКА: {nm} (удалена)"],
                        card_id=str(cid or "") or None,
                        card_title=nm,
                    )
                )
            return events

        if action == "create_card":
            cur_card_id = card_id
            cur_title = card_title
            current_ev: "ReportEvent | None" = None

            _SECTION_STARTS = (
                "Создана карточка",
                "📁 КОЛОНКА:",
                "🏷️ Лейблы:",
                "Изменённый список лейблов:",
                "📝 Описание:",
                "💬 КОММЕНТАРИИ:",
                "🗂️ ЧЕК-ЛИСТ:",
            )

            def _mk(section: str, entity: str, lines: list[str]) -> "ReportEvent":
                return ReportEvent(
                    section=section,
                    scope="card",
                    entity=entity,
                    lines=lines,
                    card_id=cur_card_id,
                    card_title=cur_title,
                )

            for line in body:
                if line.startswith("Создана карточка"):
                    if current_ev is not None:
                        events.append(current_ev)
                    q = self._quoted(line)
                    if q:
                        cur_title = q[0]
                    current_ev = _mk("created", "card", [line])
                elif line.startswith("📁 КОЛОНКА:"):
                    if current_ev is not None:
                        events.append(current_ev)
                    current_ev = _mk("created", "card_column", [line])
                elif line.startswith("🏷️ Лейблы:") or line.startswith("Изменённый список лейблов:"):
                    if current_ev is not None:
                        events.append(current_ev)
                    label_val = line.split(":", 1)[1].strip()
                    current_ev = _mk("added", "card_labels", [f"🏷️ Изменённый список лейблов: {label_val}"])
                elif line.startswith("📝 Описание:"):
                    if current_ev is not None:
                        events.append(current_ev)
                    current_ev = _mk("added", "description", [line])
                elif line.startswith("💬 КОММЕНТАРИИ:"):
                    if current_ev is not None:
                        events.append(current_ev)
                    current_ev = _mk("added", "comments", [line])
                elif line.startswith("🗂️ ЧЕК-ЛИСТ:"):
                    if current_ev is not None:
                        events.append(current_ev)
                    current_ev = _mk("added", "checklist", [line])
                elif current_ev is not None:
                    # continuation line (description text, comment text, checklist items)
                    current_ev.lines.append(line)

            if current_ev is not None:
                events.append(current_ev)

            return events or [
                ReportEvent(
                    section="created",
                    scope="card",
                    entity="card",
                    lines=body,
                    card_id=card_id,
                    card_title=card_title,
                )
            ]

        if action == "update_card":
            parsed: list[tuple[str, str, list[str]]] = []
            for line in body:
                if line.startswith("📋 КАРТОЧКА:") and "→" in line:
                    parsed.append(("changed", "card_title", [line]))
                elif line.startswith("Переименована карточка"):
                    parsed.append(("renamed", "card", [line]))
                elif line.startswith("📁 (Перемещена"):
                    parsed.append(("changed", "card_list", [line]))
                elif line.startswith("📁 КОЛОНКА:"):
                    parsed.append(("moved", "card_column", [line]))
                elif line.startswith("📝 Описание:"):
                    parsed.append(("changed", "description", [line]))
                elif line.startswith("🏷️ Лейблы:") or line.startswith("Изменённый список лейблов:"):
                    lab = line if line.startswith("🏷️") else f"🏷️ {line}"
                    parsed.append(("changed", "card_labels", [lab]))
            targets = outcome.affected_cards or [(card_id or "", card_title)]
            for cid, ttl in targets:
                for section, entity, lines in parsed:
                    events.append(
                        ReportEvent(
                            section=section,  # type: ignore[arg-type]
                            scope="card",
                            entity=entity,
                            lines=lines,
                            card_id=str(cid or "") or None,
                            card_title=str(ttl or "").strip() or None,
                        )
                    )
            return events or [
                ReportEvent(
                    section="changed",
                    scope="card",
                    entity="card",
                    lines=body,
                    card_id=card_id,
                    card_title=card_title,
                )
            ]

        if action in {"add_comment", "update_comment", "delete_comment"}:
            section = "added" if action == "add_comment" else ("changed" if action == "update_comment" else "removed")
            events = []
            for cid, ttl in (outcome.affected_cards or [(card_id or "", card_title)]):
                events.append(
                    ReportEvent(
                        section=section,  # type: ignore[arg-type]
                        scope="card",
                        entity="comments",
                        lines=body,
                        card_id=str(cid or "") or None,
                        card_title=str(ttl or "").strip() or None,
                    )
                )
            return events

        if action in {
            "checklist_create",
            "checklist_add_item",
            "checklist_remove",
            "checklist_rename",
            "checklist_update",
            "checklist_delete",
            "checklist_complete",
            "checklist_uncomplete",
        }:
            sec_map = {
                "checklist_create": "added",
                "checklist_add_item": "added",
                "checklist_remove": "removed",
                "checklist_rename": "renamed",
                "checklist_update": "changed",
                "checklist_delete": "removed",
                "checklist_complete": "changed",
                "checklist_uncomplete": "changed",
            }
            events = []
            for cid, ttl in (outcome.affected_cards or [(card_id or "", card_title)]):
                events.append(
                    ReportEvent(
                        section=sec_map[action],  # type: ignore[arg-type]
                        scope="card",
                        entity="checklist",
                        lines=body,
                        card_id=str(cid or "") or None,
                        card_title=str(ttl or "").strip() or None,
                    )
                )
            return events

        if action == "multi_action":
            return []

        return [
            ReportEvent(
                section="changed",
                scope="card" if outcome.scope == "card" else "board",
                entity=action or "action",
                lines=body,
                card_id=card_id,
                card_title=card_title,
            )
        ]

    async def execute(self, command: ParsedCommand, context: dict) -> ActionOutcome:
        if getattr(self, "_exec_depth", 0) == 0:
            self._ctx_planka = context.get("_planka") or self._planka
        self._exec_depth = getattr(self, "_exec_depth", 0) + 1
        depth = self._exec_depth
        try:
            outcome = await self._run_execute(command, context)
            if not outcome.report_events:
                outcome = replace(outcome, report_events=self._report_events_from_outcome(outcome))
            if depth == 1:
                outcome = await self._hydrate_outcome_card_titles(outcome, context)
            return outcome
        finally:
            self._exec_depth -= 1
            if self._exec_depth == 0:
                self._ctx_planka = None

    async def _run_execute(self, command: ParsedCommand, context: dict) -> ActionOutcome:
        if command.operations:
            outcomes: list[ActionOutcome] = []
            if command.action not in {"unknown", "multi_action"}:
                base = command.model_copy(deep=True)
                base.operations = []
                outcomes.append(await self.execute(base, context))

            for raw_operation in command.operations:
                op = ParsedCommand.model_validate(raw_operation)
                if not op.card_title and not op.card_titles:
                    if command.card_title:
                        op.card_title = command.card_title
                    elif command.card_titles:
                        op.card_titles = list(command.card_titles)
                outcomes.append(await self.execute(op, context))

            success = all(item.success for item in outcomes) if outcomes else False
            text = "\n".join([item.text for item in outcomes]) if outcomes else "Нет действий для выполнения."
            scope = "board" if outcomes and all(item.scope == "board" for item in outcomes) else "card"
            order_ids: list[str] = []
            by_id_titles: dict[str, list[str | None]] = defaultdict(list)
            for item in outcomes:
                for card_id, card_title in item.affected_cards:
                    cid = str(card_id)
                    by_id_titles[cid].append(card_title)
                    if cid not in order_ids:
                        order_ids.append(cid)
            merged_targets: list[tuple[str, str | None]] = []
            for cid in order_ids:
                picked: str | None = None
                for t in by_id_titles[cid]:
                    if t and str(t).strip():
                        picked = str(t).strip()
                        break
                merged_targets.append((cid, picked))
            main_card_id = merged_targets[0][0] if merged_targets else None
            main_card_title = merged_targets[0][1] if merged_targets else None
            merged_report: list[str] = []
            merged_events: list[ReportEvent] = []
            for item in outcomes:
                if item.report_lines:
                    merged_report.extend([str(ln).strip() for ln in item.report_lines if str(ln).strip()])
                else:
                    for row in str(item.text or "").splitlines():
                        c = row.strip()
                        if c:
                            merged_report.append(c)
                if item.report_events:
                    merged_events.extend(item.report_events)
            return ActionOutcome(
                text=text,
                action="multi_action",
                success=success,
                card_id=main_card_id,
                card_title=main_card_title,
                affected_cards=merged_targets,
                scope=scope,
                report_lines=merged_report,
                report_events=merged_events,
            )

        if command.action == "create_list":
            name = (command.list_name or "").strip() or "Без названия"
            existing_list_id = await self._planka_req.resolve_list_id_by_name(name)
            if existing_list_id:
                return ActionOutcome(
                    text=f"📂 Список уже существует: {name}",
                    action=command.action,
                    success=True,
                    scope="board",
                    report_lines=[f"📁 КОЛОНКА: «{name}» (уже есть)"],
                )
            created = await self._planka_req.create_list(name)
            lid = (created.get("item") or {}).get("id")
            if lid and not self._is_general_mode(context):
                context["default_list_id"] = str(lid)
            return ActionOutcome(
                text=f"📂 Добавлен новый список «{name}».",
                action=command.action,
                success=True,
                scope="board",
                report_lines=[f"Добавлена колонка на доске.\n📁 КОЛОНКА: «{name}»"],
            )

        if command.action == "update_list":
            old_name = (command.list_name or command.column or "").strip()
            new_name = (command.list_new_name or command.title or "").strip()
            if not old_name or not new_name:
                return ActionOutcome(
                    text="Для переименования колонки нужны старое и новое название.",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            list_id = await self._planka_req.resolve_list_id_by_name(old_name)
            if not list_id:
                return ActionOutcome(
                    text=f"Не нашёл колонку: {old_name}",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            existing_target_id = await self._planka_req.resolve_list_id_by_name(new_name)
            if existing_target_id and str(existing_target_id) != str(list_id):
                return ActionOutcome(
                    text=f"Нельзя переименовать: колонка «{new_name}» уже существует.",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            await self._planka_req.update_list(str(list_id), new_name)
            if not self._is_general_mode(context) and str(context.get("default_list_id") or "") == str(list_id):
                context["default_list_id"] = str(list_id)
            return ActionOutcome(
                text=f"Колонка переименована: {old_name} -> {new_name}",
                action=command.action,
                success=True,
                scope="board",
                report_lines=[f"📁 КОЛОНКА: «{old_name}» → «{new_name}»"],
            )

        if command.action == "delete_list":
            target_name = (command.list_name or command.column or "").strip()
            if not target_name:
                return ActionOutcome(
                    text="Укажите название колонки для удаления.",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            list_id = await self._planka_req.resolve_list_id_by_name(target_name)
            if not list_id:
                return ActionOutcome(
                    text=f"Не нашёл колонку: {target_name}",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            await self._planka_req.delete_list(str(list_id))
            if not self._is_general_mode(context) and str(context.get("default_list_id") or "") == str(list_id):
                context["default_list_id"] = None
            return ActionOutcome(
                text=f"Колонка удалена: {target_name}",
                action=command.action,
                success=True,
                scope="board",
                report_lines=[f"📁 КОЛОНКА: «{target_name}»"],
            )

        if command.action == "create_label":
            name = (command.label_name or command.title or "").strip() or "Без названия"
            existing = await self._planka_req.find_label_by_name(name)
            if existing:
                return ActionOutcome(
                    text=f"🏷️ Лейбл уже существует: {name}",
                    action=command.action,
                    success=True,
                    scope="board",
                    report_lines=[f"🏷️ ЛЕЙБЛЫ ДОСКИ:\n- 🏷️ «{name}» (уже есть)"],
                )
            color_raw = (command.label_color or "").strip()
            if color_raw and not is_allowed_label_color_slug(color_raw):
                return ActionOutcome(
                    text=(
                        f"Неизвестный цвет лейбла: «{color_raw}». "
                        "Используйте код цвета в скобках у лейбла в снимке доски."
                    ),
                    action=command.action,
                    success=False,
                    scope="board",
                )
            api_color = slug_for_planka_api(color_raw) if color_raw else "berry-red"
            await self._planka_req.create_label(name=name, color=api_color)
            display = format_label_with_color_slug(name, color_raw or api_color)
            return ActionOutcome(
                text=f"🏷️ Добавлен новый лейбл «{name}».",
                action=command.action,
                success=True,
                scope="board",
                report_lines=[f"🏷️ ЛЕЙБЛЫ ДОСКИ:\n- 🏷️ «{display}»"],
            )

        if command.action == "update_label":
            old_name = (command.label_name or "").strip()
            new_name = (command.label_new_name or command.title or "").strip()
            color_raw = (command.label_color or "").strip()
            if not old_name:
                return ActionOutcome(
                    text="Для изменения лейбла укажите его текущее название.",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            if not new_name and not color_raw:
                return ActionOutcome(
                    text="Укажите новое название лейбла и/или новый цвет.",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            if color_raw and not is_allowed_label_color_slug(color_raw):
                return ActionOutcome(
                    text=(
                        f"Неизвестный цвет лейбла: «{color_raw}». "
                        "Используйте код цвета в скобках у лейбла в снимке доски."
                    ),
                    action=command.action,
                    success=False,
                    scope="board",
                )
            found = await self._planka_req.find_label_by_name(old_name)
            if not found or not found.get("id"):
                return ActionOutcome(
                    text=f"Не нашёл лейбл: {old_name}",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            lid = str(found["id"])
            current_name = str(found.get("name") or "").strip()
            current_color_api = slug_for_planka_api(str(found.get("color") or "").strip())

            if new_name:
                found_new = await self._planka_req.find_label_by_name(new_name)
                if found_new and str(found_new.get("id") or "") != lid:
                    return ActionOutcome(
                        text=f"Нельзя переименовать: лейбл «{new_name}» уже существует.",
                        action=command.action,
                        success=False,
                        scope="board",
                    )

            name_for_patch: str | None = None
            if new_name and new_name != current_name:
                name_for_patch = new_name

            color_for_patch: str | None = None
            if color_raw:
                want = slug_for_planka_api(color_raw)
                if want != current_color_api:
                    color_for_patch = want

            if name_for_patch is None and color_for_patch is None:
                snap_slug = str(found.get("color") or "").strip() or None
                display_same = format_label_with_color_slug(current_name or old_name, snap_slug)
                return ActionOutcome(
                    text=f"Лейбл «{current_name or old_name}» уже с таким названием и цветом.",
                    action=command.action,
                    success=True,
                    scope="board",
                    report_lines=[f"🏷️ ЛЕЙБЛЫ ДОСКИ:\n- 🏷️ «{display_same}» (без изменений)"],
                )

            await self._planka_req.update_label(lid, name=name_for_patch, color=color_for_patch)
            after_name = name_for_patch if name_for_patch is not None else (current_name or old_name)
            slug_for_line = (color_raw or "").strip() or str(found.get("color") or "").strip() or None
            display_after = format_label_with_color_slug(after_name, slug_for_line)
            parts_msg: list[str] = []
            if name_for_patch is not None:
                parts_msg.append(f"название: «{old_name}» → «{after_name}»")
            if color_for_patch is not None:
                parts_msg.append("цвет обновлён")
            summary = ", ".join(parts_msg) if parts_msg else "обновлён"
            return ActionOutcome(
                text=f"Лейбл обновлён ({summary}).",
                action=command.action,
                success=True,
                scope="board",
                report_lines=[f"🏷️ ЛЕЙБЛЫ ДОСКИ:\n- 🏷️ «{display_after}»"],
            )

        if command.action == "delete_label":
            name = (command.label_name or command.title or "").strip()
            if not name:
                return ActionOutcome(
                    text="Укажите название лейбла для удаления.",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            found = await self._planka_req.find_label_by_name(name)
            if not found or not found.get("id"):
                return ActionOutcome(
                    text=f"Не нашёл лейбл: {name}",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            await self._planka_req.delete_label(str(found["id"]))
            return ActionOutcome(
                text=f"Лейбл удалён: {name}",
                action=command.action,
                success=True,
                scope="board",
                report_lines=[f"🏷️ ЛЕЙБЛЫ ДОСКИ:\n- 🏷️ «{name}» (удалён)"],
            )

        if command.action == "create_card":
            title = command.title or "Без названия"
            existing = await self._planka_req.find_card_by_title(title)
            if existing:
                return ActionOutcome(
                    text=f"Карточка с таким названием уже есть на доске: {title}",
                    action=command.action,
                    success=False,
                )
            list_id = None
            if command.column:
                list_id = await self._planka_req.resolve_list_id_by_name(command.column)
                if not list_id:
                    return ActionOutcome(
                        text=f"Не нашёл колонку для новой карточки: {command.column}",
                        action=command.action,
                        success=False,
                    )
            if not list_id:
                dl = context.get("default_list_id")
                if dl and not self._is_general_mode(context):
                    list_id = str(dl)
            created = await self._planka_req.create_card(
                title=title,
                description=command.description,
                list_id=list_id,
            )
            card_id = (created.get("item") or {}).get("id")
            self._remember_card(context, card_id, title)

            col_display = await self._list_display_name(str(list_id) if list_id else None)
            if command.column and command.column.strip():
                col_display = command.column.strip()

            if command.labels and card_id:
                missing = await self._planka_req.set_card_labels_by_names(str(card_id), command.labels)
                if missing:
                    ok_labels = [ln for ln in command.labels if ln not in set(missing)]
                    lines = [f"Создана карточка «{title}».", f"📁 КОЛОНКА: {col_display}"]
                    fl = format_labels_on_card_line(ok_labels)
                    if fl:
                        lines.append(fl)
                    lines.append(f"⚠️ Лейблы не найдены на доске: {', '.join(missing)}.")
                    return ActionOutcome(
                        text="\n".join(lines),
                        action=command.action,
                        success=True,
                        card_id=str(card_id) if card_id is not None else None,
                        card_title=title,
                        affected_cards=[(str(card_id), title)] if card_id is not None else [],
                        report_lines=lines,
                    )

            checklist_title = (command.checklist_name or "Checklist").strip() or "Checklist"
            if command.checklist and card_id:
                task_list = await self._planka_req.create_task_list(str(card_id), checklist_title)
                task_list_id = (task_list.get("item") or {}).get("id")
                if task_list_id:
                    for idx, item in enumerate(command.checklist):
                        done = False
                        if idx < len(command.checklist_completed):
                            done = command.checklist_completed[idx]
                        await self._planka_req.add_task(str(task_list_id), item, done)
            if command.comment and card_id:
                await self._planka_req.add_comment(str(card_id), command.comment)

            lines = [f"Создана карточка «{title}».", f"📁 КОЛОНКА: {col_display}"]
            if command.description:
                db = format_description_block(command.description)
                if db:
                    lines.append(db)
            if command.labels:
                fl = format_labels_on_card_line(list(command.labels))
                if fl:
                    lines.append(fl)
            if command.checklist and card_id:
                done_flags = list(command.checklist_completed) if command.checklist_completed else None
                lines.append(format_checklist_block(checklist_title, list(command.checklist), completed=done_flags))
            if command.comment and card_id:
                fc = format_comments_block([command.comment])
                if fc:
                    lines.append(fc)
            return ActionOutcome(
                text="\n".join(lines),
                action=command.action,
                success=True,
                card_id=str(card_id) if card_id is not None else None,
                card_title=title,
                affected_cards=[(str(card_id), title)] if card_id is not None else [],
                report_lines=lines,
            )

        if command.action == "move_card":
            targets = await self._resolve_target_cards(command, context)
            if not targets:
                return ActionOutcome(
                    text="Не нашёл карточку: укажите название в кавычках или сначала создайте/выберите карточку.",
                    action=command.action,
                    success=False,
                )
            raw_col = command.column or ""
            list_id, col_out = await self._resolve_column_name(command, raw_col, context, targets[0][0])
            if col_out:
                return col_out
            if not list_id:
                return ActionOutcome(
                    text="Не указана колонка для перемещения.",
                    action=command.action,
                    success=False,
                    card_id=targets[0][0],
                    card_title=context.get("last_card_title"),
                )
            for card_id, _ in targets:
                await self._planka_req.move_card(card_id, list_id)
            self._remember_card(context, targets[0][0], targets[0][1] or context.get("last_card_title"))
            col_raw = (command.column or "").strip()
            col_disp = col_raw or (await self._list_display_name(str(list_id))).strip() or "—"
            col_line = f"📁 (Перемещена в КОЛОНКА: «{col_disp}»)"
            move_events: list[ReportEvent] = []
            for cid, nm in targets:
                ttl = (nm if nm is not None else None) or context.get("last_card_title")
                ttl_s = str(ttl).strip() if ttl else ""
                move_events.append(
                    ReportEvent(
                        section="moved",
                        scope="card",
                        entity="card_move",
                        lines=[col_line],
                        card_id=str(cid),
                        card_title=ttl_s or None,
                    )
                )
            if len(targets) > 1:
                body = "\n".join([f"📋 КАРТОЧКА: {name or 'без названия'}" for _, name in targets])
                block = f"Перемещено в «{col_disp}».\n{col_line}\n{body}"
                return ActionOutcome(
                    text=block,
                    action=command.action,
                    success=True,
                    card_id=targets[0][0],
                    card_title=targets[0][1] or context.get("last_card_title"),
                    affected_cards=targets,
                    report_lines=[block],
                    report_events=move_events,
                )
            one_name = targets[0][1] or context.get("last_card_title") or "без названия"
            block = f"Перемещено в «{col_disp}».\n{col_line}\n📋 КАРТОЧКА: {one_name}"
            lines = [block]
            return ActionOutcome(
                text=block,
                action=command.action,
                success=True,
                card_id=targets[0][0],
                card_title=targets[0][1] or context.get("last_card_title"),
                affected_cards=targets,
                report_lines=lines,
                report_events=move_events,
            )

        if command.action == "add_comment":
            targets = await self._resolve_target_cards(command, context)
            if not targets:
                return ActionOutcome(
                    text="Нет карточки: укажите название в кавычках «…».",
                    action=command.action,
                    success=False,
                )
            text = command.comment or command.raw_text
            for card_id, _ in targets:
                await self._planka_req.add_comment(card_id, text)
            self._remember_card(context, targets[0][0], targets[0][1] or context.get("last_card_title"))
            pv = self._preview_text(text or "")
            if len(targets) > 1:
                fc = format_comments_block([text or ""])
                lines = [fc] if fc else []
                lines.extend([f"📋 КАРТОЧКА: {name or 'без названия'}" for _, name in targets])
                return ActionOutcome(
                    text="\n".join(lines),
                    action=command.action,
                    success=True,
                    card_id=targets[0][0],
                    card_title=targets[0][1] or context.get("last_card_title"),
                    affected_cards=targets,
                    report_lines=lines,
                )
            fc = format_comments_block([str(text or "")])
            display = fc or f"💬 Комментарий: «{pv}»"
            return ActionOutcome(
                text=display,
                action=command.action,
                success=True,
                card_id=targets[0][0],
                card_title=context.get("last_card_title"),
                affected_cards=targets,
                report_lines=[fc] if fc else [display],
            )

        if command.action == "update_comment":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для изменения комментария.", action=command.action, success=False)
            card_title = context.get("last_card_title")
            if not command.comment:
                return ActionOutcome(
                    text="Укажите фрагмент комментария, который нужно изменить.",
                    action=command.action,
                    success=False,
                )
            new_text = (command.comment_new_text or command.comment or "").strip()
            if not new_text:
                return ActionOutcome(text="Укажите новый текст комментария.", action=command.action, success=False)
            comment_row = await self._planka_req.find_comment_on_card_by_text(card_id, command.comment)
            if not comment_row or not comment_row.get("id"):
                return ActionOutcome(text="Не нашёл комментарий для изменения.", action=command.action, success=False)
            await self._planka_req.update_comment(str(comment_row["id"]), new_text)
            old_snip = self._preview_text(command.comment, 200)
            new_snip = self._preview_text(new_text, 200)
            merged = format_comments_block([f"{old_snip} → {new_snip}"])
            lines = [merged] if merged else [f"💬 Комментарий обновлён: «{old_snip}» → «{new_snip}»"]
            return ActionOutcome(
                text=lines[0],
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=lines,
            )

        if command.action == "delete_comment":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для удаления комментария.", action=command.action, success=False)
            card_title = context.get("last_card_title")
            if not command.comment:
                return ActionOutcome(
                    text="Укажите фрагмент комментария, который нужно удалить.",
                    action=command.action,
                    success=False,
                )
            comment_row = await self._planka_req.find_comment_on_card_by_text(card_id, command.comment)
            if not comment_row or not comment_row.get("id"):
                return ActionOutcome(text="Не нашёл комментарий для удаления.", action=command.action, success=False)
            await self._planka_req.delete_comment(str(comment_row["id"]))
            pv = self._preview_text(command.comment, 200)
            fc = format_comments_block([pv])
            lines = [fc] if fc else [f"💬 Комментарий удалён: «{pv}»"]
            return ActionOutcome(
                text=lines[0],
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=lines,
            )

        if command.action == "update_card":
            targets = await self._resolve_target_cards(command, context)
            if not targets:
                return ActionOutcome(
                    text="Не нашёл карточку для обновления (укажите «название» в кавычках или сначала создайте карточку).",
                    action=command.action,
                    success=False,
                )

            snapshots: dict[str, dict[str, Any]] = {}
            for cid, _ in targets:
                try:
                    snapshots[cid] = await self._planka_req.get_card(cid)
                except Exception:
                    snapshots[cid] = {}

            list_name = command.column or command.status
            list_id = None
            if list_name:
                list_id, col_out = await self._resolve_column_name(
                    command, list_name, context, targets[0][0]
                )
                if col_out:
                    return col_out
                if not list_id:
                    return ActionOutcome(
                        text="Не удалось определить колонку.",
                        action=command.action,
                        success=False,
                        card_id=targets[0][0],
                        card_title=context.get("last_card_title"),
                    )

            needs_patch = (
                command.title is not None
                or command.description is not None
                or list_id is not None
            )
            missing: list[str] = []
            for card_id, _ in targets:
                if needs_patch:
                    await self._planka_req.update_card(
                        card_id,
                        title=command.title,
                        description=command.description,
                        list_id=list_id,
                    )
                if command.labels:
                    missing = await self._planka_req.set_card_labels_by_names(card_id, command.labels)
                    if missing:
                        break

            if command.labels and missing:
                ok_labels = [ln for ln in command.labels if ln not in set(missing)]
                lines: list[str] = []
                cid0 = targets[0][0]
                snap0 = snapshots.get(cid0) or {}
                before_lb = self._label_names_from_card_payload(snap0, str(cid0))
                fl_ok = format_update_card_labels_delta_line(before_lb, ok_labels)
                if not fl_ok:
                    fl_ok = format_update_card_labels_report_line(ok_labels)
                if fl_ok:
                    lines.append(fl_ok)
                lines.append(f"⚠️ На доске нет лейблов: {', '.join(missing)}.")
                rep_ev: list[ReportEvent] = []
                if fl_ok:
                    ct = (
                        str(command.title).strip()
                        if command.title is not None and str(command.title).strip()
                        else (targets[0][1] or context.get("last_card_title"))
                    )
                    rep_ev.append(
                        ReportEvent(
                            section="changed",
                            scope="card",
                            entity="card_labels",
                            lines=[fl_ok],
                            card_id=str(cid0),
                            card_title=str(ct).strip() if ct else None,
                        )
                    )
                return ActionOutcome(
                    text="\n".join(lines),
                    action=command.action,
                    success=True,
                    card_id=cid0,
                    card_title=command.title or context.get("last_card_title"),
                    affected_cards=targets,
                    report_lines=lines,
                    report_events=rep_ev,
                )

            if not needs_patch and not command.labels:
                return ActionOutcome(
                    text="Укажите, что изменить: название, описание, колонку, статус или лейблы.",
                    action=command.action,
                    success=False,
                    card_id=targets[0][0],
                    card_title=context.get("last_card_title"),
                )

            mem_title = (
                str(command.title).strip()
                if command.title is not None and str(command.title).strip()
                else (targets[0][1] or context.get("last_card_title"))
            )
            self._remember_card(context, targets[0][0], mem_title)

            col_human = (list_name or "").strip()
            if list_id and not col_human:
                col_human = (await self._list_display_name(str(list_id))).strip()

            ordered_labels = sorted(
                {str(x).strip() for x in (command.labels or []) if str(x).strip()},
                key=str.lower,
            )

            all_events: list[ReportEvent] = []
            all_lines: list[str] = []

            for card_id, display_title in targets:
                snap = snapshots.get(card_id) or {}
                item = snap.get("item") if isinstance(snap.get("item"), dict) else {}
                old_title = str(item.get("name") or display_title or "").strip()
                old_list_raw = item.get("listId")
                old_list_id = (
                    str(old_list_raw).strip() if old_list_raw is not None and str(old_list_raw).strip() else ""
                )

                new_nm = (
                    str(command.title).strip()
                    if command.title is not None and str(command.title).strip()
                    else old_title
                )

                if command.title is not None and str(command.title).strip() and new_nm != old_title:
                    ll = f"📋 КАРТОЧКА: «{old_title}» → «{new_nm}»"
                    all_events.append(
                        ReportEvent(
                            section="changed",
                            scope="card",
                            entity="card_title",
                            lines=[ll],
                            card_id=str(card_id),
                            card_title=new_nm,
                        )
                    )
                    all_lines.append(ll)

                if list_id and col_human and str(list_id) != old_list_id:
                    cld = col_human.strip()
                    cl = f"📁 (Перемещена в КОЛОНКА: «{cld}»)"
                    ttl_ev = new_nm
                    all_events.append(
                        ReportEvent(
                            section="changed",
                            scope="card",
                            entity="card_list",
                            lines=[cl],
                            card_id=str(card_id),
                            card_title=ttl_ev,
                        )
                    )
                    all_lines.append(cl)

                if command.description is not None:
                    db = format_description_block(command.description or "")
                    if db:
                        d_lines = [x.strip() for x in db.splitlines() if x.strip()]
                        if d_lines:
                            all_events.append(
                                ReportEvent(
                                    section="changed",
                                    scope="card",
                                    entity="description",
                                    lines=d_lines,
                                    card_id=str(card_id),
                                    card_title=new_nm,
                                )
                            )
                            all_lines.extend(d_lines)

                if command.labels:
                    old_lb = self._label_names_from_card_payload(snap, str(card_id))
                    fl = format_update_card_labels_delta_line(old_lb, list(ordered_labels))
                    if fl:
                        all_events.append(
                            ReportEvent(
                                section="changed",
                                scope="card",
                                entity="card_labels",
                                lines=[fl],
                                card_id=str(card_id),
                                card_title=new_nm,
                            )
                        )
                        all_lines.append(fl)

            out_title = (
                str(command.title).strip()
                if command.title is not None and str(command.title).strip()
                else (targets[0][1] or context.get("last_card_title"))
            )
            sync_ren = bool(command.title is not None and str(command.title).strip())

            if len(targets) > 1:
                return ActionOutcome(
                    text="\n".join(all_lines),
                    action=command.action,
                    success=True,
                    card_id=targets[0][0],
                    card_title=out_title,
                    sync_topic_title=sync_ren,
                    affected_cards=targets,
                    report_lines=all_lines,
                    report_events=all_events,
                )
            return ActionOutcome(
                text="\n".join(all_lines),
                action=command.action,
                success=True,
                card_id=targets[0][0],
                card_title=out_title,
                sync_topic_title=sync_ren,
                affected_cards=targets,
                report_lines=all_lines,
                report_events=all_events,
            )

        if command.action == "delete_card":
            targets = await self._resolve_target_cards(command, context)
            if not targets:
                return ActionOutcome(
                    text="Нет карточки для удаления (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            for card_id, _ in targets:
                await self._planka_req.delete_card(card_id)
            card_title = command.card_title or targets[0][1] or context.get("last_card_title")
            context["last_card_id"] = None
            context["last_card_title"] = None
            if len(targets) > 1:
                lines = [f"📋 КАРТОЧКА: {name or 'без названия'} (удалена)" for _, name in targets]
                return ActionOutcome(
                    text="\n".join(lines),
                    action=command.action,
                    success=True,
                    card_id=targets[0][0],
                    card_title=card_title,
                    affected_cards=targets,
                    report_lines=lines,
                )
            one_name = targets[0][1] or card_title or "карточка"
            lines = [f"📋 КАРТОЧКА: {one_name} (удалена)"]
            return ActionOutcome(
                text=lines[0],
                action=command.action,
                success=True,
                card_id=targets[0][0],
                card_title=card_title,
                affected_cards=targets,
                report_lines=lines,
            )

        if command.action == "checklist_create":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки для чек-листа (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            card_title = context.get("last_card_title")
            checklist_name = (command.checklist_name or "Checklist").strip() or "Checklist"
            task_list = await self._planka_req.create_task_list(card_id, checklist_name)
            task_list_id = (task_list.get("item") or {}).get("id")
            if not task_list_id:
                return ActionOutcome(
                    text="Не удалось создать чек-лист.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            for item in command.checklist:
                await self._planka_req.add_task(str(task_list_id), item, False)
            self._remember_card(context, card_id, context.get("last_card_title"))
            lines = [format_checklist_block(checklist_name, list(command.checklist), completed=None)]
            return ActionOutcome(
                text=f"Чек-лист «{checklist_name}» создан.",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=lines,
            )

        if command.action == "checklist_rename":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для чек-листа.", action=command.action, success=False)
            card_title = context.get("last_card_title")
            old_name = (command.checklist_name or "").strip()
            new_name = (command.checklist_new_name or "").strip()
            if not old_name or not new_name:
                return ActionOutcome(
                    text="Для переименования чек-листа нужны старое и новое название.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                )
            found = await self._planka_req.find_task_list_on_card_by_name(card_id, old_name)
            if not found or not found.get("id"):
                return ActionOutcome(text=f"Не нашёл чек-лист: {old_name}", action=command.action, success=False, card_id=card_id)
            await self._planka_req.update_task_list(str(found["id"]), new_name)
            return ActionOutcome(
                text=f"Чек-лист переименован: {old_name} -> {new_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=[f"🗂️ ЧЕК-ЛИСТ: «{old_name}» → «{new_name}»"],
            )

        if command.action == "checklist_remove":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для удаления чек-листа.", action=command.action, success=False)
            card_title = context.get("last_card_title")
            target_name = (command.checklist_name or "").strip()
            if not target_name:
                return ActionOutcome(text="Укажите название чек-листа для удаления.", action=command.action, success=False, card_id=card_id)
            found = await self._planka_req.find_task_list_on_card_by_name(card_id, target_name)
            if not found or not found.get("id"):
                return ActionOutcome(text=f"Не нашёл чек-лист: {target_name}", action=command.action, success=False, card_id=card_id)
            await self._planka_req.delete_task_list(str(found["id"]))
            return ActionOutcome(
                text=f"Чек-лист удалён: {target_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=[f"🗂️ ЧЕК-ЛИСТ: «{target_name}» (удалён)"],
            )

        if command.action == "checklist_add_item":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            card_title = context.get("last_card_title")
            item_name = command.checklist_item_name or (command.checklist[0] if command.checklist else None)
            if not item_name:
                return ActionOutcome(
                    text="Укажите текст пункта.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            tl_id = await self._resolve_task_list_id(card_id, command)
            if not tl_id:
                created = await self._planka_req.create_task_list(card_id, command.checklist_name or "Checklist")
                tl_id = (created.get("item") or {}).get("id")
            if not tl_id:
                return ActionOutcome(
                    text="Не удалось найти или создать чек-лист.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            await self._planka_req.add_task(str(tl_id), item_name, False)
            self._remember_card(context, card_id, context.get("last_card_title"))
            cl_name = (command.checklist_name or "").strip() or "Checklist"
            return ActionOutcome(
                text=f"Пункт добавлен в чек-лист: {item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=[format_checklist_block(cl_name, [str(item_name)], completed=[False])],
            )

        if command.action == "checklist_complete":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            card_title = context.get("last_card_title")
            if not command.checklist_item_name:
                return ActionOutcome(
                    text="Укажите название пункта (после слова «пункт»).",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._find_task_for_checklist_item(command, card_id)
            if not task:
                return ActionOutcome(
                    text=f"Не нашёл пункт чек-листа: {command.checklist_item_name}",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            tid = task.get("id")
            if not tid:
                return ActionOutcome(
                    text="Не удалось обновить пункт.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            await self._planka_req.update_task(str(tid), is_completed=True)
            self._remember_card(context, card_id, context.get("last_card_title"))
            cl_name = (command.checklist_name or "").strip() or "Checklist"
            item_nm = str(command.checklist_item_name or "")
            return ActionOutcome(
                text=f"Пункт отмечен выполненным: {command.checklist_item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=[format_checklist_block(cl_name, [item_nm], completed=[True])],
            )

        if command.action == "checklist_uncomplete":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            card_title = context.get("last_card_title")
            if not command.checklist_item_name:
                return ActionOutcome(
                    text="Укажите название пункта (после слова «пункт»).",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._find_task_for_checklist_item(command, card_id)
            if not task:
                return ActionOutcome(
                    text=f"Не нашёл пункт чек-листа: {command.checklist_item_name}",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            tid = task.get("id")
            if not tid:
                return ActionOutcome(
                    text="Не удалось обновить пункт.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            await self._planka_req.update_task(str(tid), is_completed=False)
            self._remember_card(context, card_id, context.get("last_card_title"))
            cl_name = (command.checklist_name or "").strip() or "Checklist"
            item_nm = str(command.checklist_item_name or "")
            return ActionOutcome(
                text=f"Отметка выполнения снята: {command.checklist_item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=[format_checklist_block(cl_name, [item_nm], completed=[False])],
            )

        if command.action == "checklist_delete":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            card_title = context.get("last_card_title")
            if not command.checklist_item_name:
                return ActionOutcome(
                    text="Укажите название пункта.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._find_task_for_checklist_item(command, card_id)
            if not task:
                return ActionOutcome(
                    text=f"Не нашёл пункт: {command.checklist_item_name}",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            tid = task.get("id")
            if not tid:
                return ActionOutcome(
                    text="Не удалось удалить пункт.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            await self._planka_req.delete_task(str(tid))
            self._remember_card(context, card_id, context.get("last_card_title"))
            cl_name = (command.checklist_name or "").strip() or "Checklist"
            item_nm = str(command.checklist_item_name or "")
            return ActionOutcome(
                text=f"Пункт удалён: {command.checklist_item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=[f"🗂️ ЧЕК-ЛИСТ: {cl_name}\n  - ☐ {item_nm} (удалён)"],
            )

        if command.action == "checklist_update":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            card_title = context.get("last_card_title")
            if not command.checklist_item_name or not command.checklist_item_new_name:
                return ActionOutcome(
                    text="Нужны старое и новое название пункта.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._find_task_for_checklist_item(command, card_id)
            if not task:
                return ActionOutcome(
                    text=f"Не нашёл пункт: {command.checklist_item_name}",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            tid = task.get("id")
            if not tid:
                return ActionOutcome(
                    text="Не удалось переименовать пункт.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            await self._planka_req.update_task(str(tid), name=command.checklist_item_new_name)
            self._remember_card(context, card_id, context.get("last_card_title"))
            cl_name = (command.checklist_name or "").strip() or "Checklist"
            new_nm = str(command.checklist_item_new_name or "")
            return ActionOutcome(
                text=f"Пункт переименован: {command.checklist_item_new_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=card_title,
                affected_cards=[(card_id, card_title)],
                report_lines=[format_checklist_block(cl_name, [new_nm], completed=[False])],
            )

        return ActionOutcome(
            text="Команда распознана, но действие пока не реализовано.",
            action=command.action,
            success=False,
        )
