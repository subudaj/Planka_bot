from dataclasses import dataclass
from typing import Any

from src.nlp.contracts import ParsedCommand


@dataclass
class DialogDecision:
    can_execute: bool
    response_text: str
    pending_confirmation: bool = False


_DESTRUCTIVE_ACTIONS = {"delete_label", "delete_list", "delete_card"}


def _collect_destructive_ops(command: ParsedCommand) -> list[ParsedCommand]:
    """Return all destructive sub-commands from a packet (and the root command if destructive)."""
    result: list[ParsedCommand] = []
    if command.action in _DESTRUCTIVE_ACTIONS:
        result.append(command)
    for raw_op in command.operations or []:
        try:
            op = ParsedCommand.model_validate(raw_op)
            if op.action in _DESTRUCTIVE_ACTIONS:
                result.append(op)
        except Exception:
            pass
    return result


class DialogManager:
    def process(
        self,
        command: ParsedCommand,
        board_context: dict[str, Any] | None = None,
    ) -> DialogDecision:
        if command.hint:
            return DialogDecision(can_execute=False, response_text=command.hint)

        if command.action == "unknown":
            return DialogDecision(
                can_execute=False,
                response_text=(
                    "Не понял действие. Напишите проще: создать/изменить/переместить/удалить/комментарий."
                ),
            )

        if command.action == "update_card" and not command.operations:
            has_change = (
                command.title is not None
                or command.description is not None
                or bool(command.labels)
                or bool(command.column)
                or bool(command.status)
            )
            if not has_change:
                return DialogDecision(
                    can_execute=False,
                    response_text=(
                        "Укажите, что изменить: название, описание, колонку, статус "
                        "или лейблы (строка «метки: …»)."
                    ),
                )

        def _update_label_payload_empty(cmd: ParsedCommand) -> bool:
            return not (cmd.label_new_name or "").strip() and not (cmd.label_color or "").strip()

        def _update_label_old_name_missing(cmd: ParsedCommand) -> bool:
            return not (cmd.label_name or "").strip()

        if command.action == "update_label":
            if _update_label_old_name_missing(command):
                return DialogDecision(
                    can_execute=False,
                    response_text="Укажите текущее название лейбла (как в снимке доски).",
                )
            if _update_label_payload_empty(command):
                return DialogDecision(
                    can_execute=False,
                    response_text="Укажите новое название лейбла и/или новый цвет (код в скобках в снимке доски).",
                )

        if command.action == "multi_action":
            for raw_op in command.operations or []:
                if not isinstance(raw_op, dict):
                    continue
                try:
                    op = ParsedCommand.model_validate(raw_op)
                except Exception:
                    continue
                if op.action != "update_label":
                    continue
                if _update_label_old_name_missing(op):
                    return DialogDecision(
                        can_execute=False,
                        response_text="В пакете действий для смены лейбла не указано текущее название лейбла.",
                    )
                if _update_label_payload_empty(op):
                    return DialogDecision(
                        can_execute=False,
                        response_text=(
                            "В пакете действий для лейбла нужно указать новое имя и/или цвет "
                            "(иначе нечего менять)."
                        ),
                    )

        if command.missing_fields:
            return DialogDecision(
                can_execute=False,
                response_text=f"Нужно уточнить поля: {', '.join(command.missing_fields)}.",
            )

        # Collect all destructive ops (root + inside packet) and ask once if not yet confirmed
        if not command.confirmed:
            destructive_ops = _collect_destructive_ops(command)
            if destructive_ops:
                ctx = board_context or {}
                warning = _build_batch_delete_warning(destructive_ops, ctx)
                return DialogDecision(
                    can_execute=False,
                    response_text=warning,
                    pending_confirmation=True,
                )

        return DialogDecision(can_execute=True, response_text=command.llm_reply or "Выполняю.")


def _build_batch_delete_warning(
    ops: list[ParsedCommand], ctx: dict[str, Any]
) -> str:
    """Build a single warning message for all destructive ops in a batch."""
    cards_to_delete: list[str] = []
    lists_to_delete: list[str] = []
    labels_to_delete: list[str] = []

    for op in ops:
        if op.action == "delete_card":
            titles = list(op.card_titles) or (
                [op.card_title] if op.card_title else ([op.title] if op.title else [])
            )
            cards_to_delete.extend(t for t in titles if t)
        elif op.action == "delete_list":
            name = (op.list_name or op.column or "").strip()
            if name:
                lists_to_delete.append(name)
        elif op.action == "delete_label":
            name = (op.label_name or op.title or "").strip()
            if name:
                labels_to_delete.append(name)

    parts: list[str] = []

    if labels_to_delete:
        cards_with_label: list[str] = ctx.get("cards_with_label", [])
        for name in labels_to_delete:
            if cards_with_label:
                cards_str = ", ".join(f"«{c}»" for c in cards_with_label)
                parts.append(
                    f"Лейбл «{name}» исчезнет со всех карточек и с доски "
                    f"(назначен: {cards_str})."
                )
            else:
                parts.append(f"Лейбл «{name}» будет удалён с доски.")

    if lists_to_delete:
        card_count: int = ctx.get("column_card_count", 0)
        card_names: list[str] = ctx.get("column_card_names", [])
        for name in lists_to_delete:
            if card_count:
                listed = [f"«{c}»" for c in card_names[:5]]
                if card_count > 5:
                    listed.append(f"и ещё {card_count - 5}")
                names_str = ", ".join(listed)
                parts.append(
                    f"Колонка «{name}» будет удалена вместе с {card_count} карт.: {names_str}."
                )
            else:
                parts.append(f"Колонка «{name}» будет удалена.")

    if cards_to_delete:
        # deduplicate preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for t in cards_to_delete:
            if t not in seen:
                seen.add(t)
                unique.append(t)
        cards_str = ", ".join(f"«{t}»" for t in unique)
        noun = "Карточка" if len(unique) == 1 else "Карточки"
        parts.append(f"{noun} {cards_str} будут удалены безвозвратно.")

    if not parts:
        return "Вы уверены? Продолжить?"

    body = "\n".join(parts)
    return f"{body}\nПродолжить?"
