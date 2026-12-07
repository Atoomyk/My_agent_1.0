"""Хранилище чатов: сохранение, список, открытие и удаление беседы.

Перенесено из ``project_agent.app`` дословно, без изменения поведения.
Внутри — только та часть ``App``, которая относится к чатам: создание беседы
(``new_chat``), запись ленты и истории модели (``_remember`` → отложенная запись
``_schedule_chat_save``/``_run_chat_save`` с паузой ``CHAT_SAVE_DELAY_MS``,
немедленная ``_store_chat`` → ``_write_chat``),
список чатов в боковой панели (``_refresh_chat_list``, ``_style_chat_groups``,
``_on_chat_select``), поиск по беседам (``_on_chat_search_changed``,
``_refresh_chat_list`` с запросом, ``chat_search_rows``), открытие
и восстановление (``_open_chat``, ``_restore_last_chat``), память
о последнем чате (``_remember_last_chat``, ``_prune_last_chats``) и удаление
(``delete_chat_item``).

Модуль **не импортирует** ``project_agent.app`` (иначе цикл). Всё нужное
приходит через ``self`` — экземпляр ``App``: ``chat_tree``, ``chat_id``,
``chat_title``, ``transcript``, ``last_chats``, ``agent``, ``checkpoints``,
``_chat_list_lock``, ``running``, ``_clear_box``, ``_fit_labels``,
``_show_transcript``, ``_forget_retry``, ``_apply_context``, ``_hide_at_popup``,
``collect_settings``, ``set_status``, ``write_chat``. Поэтому код оформлен
миксином ``ChatStoreMixin``: методы остаются методами ``App``, но живут
в отдельном файле.

Состояние чатов (``chat_id``, ``chat_title``, ``transcript``, ``last_chats``,
``_chat_list_lock``) осталось в ``App.__init__``: его читают и пишут другие
части ``App``, а сам перенос — дословный.

Формат файла чата и его версия живут в ``project_agent.chats`` — этот модуль
только вызывает ``save_chat``/``load_chat``/``list_chats``/``delete_chat``.
"""

from __future__ import annotations

from pathlib import Path

from project_agent.chats import (
    delete_chat,
    group_chats,
    list_chats,
    load_chat,
    rename_chat,
    save_chat,
    search_chats,
)
from project_agent.checkpoints import delete_checkpoints
from project_agent.config import folder_key, save_last_chats
from project_agent.dialogs import ConfirmDialog, NameDialog
from project_agent.secrets import Scrubber, literals_from_settings, scrub_outbound
from project_agent.ui_theme import HINT
from project_agent.ui_widgets import _tone

_GROUP_PREFIX = "__group__:"
_GROUP_INDENT = "   "
_EMPTY_IID = f"{_GROUP_PREFIX}empty"
_TITLE_GROUP = f"{_GROUP_PREFIX}title"
_TEXT_GROUP = f"{_GROUP_PREFIX}text"
# Пауза перед отложенной записью чата: за один ход строк в ленте много,
# а полная перезапись файла на каждую — квадратичная цена.
CHAT_SAVE_DELAY_MS = 800
# Пауза перед поиском по беседам: пока человек печатает, ленту не читаем.
CHAT_SEARCH_DELAY_MS = 220


def chat_search_rows(by_title: list[dict], by_text: list[dict]) -> list[tuple[str, str, str, str, bool]]:
    """Строки дерева чатов для результатов поиска.

    Элемент — ``(родитель, iid, подпись, заголовок беседы, это группа)``.
    Заголовок нужен отдельно: у совпадений в ленте подпись содержит ещё
    и фрагмент, а переименование и удаление должны показывать чистое название.
    """
    rows: list[tuple[str, str, str, str, bool]] = []
    for group_iid, label, items in (
        (_TITLE_GROUP, "Названия", by_title),
        (_TEXT_GROUP, "В диалогах", by_text),
    ):
        if not items:
            continue
        rows.append(("", group_iid, f"{_GROUP_INDENT}{label}", "", True))
        for item in items:
            title = str(item.get("title") or "")
            snippet = str(item.get("snippet") or "")
            rows.append((group_iid, str(item["id"]), f"{title} — {snippet}" if snippet else title, title, False))
    if not rows:
        rows.append(("", _EMPTY_IID, f"{_GROUP_INDENT}Ничего не найдено", "", True))
    return rows


