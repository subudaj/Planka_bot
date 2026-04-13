"""Юнит-тесты разбора «текстового» create_card и очистки ответа для пользователя (без LLM)."""

import unittest

from src.nlp.llm_sanitize import sanitize_llm_text_for_user, try_parse_verbose_create_card


class TestVerboseCreateCard(unittest.TestCase):
    def test_parses_title_and_column(self) -> None:
        t = 'Выполняю\n\ncreate_card(title="4", column="В работе")'
        d = try_parse_verbose_create_card(t)
        self.assertIsNotNone(d)
        assert d is not None
        self.assertEqual(d.get("action"), "create_card")
        self.assertEqual(d.get("title"), "4")
        self.assertEqual(d.get("column"), "В работе")

    def test_bracket_form(self) -> None:
        t = '[create_card(title="x", column="Backlog")]'
        d = try_parse_verbose_create_card(t)
        self.assertIsNotNone(d)
        assert d is not None
        self.assertEqual(d.get("title"), "x")
        self.assertEqual(d.get("column"), "Backlog")

    def test_title_only(self) -> None:
        d = try_parse_verbose_create_card('create_card(title="Задача")')
        self.assertIsNotNone(d)
        assert d is not None
        self.assertEqual(d.get("title"), "Задача")
        self.assertNotIn("column", d)


class TestSanitizeForUser(unittest.TestCase):
    def test_removes_create_card_line(self) -> None:
        t = 'Выполняю\n\ncreate_card(title="4", column="В работе")'
        self.assertEqual(sanitize_llm_text_for_user(t).strip(), "Выполняю")

    def test_removes_line_with_bullet_or_indent_before_create_card(self) -> None:
        t = 'Выполняю\n\n• create_card(title="4", column="В работе")'
        self.assertEqual(sanitize_llm_text_for_user(t).strip(), "Выполняю")

    def test_removes_markdown_wrapped_tool_line(self) -> None:
        t = "Выполняю\n\n**create_card**(title=\"x\")"
        out = sanitize_llm_text_for_user(t).strip()
        self.assertNotIn("create_card", out.lower())
        self.assertIn("выполня", out.lower())

    def test_empty_after_strip_uses_fallback(self) -> None:
        out = sanitize_llm_text_for_user('create_card(title="a", column="b")')
        self.assertIn("уточнен", out.lower())


class TestVerboseSmartQuotes(unittest.TestCase):
    def test_unicode_quotes_around_values(self) -> None:
        # « » вокруг значений после нормализации дают обычные кавычки
        t = "create_card(title=\u201c4\u201d, column=\u201cВ работе\u201d)"
        d = try_parse_verbose_create_card(t)
        self.assertIsNotNone(d)
        assert d is not None
        self.assertEqual(d.get("title"), "4")
        self.assertEqual(d.get("column"), "В работе")


if __name__ == "__main__":
    unittest.main()
