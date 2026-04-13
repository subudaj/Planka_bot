from dataclasses import dataclass

from src.nlp.contracts import ParsedCommand


@dataclass
class DialogDecision:
    can_execute: bool
    response_text: str
    pending_confirmation: bool = False


class DialogManager:
    def process(self, command: ParsedCommand) -> DialogDecision:
        if command.operations:
            return DialogDecision(
                can_execute=True,
                response_text=command.llm_reply or "Выполняю пакет действий.",
            )

        if command.hint:
            return DialogDecision(can_execute=False, response_text=command.hint)

        if command.action == "unknown":
            return DialogDecision(
                can_execute=False,
                response_text=(
                    "Не понял действие. Напишите проще: создать/изменить/переместить/удалить/комментарий."
                ),
            )

        if command.action == "update_card":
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

        if command.missing_fields:
            return DialogDecision(
                can_execute=False,
                response_text=f"Нужно уточнить поля: {', '.join(command.missing_fields)}.",
            )

        return DialogDecision(can_execute=True, response_text=command.llm_reply or "Выполняю.")
