"""Определение, вносит ли распознанная команда изменения на доску Planka."""

from src.nlp.contracts import ParsedCommand

_NON_MUTATING_ACTIONS = frozenset({"unknown", "show_card"})


def command_mutates_planka_board(command: ParsedCommand) -> bool:
    """
    True, если после исполнения ожидаются изменения на доске (не show_card / unknown).

    Учитывает пакеты с полем operations по той же схеме, что и ActionExecutor.execute.
    """
    if command.action in _NON_MUTATING_ACTIONS:
        return False
    if command.action == "multi_action":
        ops = command.operations or []
        if not ops:
            return False
        return any(
            command_mutates_planka_board(ParsedCommand.model_validate(raw))
            for raw in ops
            if isinstance(raw, dict)
        )
    if command.operations:
        base = command.model_copy(deep=True)
        base.operations = []
        if command_mutates_planka_board(base):
            return True
        return any(
            command_mutates_planka_board(ParsedCommand.model_validate(raw))
            for raw in command.operations
            if isinstance(raw, dict)
        )
    return True
