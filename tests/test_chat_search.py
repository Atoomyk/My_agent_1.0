import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from project_agent import chats  # noqa: E402
from project_agent.chat_store import (  # noqa: E402
    CHAT_SEARCH_DELAY_MS,
    ChatStoreMixin,
    chat_search_rows,
)
from project_agent.chat_view import ChatViewMixin  # noqa: E402


class _Var:
    """Минимальная замена StringVar: в тестах Tk не поднимаем."""

    def __init__(self, value: str = "") -> None:
        self._value = value

    def get(self) -> str:
        return self._value

    def set(self, value: str) -> None:
        self._value = value


class _SearchRig(ChatStoreMixin):
    def __init__(self) -> None:
        self._chat_query = ""
        self._chat_search_job = None
        self._chat_search_mute = False
        self.chat_search_var = _Var()
        self.refreshed = 0
        self.jobs: dict[int, tuple[int, object]] = {}
        self._seq = 0

    def after(self, delay, callback):
        self._seq += 1
        self.jobs[self._seq] = (delay, callback)
        return self._seq

    def after_cancel(self, job) -> None:
        self.jobs.pop(job, None)

    def _refresh_chat_list(self) -> None:
        self.refreshed += 1

    def run_jobs(self) -> None:
        jobs = dict(self.jobs)
        self.jobs.clear()
        for _delay, callback in jobs.values():
            callback()


class ChatSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"APPDATA": self._tmp.name})
        self.env.start()
        self.project = Path(self._tmp.name) / "proj"
        self.project.mkdir()
        self.other_project = Path(self._tmp.name) / "other"
        self.other_project.mkdir()
        chats._SEARCH_CACHE.clear()

    def tearDown(self) -> None:
        chats._SEARCH_CACHE.clear()
        self.env.stop()
        self._tmp.cleanup()

    def _save(self, title: str, lines: list[str], project: Path | None = None) -> str:
        chat_id = chats.new_chat_id()
        chats.save_chat(
            chat_id,
            title,
            str(project or self.project),
            lines,
            messages=[{"role": "user", "content": "история модели"}],
            provider="openai",
            fresh=True,
        )
        return chat_id

    def test_finds_by_title_only(self):
        chat_id = self._save("Разбор парсера", ["Вы: привет"])

        by_title, by_text = chats.search_chats(str(self.project), "парсер")

        self.assertEqual([item["id"] for item in by_title], [chat_id])
        self.assertEqual(by_text, [])

    def test_finds_by_feed_line_with_snippet(self):
        chat_id = self._save(
            "Беседа",
            [
                "Вы: "
                + "длинное вступление " * 4
                + "середина про кэш запросов и ещё довольно много текста после находки",
            ],
        )

        by_title, by_text = chats.search_chats(str(self.project), "кэш")

        self.assertEqual(by_title, [])
        self.assertEqual([item["id"] for item in by_text], [chat_id])
        self.assertIn("кэш", by_text[0]["snippet"])
        self.assertTrue(by_text[0]["snippet"].startswith("…"))
        self.assertTrue(by_text[0]["snippet"].endswith("…"))

    def test_search_is_case_insensitive(self):
        chat_id = self._save("Беседа", ["Вы: Привет Мир"])

        _by_title, by_text = chats.search_chats(str(self.project), "ПРИВЕТ")

        self.assertEqual([item["id"] for item in by_text], [chat_id])

    def test_multiword_query_matches_across_lines(self):
        # Слова запроса могут оказаться на соседних строках ленты.
        chat_id = self._save("Беседа", ["Вы: привет", "мир"])

        _by_title, by_text = chats.search_chats(str(self.project), "привет мир")

        self.assertEqual([item["id"] for item in by_text], [chat_id])

    def test_markdown_markers_do_not_break_phrase(self):
        chat_id = self._save("Беседа", ["Ассистент: **Версия 3.1.0** теперь хранится в одном месте"])

        _by_title, by_text = chats.search_chats(str(self.project), "Версия 3.1.0 теперь")

        self.assertEqual([item["id"] for item in by_text], [chat_id])
        self.assertIn("Версия 3.1.0", by_text[0]["snippet"])

    def test_inline_code_and_list_markers_do_not_break_phrase(self):
        chat_id = self._save("Беседа", ["Ассистент: - `кэш` запросов сбрасывается"])

        _by_title, by_text = chats.search_chats(str(self.project), "кэш запросов")

        self.assertEqual([item["id"] for item in by_text], [chat_id])

    def test_words_from_different_lines_do_not_glue_through_other_text(self):
        self._save("Беседа", ["Вы: привет", "Ассистент: мир"])

        self.assertEqual(chats.search_chats(str(self.project), "привет мир"), ([], []))

    def test_model_history_is_not_searched(self):
        # «история модели» лежит только в messages — в ленте её нет.
        self._save("Беседа", ["Вы: привет"])

        self.assertEqual(chats.search_chats(str(self.project), "история"), ([], []))

    def test_title_match_is_not_duplicated_in_feed_group(self):
        chat_id = self._save("Про кэш", ["Вы: про кэш тоже тут"])

        by_title, by_text = chats.search_chats(str(self.project), "кэш")

        self.assertEqual([item["id"] for item in by_title], [chat_id])
        self.assertEqual(by_text, [])

    def test_empty_and_blank_query_returns_nothing(self):
        self._save("Беседа", ["Вы: привет"])

        self.assertEqual(chats.search_chats(str(self.project), "   "), ([], []))
        self.assertEqual(chats.search_chats(str(self.project), ""), ([], []))

    def test_other_project_chats_are_ignored(self):
        foreign_id = self._save("Чужая беседа", ["Вы: привет"], project=self.other_project)

        by_title, by_text = chats.search_chats(str(self.project), "чужая")

        self.assertEqual(by_title, [])
        self.assertEqual(by_text, [])
        self.assertNotIn(foreign_id, [item["id"] for item in by_text])

    def test_feed_text_is_cached_until_file_changes(self):
        self._save("Беседа", ["Вы: привет"])
        reads: list[str] = []
        original = Path.read_text

        def counting(path_obj, *args, **kwargs):
            reads.append(path_obj.name)
            return original(path_obj, *args, **kwargs)

        with mock.patch.object(Path, "read_text", counting):
            chats.search_chats(str(self.project), "привет")
            first = len(reads)
            self.assertEqual(first, 1)
            chats.search_chats(str(self.project), "привет")
            self.assertEqual(len(reads), first)

    def test_changed_chat_drops_stale_cache(self):
        chat_id = self._save("Беседа", ["Вы: привет"])

        self.assertEqual(chats.search_chats(str(self.project), "коллизия"), ([], []))

        chats.save_chat(
            chat_id,
            "Беседа",
            str(self.project),
            ["Вы: привет", "Ассистент: редкая коллизия в кэше"],
            messages=[{"role": "user", "content": "привет"}],
            provider="openai",
            fresh=True,
        )

        _by_title, by_text = chats.search_chats(str(self.project), "коллизия")
        self.assertEqual([item["id"] for item in by_text], [chat_id])

    def test_finds_own_request_line(self):
        chat_id = self._save("Беседа", ["Вы: Как сделать поиск по беседам\n09:15", "Ассистент: ответ"])

        _by_title, by_text = chats.search_chats(str(self.project), "поиск по беседам")

        self.assertEqual([item["id"] for item in by_text], [chat_id])
        self.assertIn("Вы: Как сделать", by_text[0]["snippet"])

    def test_snippet_stays_within_matched_line(self):
        self._save("Беседа", ["Вы: привет\n09:15", "Ассистент: нашёл редкую коллизию в кэше\n09:16"])

        _by_title, by_text = chats.search_chats(str(self.project), "коллизию")

        snippet = by_text[0]["snippet"]
        self.assertIn("коллизию", snippet)
        self.assertNotIn("09:", snippet)
        self.assertNotIn("привет", snippet)

    def test_snippet_keeps_multiline_phrase(self):
        self._save("Беседа", ["Вы: первая строка\nвторая строка\n09:15", "Ассистент: ответ"])

        _by_title, by_text = chats.search_chats(str(self.project), "первая строка вторая")

        snippet = by_text[0]["snippet"]
        self.assertIn("первая строка", snippet)
        self.assertIn("вторая строка", snippet)
        self.assertNotIn("09:", snippet)

    def test_snippet_is_short_and_collapsed(self):
        line = "Вы: " + "слово " * 60 + "находка " + "ещё " * 60
        self._save("Беседа", [line])

        _by_title, by_text = chats.search_chats(str(self.project), "находка")

        snippet = by_text[0]["snippet"]
        self.assertIn("находка", snippet)
        self.assertLessEqual(len(snippet), chats.SEARCH_BEFORE + len("находка") + chats.SEARCH_AFTER + 2)
        self.assertNotIn("  ", snippet)