class ChatStoreMixin:
    def _schedule_chat_save(self) -> None:
        """Отложить запись чата: за один ход строк в ленте много.

        Каждая строка раньше переписывала файл целиком (Scrubber по всей ленте,
        export_session по всей истории, json.dumps всего файла), то есть цена
        хода росла квадратично. Теперь запись одна — после паузы. Все прочие
        вызовы ``_store_chat`` остаются синхронными и вызывают ``_cancel_chat_save``.
        """
        self._chat_save_pending = True
        if getattr(self, "_chat_save_job", None) is not None:
            return
        try:
            self._chat_save_job = self.after(CHAT_SAVE_DELAY_MS, self._run_chat_save)
        except Exception:
            # Нет цикла Tk (тесты, ранний старт) — пишем сразу, как раньше.
            self._run_chat_save()

    def _run_chat_save(self) -> None:
        self._chat_save_job = None
        if not getattr(self, "_chat_save_pending", False):
            return
        self._chat_save_pending = False
        self._write_chat(fresh=True)

    def _cancel_chat_save(self) -> None:
        job = getattr(self, "_chat_save_job", None)
        if job is None:
            return
        self._chat_save_job = None
        try:
            self.after_cancel(job)
        except Exception:
            pass

    def new_chat(self) -> None:
        if self.running:
            return
        self._hide_at_popup()
        self.clear_attachments()
        self._store_chat()
        self.chat_id = None
        self.chat_title = ""
        self.transcript.clear()
        self._forget_retry()
        self.checkpoints.clear()
        self._clear_box(self.chat)
        self.agent.reset_session(announce=False)
        self._apply_context(0, self.context_limit, False)
        self._remember_last_chat()
        self._reset_chat_search()
        self._refresh_chat_list()
        self._fit_labels()
        self.set_status("Новый чат")

    def _remember(self, text: str) -> None:
        line = text.rstrip()
        if not line or not self.chat_id:
            return
        self.transcript.append(line)
        # Новая строка в ленте — единственный повод сдвинуть дату изменения беседы.
        self._schedule_chat_save()

    def _store_chat(self, fresh: bool = False) -> None:
        """Записать чат сразу — там, где откладывать нельзя.

        Отложенная запись отменяется: если в ленте были несохранённые строки,
        ``fresh`` принудительно включается, иначе переключение чата сразу после
        сообщения оставило бы старую дату и беседа не поднялась бы в списке.
        """
        pending = bool(getattr(self, "_chat_save_pending", False))
        self._cancel_chat_save()
        self._chat_save_pending = False
        self._write_chat(fresh=fresh or pending)

    def _write_chat(self, fresh: bool = False) -> None:
        """Записать чат на диск.

        По умолчанию флаг снят: открытие, переключение и закрытие чата не должны
        делать беседу «свежей» — дату обновляет только ``_remember``.
        """
        if not self.chat_id or self.project is None or not self.transcript:
            return
        try:
            scrubber = Scrubber(self.vault, literals_from_settings(self.collect_settings()))
            lines = [scrubber(line) for line in self.transcript]
            title = scrubber(self.chat_title) or "Чат"
            provider, messages = self.agent.export_session()
            if messages:
                messages = scrub_outbound(messages, scrubber)
            save_chat(
                self.chat_id,
                title,
                str(self.project),
                lines,
                messages=messages,
                provider=provider,
                fresh=fresh,
            )
        except Exception as exc:
            self.set_status(f"Чат не сохранён: {exc}")

    def _refresh_chat_list(self) -> None:
        if not hasattr(self, "chat_tree"):
            return
        self._chat_list_lock = True
        try:
            self.chat_tree.delete(*self.chat_tree.get_children())
            self._chat_titles = {}
            self._style_chat_groups()
            if self.project is None:
                return
            query = self._chat_search_query()
            if query:
                by_title, by_text = search_chats(str(self.project), query)
                for parent, iid, text, title, is_group in chat_search_rows(by_title, by_text):
                    self._insert_chat_row(parent, iid, text, title, is_group)
            else:
                for key, label, items in group_chats(list_chats(str(self.project))):
                    group_iid = f"{_GROUP_PREFIX}{key}"
                    # Пробелы в начале дают отступ заголовка; беседы идут без отступа
                    self._insert_chat_row("", group_iid, f"{_GROUP_INDENT}{label}", "", True)
                    for item in items:
                        self._insert_chat_row(group_iid, item["id"], item["title"], item["title"], False)
            if self.chat_id and self.chat_tree.exists(self.chat_id):
                self.chat_tree.selection_set(self.chat_id)
                self.chat_tree.focus(self.chat_id)
                self.chat_tree.see(self.chat_id)
        finally:
            self._chat_list_lock = False

    def _insert_chat_row(self, parent: str, iid: str, text: str, title: str, is_group: bool) -> None:
        if is_group:
            self.chat_tree.insert(parent, "end", iid=iid, text=text, open=True, tags=("group",))
            return
        self.chat_tree.insert(parent, "end", iid=iid, text=text)
        # Заголовок запоминаем до перерисовки: в результатах поиска подпись
        # строки содержит фрагмент, а диалогам нужно чистое название.
        self._chat_titles[iid] = title or text

    def _chat_row_title(self, chat_id: str) -> str:
        """Заголовок беседы из последней отрисовки списка (без фрагмента поиска)."""
        titles = getattr(self, "_chat_titles", None) or {}
        if chat_id in titles:
            return titles[chat_id]
        if hasattr(self, "chat_tree") and self.chat_tree.exists(chat_id):
            return str(self.chat_tree.item(chat_id, "text") or "")
        return self.chat_title if chat_id == self.chat_id else ""

    def _chat_search_query(self) -> str:
        return " ".join(str(getattr(self, "_chat_query", "") or "").split())

    def _on_chat_search_changed(self, *_args) -> None:
        """Поле поиска: содержимое обновляем после паузы, очистку — сразу."""
        if getattr(self, "_chat_search_mute", False):
            return
        raw = str(self.chat_search_var.get() or "") if hasattr(self, "chat_search_var") else ""
        if raw == getattr(self, "_chat_query", ""):
            return
        self._chat_query = raw
        if not self._chat_search_query():
            self._cancel_chat_search()
            self._refresh_chat_list()
            return
        self._schedule_chat_search()

    def _schedule_chat_search(self) -> None:
        self._cancel_chat_search()
        try:
            self._chat_search_job = self.after(CHAT_SEARCH_DELAY_MS, self._run_chat_search)
        except Exception:
            # Нет цикла Tk (тесты, ранний старт) — обновляем сразу.
            self._chat_search_job = None
            self._refresh_chat_list()

    def _run_chat_search(self) -> None:
        self._chat_search_job = None
        self._refresh_chat_list()

    def _cancel_chat_search(self) -> None:
        job = getattr(self, "_chat_search_job", None)
        if job is None:
            return
        self._chat_search_job = None
        try:
            self.after_cancel(job)
        except Exception:
            pass

    def _reset_chat_search(self) -> None:
        """Сбросить поиск без перерисовки — список обновляет вызвавший метод."""
        self._cancel_chat_search()
        self._chat_query = ""
        var = getattr(self, "chat_search_var", None)
        if var is None or not str(var.get() or ""):
            return
        self._chat_search_mute = True
        try:
            var.set("")
        finally:
            self._chat_search_mute = False

    def _clear_chat_search(self, _event=None):
        self._reset_chat_search()
        self._refresh_chat_list()
        return "break"

    def _style_chat_groups(self) -> None:
        if not hasattr(self, "chat_tree"):
            return
        self.chat_tree.tag_configure(
            "group",
            font=(self.ui_font, 8, "italic"),
            foreground=_tone(HINT),
        )

    def _on_chat_select(self, _event=None) -> None:
        if self._chat_list_lock:
            return
        selected = self.chat_tree.selection()
        if not selected:
            return
        chat_id = str(selected[0])
        if chat_id.startswith(_GROUP_PREFIX):
            # Заголовок группы: только раскрыть/свернуть, чат не открываем
            self._chat_list_lock = True
            try:
                self.chat_tree.selection_remove(chat_id)
                if self.chat_id and self.chat_tree.exists(self.chat_id):
                    self.chat_tree.selection_set(self.chat_id)
            finally:
                self._chat_list_lock = False
            return
        if chat_id == self.chat_id:
            return
        if self.running:
            self._refresh_chat_list()
            return
        self._open_chat(chat_id)

    def _open_chat(self, chat_id: str) -> None:
        self._store_chat()
        record = load_chat(chat_id)
        if record is None or self.project is None:
            self._refresh_chat_list()
            return
        self.chat_id = record["id"]
        self._remember_last_chat()
        self.chat_title = record["title"]
        self.transcript = list(record["lines"])
        self._forget_retry()
        self.checkpoints.load(self.chat_id, str(self.project))
        self._sync_checkpoint_marks()
        self._show_transcript()
        # Открыли беседу из результатов поиска — показать место находки, а не хвост.
        self.reveal_chat_search(self._chat_search_query())
        from project_agent.tools import normalize_agent_mode

        self.agent._agent_mode = normalize_agent_mode(self.collect_settings().get("agent_mode"))
        restored = False
        messages = record.get("messages") or []
        provider = record.get("provider") or ""
        if messages and provider:
            restored = self.agent.restore_session(provider, messages)
        if not restored:
            self.agent.reset_session(announce=False)
            self.set_status("Чат открыт. Модель начинает заново.")
        else:
            self.set_status("Чат открыт. История модели восстановлена.")
            settings = self.collect_settings()
            if self.agent.provider is not None:
                try:
                    self.agent._publish_context(settings)
                except Exception:
                    self._apply_context(0, self.context_limit, False)
        self._refresh_chat_list()
        self._fit_labels()

    def _restore_last_chat(self) -> None:
        if self.project is None:
            return
        chat_id = self.last_chats.get(folder_key(self.project), "")
        record = load_chat(chat_id) if chat_id else None
        if record is None or folder_key(record["project_dir"]) != folder_key(self.project):
            self._refresh_chat_list()
            return
        self._open_chat(record["id"])

    def _remember_last_chat(self) -> None:
        if self.project is None:
            return
        key = folder_key(self.project)
        value = self.chat_id or ""
        if key in self.last_chats and self.last_chats[key] == value:
            return
        self.last_chats[key] = value
        try:
            save_last_chats(self.last_chats)
        except Exception as exc:
            self.set_status(f"Последний чат не запомнен: {exc}")

    def _prune_last_chats(self) -> None:
        kept: dict[str, str] = {}
        for key, chat_id in self.last_chats.items():
            if not key or not Path(key).is_dir():
                continue
            if chat_id:
                record = load_chat(chat_id)
                if record is None or folder_key(record["project_dir"]) != key:
                    continue
            kept[key] = chat_id
        if kept == self.last_chats:
            return
        self.last_chats = kept
        try:
            save_last_chats(kept)
        except Exception:
            pass

    def _on_chat_f2(self, _event=None) -> str | None:
        if self.running or not hasattr(self, "chat_tree"):
            return None
        selected = self.chat_tree.selection()
        if not selected:
            return None
        chat_id = str(selected[0])
        if chat_id.startswith(_GROUP_PREFIX):
            return None
        self.rename_chat_item(chat_id)
        return "break"

    def _ask_chat_title(self, initial: str) -> str:
        dialog = NameDialog(
            self,
            initial=initial,
            title="Переименовать беседу",
            label="Название беседы",
        )
        self.wait_window(dialog)
        raw = " ".join(str(dialog.result or "").split())
        if not raw:
            return ""
        scrubber = Scrubber(self.vault, literals_from_settings(self.collect_settings()))
        return " ".join(scrubber(raw).split())[:80]

    def rename_current_chat(self) -> None:
        if self.running:
            return
        if self.chat_id:
            self.rename_chat_item(self.chat_id)
            return
        if self.project is None:
            return
        name = self._ask_chat_title(self.chat_title)
        if not name or name == self.chat_title:
            return
        self.chat_title = name
        self._fit_labels()
        self.set_status("Беседа переименована")

    def rename_chat_item(self, chat_id: str) -> None:
        if self.running or not chat_id or str(chat_id).startswith(_GROUP_PREFIX):
            return
        old = self._chat_row_title(chat_id)
        name = self._ask_chat_title(old)
        if not name or name == old:
            return
        if chat_id == self.chat_id and getattr(self, "_chat_save_pending", False):
            self._store_chat()
        try:
            saved_title = rename_chat(chat_id, name)
        except Exception as exc:
            self.write_chat(f"Чат не переименован: {exc}")
            return
        if saved_title is None:
            if chat_id == self.chat_id:
                self.chat_title = name
                self._fit_labels()
                self.set_status("Беседа переименована")
            else:
                self._refresh_chat_list()
                self.set_status("Чат не найден")
            return
        if chat_id == self.chat_id:
            self.chat_title = saved_title
            self._fit_labels()
        self._refresh_chat_list()
        self.set_status("Беседа переименована")

    def delete_chat_item(self, chat_id: str) -> None:
        if self.running or not chat_id:
            return
        title = self._chat_row_title(chat_id) or self.chat_title
        dialog = ConfirmDialog(self, title or "Чат", "Удалить этот чат?")
        self._dialog = dialog
        self.wait_window(dialog)
        self._dialog = None
        if not dialog.result:
            return
        try:
            delete_chat(chat_id)
            delete_checkpoints(chat_id)
        except Exception as exc:
            self.write_chat(f"Чат не удалён: {exc}")
            return
        if chat_id == self.chat_id:
            self.chat_id = None
            self.chat_title = ""
            self.transcript.clear()
            self._forget_retry()
            self.checkpoints.clear()
            self._clear_box(self.chat)
            self.agent.reset_session(announce=False)
        self._remember_last_chat()
        self._refresh_chat_list()
        self._fit_labels()
        self.set_status("Чат удалён")