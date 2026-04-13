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
