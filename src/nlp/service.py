import logging
from typing import Any

from src.config import Settings
from src.nlp.contracts import ParserResult
from src.nlp.providers.yandex_gpt import YandexGptProvider

logger = logging.getLogger(__name__)


class NlpService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._yandex = YandexGptProvider(settings)

    async def parse(self, text: str, llm_context: dict[str, Any] | None = None) -> ParserResult:
        provider = self._settings.nlp_provider.strip().lower()
        if provider == "yandex":
            try:
                cmd = await self._yandex.parse(text, llm_context=llm_context or {})
                return ParserResult(command=cmd, provider="yandex")
            except Exception as exc:
                logger.exception("Yandex parse failed")
                raise RuntimeError(f"NLP provider failed: {exc}") from exc

        raise RuntimeError("Only NLP_PROVIDER=yandex is supported")

    async def board_diff_report(
        self,
        *,
        snapshot_before: str,
        snapshot_after: str,
        executor_notes: str,
        pipeline_trace: Any | None = None,
    ) -> str:
        """Второй вызов LLM: текст отчёта по сравнению снимков доски (без tools)."""
        return await self._yandex.board_diff_report(
            snapshot_before=snapshot_before,
            snapshot_after=snapshot_after,
            executor_notes=executor_notes,
            pipeline_trace=pipeline_trace,
        )
