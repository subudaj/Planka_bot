import re

from src.nlp.contracts import ParsedCommand


class RuleBasedProvider:
    name = "rule_based"

    def parse(self, text: str) -> ParsedCommand:
        msg = text.strip()
        lower = msg.lower()
        command = ParsedCommand(raw_text=msg, confidence=0.55)

        # Strict format: "<action> <object> ..."
        # create card
        m = re.match(
            r"^\s*создай\s+карточк[ау]\s+(.+?)(?:\s+в\s+(?:список|колонку)\s+(.+))?\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "create_card"
            command.title = _strip_wrapped(m.group(1))
            list_part = m.group(2)
            if list_part:
                command.list_name = _strip_wrapped(list_part)
                command.column = command.list_name
            if not command.title:
                command.missing_fields.append("title")
            _lower_conf_if_missing(command)
            return command

        # create list
        m = re.match(r"^\s*создай\s+список\s+(.+?)\s*$", msg, re.IGNORECASE | re.DOTALL)
        if m:
            command.action = "create_list"
            command.list_name = _strip_wrapped(m.group(1))
            if not command.list_name:
                command.missing_fields.append("list_name")
            _lower_conf_if_missing(command)
            return command

        # create label
        m = re.match(r"^\s*создай\s+лейбл\s+(.+?)\s*$", msg, re.IGNORECASE | re.DOTALL)
        if m:
            command.action = "create_label"
            command.label_name = _strip_wrapped(m.group(1))
            if not command.label_name:
                command.missing_fields.append("label_name")
            _lower_conf_if_missing(command)
            return command

        # rename label
        m = re.match(
            r"^\s*(?:переименуй|измени)\s+лейбл\s+(.+?)\s+на\s+(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "update_label"
            command.label_name = _strip_wrapped(m.group(1))
            command.label_new_name = _strip_wrapped(m.group(2))
            if not command.label_name:
                command.missing_fields.append("label_name")
            if not command.label_new_name:
                command.missing_fields.append("label_new_name")
            _lower_conf_if_missing(command)
            return command

        # delete label
        m = re.match(r"^\s*удали\s+лейбл\s+(.+?)\s*$", msg, re.IGNORECASE | re.DOTALL)
        if m:
            command.action = "delete_label"
            command.label_name = _strip_wrapped(m.group(1))
            if not command.label_name:
                command.missing_fields.append("label_name")
            _lower_conf_if_missing(command)
            return command

        # update card description
        m = re.match(
            r"^\s*измени\s+карточк[ау]\s+(.+?)\s+описание\s+на\s+(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "update_card"
            command.card_title = _strip_wrapped(m.group(1))
            command.description = _strip_wrapped(m.group(2))
            if not command.card_title:
                command.missing_fields.append("card_title")
            if not command.description:
                command.missing_fields.append("description")
            _lower_conf_if_missing(command)
            return command

        # update card title
        m = re.match(
            r"^\s*измени\s+карточк[ау]\s+(.+?)\s+название\s+на\s+(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "update_card"
            command.card_title = _strip_wrapped(m.group(1))
            command.title = _strip_wrapped(m.group(2))
            if not command.card_title:
                command.missing_fields.append("card_title")
            if not command.title:
                command.missing_fields.append("title")
            _lower_conf_if_missing(command)
            return command

        # rename card
        m = re.match(
            r"^\s*переименуй\s+карточк[ау]\s+(.+?)\s+в\s+(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "update_card"
            command.card_title = _strip_wrapped(m.group(1))
            command.title = _strip_wrapped(m.group(2))
            if not command.card_title:
                command.missing_fields.append("card_title")
            if not command.title:
                command.missing_fields.append("title")
            _lower_conf_if_missing(command)
            return command

        # move card
        m = re.match(
            r"^\s*перемести\s+карточк[ау]\s+(.+?)\s+в\s+колонку\s+(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "move_card"
            command.card_title = _strip_wrapped(m.group(1))
            command.column = _strip_wrapped(m.group(2))
            if not command.card_title:
                command.missing_fields.append("card_title")
            if not command.column:
                command.missing_fields.append("column")
            _lower_conf_if_missing(command)
            return command

        # delete card
        m = re.match(r"^\s*удали\s+карточк[ау]\s+(.+?)\s*$", msg, re.IGNORECASE | re.DOTALL)
        if m:
            command.action = "delete_card"
            command.card_title = _strip_wrapped(m.group(1))
            command.needs_confirmation = True
            if not command.card_title:
                command.missing_fields.append("card_title")
            _lower_conf_if_missing(command)
            return command

        # add comment
        m = re.match(
            r"^\s*добавь\s+комментарий\s+в\s+карточк[ау]\s+(.+?)\s*:\s*(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "add_comment"
            command.card_title = _strip_wrapped(m.group(1))
            command.comment = _strip_wrapped(m.group(2))
            if not command.card_title:
                command.missing_fields.append("card_title")
            if not command.comment:
                command.missing_fields.append("comment")
            _lower_conf_if_missing(command)
            return command

        # update comment
        m = re.match(
            r"^\s*измени\s+комментарий\s+в\s+карточк[ау]\s+(.+?)\s*:\s*(.+?)\s*->\s*(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "update_comment"
            command.card_title = _strip_wrapped(m.group(1))
            command.comment = _strip_wrapped(m.group(2))
            command.comment_new_text = _strip_wrapped(m.group(3))
            _lower_conf_if_missing(command)
            return command

        # delete comment
        m = re.match(
            r"^\s*удали\s+комментарий\s+в\s+карточк[ау]\s+(.+?)(?:\s*:\s*(.+))?\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "delete_comment"
            command.card_title = _strip_wrapped(m.group(1))
            command.comment = _strip_wrapped(m.group(2) or "")
            _lower_conf_if_missing(command)
            return command

        # create checklist
        m = re.match(
            r"^\s*создай\s+чек-?лист\s+(.+?)\s+в\s+карточк[ау]\s+(.+?)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "checklist_create"
            command.checklist_name = _strip_wrapped(m.group(1))
            command.card_title = _strip_wrapped(m.group(2))
            _lower_conf_if_missing(command)
            return command

        # rename checklist
        m = re.match(
            r"^\s*переименуй\s+чек-?лист\s+(.+?)\s+в\s+карточк[ау]\s+(.+?)\s+на\s+(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "checklist_rename"
            command.checklist_name = _strip_wrapped(m.group(1))
            command.card_title = _strip_wrapped(m.group(2))
            command.checklist_new_name = _strip_wrapped(m.group(3))
            _lower_conf_if_missing(command)
            return command

        # delete checklist
        m = re.match(
            r"^\s*удали\s+чек-?лист\s+(.+?)\s+в\s+карточк[ау]\s+(.+?)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "checklist_remove"
            command.checklist_name = _strip_wrapped(m.group(1))
            command.card_title = _strip_wrapped(m.group(2))
            _lower_conf_if_missing(command)
            return command

        # checklist add item
        m = re.match(
            r"^\s*добавь\s+пункт\s+(.+?)\s+в\s+карточк[ау]\s+(.+?)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "checklist_add_item"
            command.checklist_item_name = _strip_wrapped(m.group(1))
            command.card_title = _strip_wrapped(m.group(2))
            if not command.checklist_item_name:
                command.missing_fields.append("checklist_item_name")
            if not command.card_title:
                command.missing_fields.append("card_title")
            _lower_conf_if_missing(command)
            return command

        # checklist update item
        m = re.match(
            r"^\s*измени\s+пункт\s+(.+?)\s+в\s+карточке\s+(.+?)\s+на\s+(.+)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "checklist_update"
            command.checklist_item_name = _strip_wrapped(m.group(1))
            command.card_title = _strip_wrapped(m.group(2))
            command.checklist_item_new_name = _strip_wrapped(m.group(3))
            if not command.checklist_item_name:
                command.missing_fields.append("checklist_item_name")
            if not command.checklist_item_new_name:
                command.missing_fields.append("checklist_item_new_name")
            if not command.card_title:
                command.missing_fields.append("card_title")
            _lower_conf_if_missing(command)
            return command

        # checklist delete item
        m = re.match(
            r"^\s*удали\s+пункт\s+(.+?)\s+в\s+карточке\s+(.+?)\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "checklist_delete"
            command.checklist_item_name = _strip_wrapped(m.group(1))
            command.card_title = _strip_wrapped(m.group(2))
            if not command.checklist_item_name:
                command.missing_fields.append("checklist_item_name")
            if not command.card_title:
                command.missing_fields.append("card_title")
            _lower_conf_if_missing(command)
            return command

        # checklist complete item
        m = re.match(
            r"^\s*отметь\s+пункт\s+(.+?)\s+в\s+карточке\s+(.+?)\s+выполненным\s*$",
            msg,
            re.IGNORECASE | re.DOTALL,
        )
        if m:
            command.action = "checklist_complete"
            command.checklist_item_name = _strip_wrapped(m.group(1))
            command.card_title = _strip_wrapped(m.group(2))
            if not command.checklist_item_name:
                command.missing_fields.append("checklist_item_name")
            if not command.card_title:
                command.missing_fields.append("card_title")
            _lower_conf_if_missing(command)
            return command

        command.action = "unknown"
        command.hint = (
            "Используйте формат: действие + объект + параметры. "
            "Пример: 'создай карточку Название', "
            "'переименуй карточку Старое в Новое', "
            "'добавь пункт Текст в карточку Название', "
            "'добавь комментарий в карточку Название: Текст'."
        )
        command.confidence = 0.2
        return command


def _lower_conf_if_missing(command: ParsedCommand) -> None:
    if command.missing_fields:
        command.confidence = min(command.confidence, 0.45)


def _strip_wrapped(text: str) -> str:
    t = text.strip().strip(" .")
    if len(t) >= 2:
        pairs = (("«", "»"), ('"', '"'), ("'", "'"))
        for left, right in pairs:
            if t.startswith(left) and t.endswith(right):
                return t[1:-1].strip()
    return t
