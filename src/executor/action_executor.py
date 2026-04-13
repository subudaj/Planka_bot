from dataclasses import dataclass, field

from src.nlp.contracts import ParsedCommand
from src.planka.client import PlankaClient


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

    def _remember_card(self, context: dict, card_id: str | None, title: str | None) -> None:
        if self._is_general_mode(context):
            return
        if card_id:
            context["last_card_id"] = card_id
        if title:
            context["last_card_title"] = title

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

    async def execute(self, command: ParsedCommand, context: dict) -> ActionOutcome:
        if getattr(self, "_exec_depth", 0) == 0:
            self._ctx_planka = context.get("_planka") or self._planka
        self._exec_depth = getattr(self, "_exec_depth", 0) + 1
        try:
            return await self._run_execute(command, context)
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
            merged_targets: list[tuple[str, str | None]] = []
            seen_ids: set[str] = set()
            for item in outcomes:
                for card_id, card_title in item.affected_cards:
                    if card_id in seen_ids:
                        continue
                    seen_ids.add(card_id)
                    merged_targets.append((card_id, card_title))
            main_card_id = merged_targets[0][0] if merged_targets else None
            main_card_title = merged_targets[0][1] if merged_targets else None
            merged_report: list[str] = []
            for item in outcomes:
                if item.report_lines:
                    merged_report.extend([ln.strip() for ln in item.report_lines if str(ln).strip()])
                else:
                    for row in str(item.text or "").splitlines():
                        c = row.strip()
                        if c:
                            merged_report.append(c)
            return ActionOutcome(
                text=text,
                action="multi_action",
                success=success,
                card_id=main_card_id,
                card_title=main_card_title,
                affected_cards=merged_targets,
                scope=scope,
                report_lines=merged_report,
            )

        if command.action == "create_list":
            name = (command.list_name or "").strip() or "Без названия"
            existing_list_id = await self._planka_req.resolve_list_id_by_name(name)
            if existing_list_id:
                return ActionOutcome(
                    text=f"Колонка уже существует: {name}",
                    action=command.action,
                    success=True,
                    scope="board",
                )
            created = await self._planka_req.create_list(name)
            lid = (created.get("item") or {}).get("id")
            if lid and not self._is_general_mode(context):
                context["default_list_id"] = str(lid)
            return ActionOutcome(
                text=f"Колонка «{name}» создана на доске. Новые карточки без указания колонки будут попадать в неё.",
                action=command.action,
                success=True,
                scope="board",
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
            cards = await self._planka_req.get_cards_for_list(str(list_id))
            if cards:
                return ActionOutcome(
                    text=(
                        f"Нельзя удалить колонку «{target_name}»: она не пустая "
                        f"(карточек: {len(cards)}). Сначала перенесите или удалите карточки."
                    ),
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
            )

        if command.action == "create_label":
            name = (command.label_name or command.title or "").strip() or "Без названия"
            existing = await self._planka_req.find_label_by_name(name)
            if existing:
                return ActionOutcome(
                    text=f"Лейбл уже существует: {name}",
                    action=command.action,
                    success=True,
                    scope="board",
                )
            await self._planka_req.create_label(name=name)
            return ActionOutcome(
                text=f"Лейбл создан: {name}",
                action=command.action,
                success=True,
                scope="board",
            )

        if command.action == "update_label":
            old_name = (command.label_name or "").strip()
            new_name = (command.label_new_name or command.title or "").strip()
            if not old_name or not new_name:
                return ActionOutcome(
                    text="Для переименования лейбла нужны старое и новое название.",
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
            found_new = await self._planka_req.find_label_by_name(new_name)
            if found_new and str(found_new.get("id") or "") != str(found.get("id") or ""):
                return ActionOutcome(
                    text=f"Нельзя переименовать: лейбл «{new_name}» уже существует.",
                    action=command.action,
                    success=False,
                    scope="board",
                )
            await self._planka_req.update_label(str(found["id"]), new_name)
            return ActionOutcome(
                text=f"Лейбл переименован: {old_name} -> {new_name}",
                action=command.action,
                success=True,
                scope="board",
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
                    lines = [f"Создана карточка «{title}» в колонке «{col_display}»."]
                    if ok_labels:
                        lines.append(f"Назначены лейблы: {', '.join(ok_labels)}.")
                    lines.append(f"На доске нет лейблов с именами: {', '.join(missing)}.")
                    return ActionOutcome(
                        text="\n".join(lines),
                        action=command.action,
                        success=True,
                        card_id=str(card_id) if card_id is not None else None,
                        card_title=title,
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

            lines = [f"Создана карточка «{title}» в колонке «{col_display}»."]
            if command.description:
                lines.append("Добавлено описание карточки.")
            if command.labels:
                lines.append(f"Назначены лейблы: {', '.join(command.labels)}.")
            if command.checklist and card_id:
                lines.append(f"Создан чек-лист «{checklist_title}» с {len(command.checklist)} пунктами.")
            if command.comment and card_id:
                pv = self._preview_text(command.comment)
                lines.append(f"Добавлен комментарий: «{pv}».")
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
            col = (command.column or "").strip() or "—"
            if len(targets) > 1:
                lines = [f"Перемещены карточки в колонку «{col}»:"]
                lines.extend([f"— «{name or 'без названия'}»" for _, name in targets])
                return ActionOutcome(
                    text="\n".join(lines),
                    action=command.action,
                    success=True,
                    card_id=targets[0][0],
                    card_title=targets[0][1] or context.get("last_card_title"),
                    affected_cards=targets,
                    report_lines=lines,
                )
            one_name = targets[0][1] or context.get("last_card_title") or "без названия"
            lines = [f"Перемещена карточка «{one_name}» в колонку «{col}»."]
            return ActionOutcome(
                text=lines[0],
                action=command.action,
                success=True,
                card_id=targets[0][0],
                card_title=context.get("last_card_title"),
                affected_cards=targets,
                report_lines=lines,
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
                lines = [f"Комментарий добавлен к {len(targets)} карточкам:"]
                lines.extend([f"— «{name or 'без названия'}»" for _, name in targets])
                lines.append(f"Текст: «{pv}»")
                return ActionOutcome(
                    text="\n".join(lines),
                    action=command.action,
                    success=True,
                    card_id=targets[0][0],
                    card_title=targets[0][1] or context.get("last_card_title"),
                    affected_cards=targets,
                    report_lines=lines,
                )
            one_name = targets[0][1] or context.get("last_card_title") or "без названия"
            lines = [f"Комментарий добавлен к карточке «{one_name}».", f"Текст: «{pv}»"]
            return ActionOutcome(
                text="\n".join(lines),
                action=command.action,
                success=True,
                card_id=targets[0][0],
                card_title=context.get("last_card_title"),
                affected_cards=targets,
                report_lines=lines,
            )

        if command.action == "update_comment":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для изменения комментария.", action=command.action, success=False)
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
            lines = [
                "Комментарий обновлён.",
                f"Было: «{self._preview_text(command.comment, 80)}».",
                f"Стало: «{self._preview_text(new_text, 80)}».",
            ]
            return ActionOutcome(
                text="\n".join(lines),
                action=command.action,
                success=True,
                card_id=card_id,
                report_lines=lines,
            )

        if command.action == "delete_comment":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для удаления комментария.", action=command.action, success=False)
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
            lines = [f"Комментарий удалён (фрагмент: «{self._preview_text(command.comment, 100)}»)."]
            return ActionOutcome(
                text=lines[0],
                action=command.action,
                success=True,
                card_id=card_id,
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
                if missing:
                    ok_labels = [ln for ln in command.labels if ln not in set(missing)]
                    base_name = targets[0][1] or context.get("last_card_title") or "карточка"
                    lines = [f"Карточка «{base_name}» обновлена."]
                    if ok_labels:
                        lines.append(f"Назначены лейблы: {', '.join(ok_labels)}.")
                    lines.append(f"На доске нет лейблов: {', '.join(missing)}.")
                    return ActionOutcome(
                        text="\n".join(lines),
                        action=command.action,
                        success=True,
                        card_id=targets[0][0],
                        card_title=command.title or context.get("last_card_title"),
                        report_lines=lines,
                    )
            if not needs_patch and not command.labels:
                return ActionOutcome(
                    text="Укажите, что изменить: название, описание, колонку, статус или лейблы.",
                    action=command.action,
                    success=False,
                    card_id=targets[0][0],
                    card_title=context.get("last_card_title"),
                )
            self._remember_card(context, targets[0][0], command.title or targets[0][1] or context.get("last_card_title"))
            col_human = (list_name or "").strip()
            if list_id and not col_human:
                col_human = await self._list_display_name(str(list_id))

            detail: list[str] = []
            if command.title is not None and str(command.title).strip():
                detail.append(f"Новое название: «{command.title.strip()}».")
            if command.description is not None:
                detail.append("Описание карточки обновлено.")
            if list_id and col_human:
                detail.append(f"Колонка: «{col_human}».")
            if command.labels:
                detail.append(f"Лейблы: {', '.join(command.labels)}.")

            if len(targets) > 1:
                lines = [f"Обновлены карточки ({len(targets)}):"]
                lines.extend([f"— «{name or 'без названия'}»" for _, name in targets])
                lines.extend(detail)
                return ActionOutcome(
                    text="\n".join(lines),
                    action=command.action,
                    success=True,
                    card_id=targets[0][0],
                    card_title=command.title or targets[0][1] or context.get("last_card_title"),
                    sync_topic_title=bool(command.title),
                    affected_cards=targets,
                    report_lines=lines,
                )
            one_name = targets[0][1] or context.get("last_card_title") or "карточка"
            lines = [f"Карточка «{one_name}» обновлена."]
            lines.extend(detail)
            return ActionOutcome(
                text="\n".join(lines),
                action=command.action,
                success=True,
                card_id=targets[0][0],
                card_title=command.title or context.get("last_card_title"),
                sync_topic_title=bool(command.title),
                affected_cards=targets,
                report_lines=lines,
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
                lines = [f"Удалены карточки ({len(targets)}):"]
                lines.extend([f"— «{name or 'без названия'}»" for _, name in targets])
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
            lines = [f"Удалена карточка «{one_name}»."]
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
            n = len(command.checklist)
            lines = [f"Создан чек-лист «{checklist_name}».", f"Добавлено пунктов: {n}."]
            return ActionOutcome(
                text="\n".join(lines),
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=context.get("last_card_title"),
                report_lines=lines,
            )

        if command.action == "checklist_rename":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для чек-листа.", action=command.action, success=False)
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
            return ActionOutcome(text=f"Чек-лист переименован: {old_name} -> {new_name}", action=command.action, success=True, card_id=card_id)

        if command.action == "checklist_remove":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(text="Нет карточки для удаления чек-листа.", action=command.action, success=False)
            target_name = (command.checklist_name or "").strip()
            if not target_name:
                return ActionOutcome(text="Укажите название чек-листа для удаления.", action=command.action, success=False, card_id=card_id)
            found = await self._planka_req.find_task_list_on_card_by_name(card_id, target_name)
            if not found or not found.get("id"):
                return ActionOutcome(text=f"Не нашёл чек-лист: {target_name}", action=command.action, success=False, card_id=card_id)
            await self._planka_req.delete_task_list(str(found["id"]))
            return ActionOutcome(text=f"Чек-лист удалён: {target_name}", action=command.action, success=True, card_id=card_id)

        if command.action == "checklist_add_item":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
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
            return ActionOutcome(
                text=f"Пункт добавлен в чек-лист: {item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=context.get("last_card_title"),
            )

        if command.action == "checklist_complete":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            if not command.checklist_item_name:
                return ActionOutcome(
                    text="Укажите название пункта (после слова «пункт»).",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._planka_req.find_task_on_card_by_name(card_id, command.checklist_item_name)
            if task and command.checklist_name:
                tl = await self._planka_req.find_task_list_on_card_by_name(card_id, command.checklist_name)
                if not tl or task.get("taskListId") != tl.get("id"):
                    task = None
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
            return ActionOutcome(
                text=f"Пункт отмечен выполненным: {command.checklist_item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=context.get("last_card_title"),
            )

        if command.action == "checklist_uncomplete":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            if not command.checklist_item_name:
                return ActionOutcome(
                    text="Укажите название пункта (после слова «пункт»).",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._planka_req.find_task_on_card_by_name(card_id, command.checklist_item_name)
            if task and command.checklist_name:
                tl = await self._planka_req.find_task_list_on_card_by_name(card_id, command.checklist_name)
                if not tl or task.get("taskListId") != tl.get("id"):
                    task = None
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
            return ActionOutcome(
                text=f"Отметка выполнения снята: {command.checklist_item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=context.get("last_card_title"),
            )

        if command.action == "checklist_delete":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            if not command.checklist_item_name:
                return ActionOutcome(
                    text="Укажите название пункта.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._planka_req.find_task_on_card_by_name(card_id, command.checklist_item_name)
            if task and command.checklist_name:
                tl = await self._planka_req.find_task_list_on_card_by_name(card_id, command.checklist_name)
                if not tl or task.get("taskListId") != tl.get("id"):
                    task = None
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
            return ActionOutcome(
                text=f"Пункт удалён: {command.checklist_item_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=context.get("last_card_title"),
            )

        if command.action == "checklist_update":
            card_id = await self._resolve_card_id(command, context)
            if not card_id:
                return ActionOutcome(
                    text="Нет карточки (укажите «название» в кавычках).",
                    action=command.action,
                    success=False,
                )
            if not command.checklist_item_name or not command.checklist_item_new_name:
                return ActionOutcome(
                    text="Нужны старое и новое название пункта.",
                    action=command.action,
                    success=False,
                    card_id=card_id,
                    card_title=context.get("last_card_title"),
                )
            task = await self._planka_req.find_task_on_card_by_name(card_id, command.checklist_item_name)
            if task and command.checklist_name:
                tl = await self._planka_req.find_task_list_on_card_by_name(card_id, command.checklist_name)
                if not tl or task.get("taskListId") != tl.get("id"):
                    task = None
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
            return ActionOutcome(
                text=f"Пункт переименован: {command.checklist_item_new_name}",
                action=command.action,
                success=True,
                card_id=card_id,
                card_title=context.get("last_card_title"),
            )

        return ActionOutcome(
            text="Команда распознана, но действие пока не реализовано.",
            action=command.action,
            success=False,
        )