class ChatSearchRowsTests(unittest.TestCase):
    def test_rows_group_titles_and_snippets(self):
        rows = chat_search_rows(
            [{"id": "a" * 32, "title": "Первый"}],
            [{"id": "b" * 32, "title": "Второй", "snippet": "…кусок ленты…"}],
        )

        self.assertEqual([row[0] for row in rows], ["", rows[0][1], "", rows[2][1]])
        self.assertEqual([row[2] for row in rows][0].strip(), "Названия")
        self.assertEqual([row[2] for row in rows][2].strip(), "В диалогах")
        self.assertEqual(rows[1][3], "Первый")
        self.assertEqual(rows[3][2], "Второй — …кусок ленты…")
        self.assertEqual(rows[3][3], "Второй")
        self.assertTrue(all(row[4] is False for row in (rows[1], rows[3])))

    def test_empty_result_has_single_inactive_row(self):
        rows = chat_search_rows([], [])

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "")
        self.assertTrue(rows[0][4])
        self.assertIn("Ничего не найдено", rows[0][2])


class ChatSearchFieldTests(unittest.TestCase):
    def test_typing_schedules_delayed_refresh(self):
        rig = _SearchRig()

        rig.chat_search_var.set("кэш")
        rig._on_chat_search_changed()

        self.assertEqual(rig._chat_query, "кэш")
        self.assertEqual(rig.refreshed, 0)
        self.assertEqual([delay for delay, _cb in rig.jobs.values()], [CHAT_SEARCH_DELAY_MS])

        rig.run_jobs()
        self.assertEqual(rig.refreshed, 1)

    def test_clearing_query_refreshes_immediately(self):
        rig = _SearchRig()
        rig.chat_search_var.set("кэш")
        rig._on_chat_search_changed()
        rig.run_jobs()

        result = rig._clear_chat_search()

        self.assertEqual(result, "break")
        self.assertEqual(rig._chat_query, "")
        self.assertEqual(rig.chat_search_var.get(), "")
        self.assertEqual(rig.refreshed, 2)

    def test_reset_does_not_rebuild_list_and_cancels_job(self):
        rig = _SearchRig()
        rig.chat_search_var.set("кэш")
        rig._on_chat_search_changed()

        rig._reset_chat_search()

        self.assertEqual(rig._chat_query, "")
        self.assertEqual(rig.jobs, {})
        self.assertEqual(rig.refreshed, 0)


class _FakeTextbox:
    def __init__(self, text: str) -> None:
        self._text = text

    def get(self, *_args):
        return self._text


class _RevealRig(ChatViewMixin):
    """Только та часть ленты, которая нужна reveal_chat_search."""

    def __init__(self, text: str, search_open: bool = False) -> None:
        self.chat = type("_Box", (), {"_textbox": _FakeTextbox(text)})()
        self.opened: list[tuple[str | None, bool]] = []
        self.closed: list[bool] = []
        self._search_open = search_open

    def open_chat_search(self, query=None, focus: bool = True) -> None:
        self.opened.append((query, focus))

    def close_chat_search(self, _event=None, focus_task: bool = True):
        self.closed.append(focus_task)
        return "break"


class ChatRevealTests(unittest.TestCase):
    def test_phrase_in_feed_opens_search_on_phrase_with_focus(self):
        rig = _RevealRig("Ассистент\nВерсия 3.1.0 теперь хранится в одном месте\n12:30")

        rig.reveal_chat_search("Версия 3.1.0 теперь")

        self.assertEqual(rig.opened, [("Версия 3.1.0 теперь", True)])

    def test_markdown_mismatch_falls_back_to_word(self):
        rig = _RevealRig("Ассистент\n**Версия 3.1.0** теперь хранится в одном месте\n12:30")

        rig.reveal_chat_search("Версия 3.1.0 теперь")

        self.assertEqual(rig.opened, [("Версия", True)])

    def test_no_match_in_feed_keeps_chat_as_is(self):
        rig = _RevealRig("Ассистент\nсовсем другой текст\n12:30")

        rig.reveal_chat_search("Версия 3.1.0 теперь")

        self.assertEqual(rig.opened, [])

    def test_no_match_closes_stale_search_bar(self):
        rig = _RevealRig("Ассистент\nсовсем другой текст\n12:30", search_open=True)

        rig.reveal_chat_search("Версия 3.1.0 теперь")

        self.assertEqual(rig.opened, [])
        self.assertEqual(rig.closed, [False])

    def test_no_match_keeps_closed_search_bar_closed(self):
        rig = _RevealRig("Ассистент\nсовсем другой текст\n12:30")

        rig.reveal_chat_search("Версия 3.1.0 теперь")

        self.assertEqual(rig.closed, [])

    def test_empty_query_does_nothing(self):
        rig = _RevealRig("Ассистент\nВерсия 3.1.0 теперь\n12:30", search_open=True)

        rig.reveal_chat_search("   ")

        self.assertEqual(rig.opened, [])
        self.assertEqual(rig.closed, [])


if __name__ == "__main__":
    unittest.main()
