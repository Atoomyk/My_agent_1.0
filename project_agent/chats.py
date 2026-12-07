from __future__ import annotations

import copy
import json
import os
import re
import uuid
from datetime import date, datetime
from pathlib import Path

from project_agent.config import config_dir

_ID = re.compile(r"[0-9a-f]{32}")
# Версия формата файла чата. 0 — файл без поля ``version`` (сохранён до появления версии).
CHAT_VERSION = 1
# Метаданные пишутся в начало файла, поэтому список бесед читает только префикс
# и не разбирает lines/messages целиком.
META_HEAD_CHARS = 8_192
_META_VERSION = re.compile(r'"version"\s*:\s*(\d{1,9})')
_META_EMPTY_LINES = re.compile(r'"lines"\s*:\s*\[\s*\]')
_META_FIELDS = (
    ("id", re.compile(r'"id"\s*:\s*"([0-9a-f]{32})"')),
    ("title", re.compile(r'"title"\s*:\s*"((?:[^"\\]|\\.)*)"')),
    ("project_dir", re.compile(r'"project_dir"\s*:\s*"((?:[^"\\]|\\.)*)"')),
    ("updated", re.compile(r'"updated"\s*:\s*"((?:[^"\\]|\\.)*)"')),
)
MAX_LINES = 400
MAX_LINE = 8_000
MAX_MESSAGES = 200
MAX_MESSAGE_CHARS = 200_000
MAX_CHAT_JSON_CHARS = 4_000_000
IMAGE_NOTE = "[изображение опущено при сохранении чата]"
PROVIDERS = frozenset({"openai", "anthropic", "openai_responses"})
CHAT_GROUP_LABELS = {"today": "Сегодня", "yesterday": "Вчера", "earlier": "Ранее"}


def chats_dir() -> Path:
    return config_dir() / "chats"


def new_chat_id() -> str:
    return uuid.uuid4().hex


def chat_path(chat_id: str) -> Path:
    if not _ID.fullmatch(chat_id or ""):
        raise ValueError("некорректный идентификатор чата")
    return chats_dir() / f"{chat_id}.json"


def _norm(path: str) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    return os.path.normcase(str(Path(text).expanduser().resolve(strict=False)))


def _clean_title(raw) -> str:
    return " ".join(str(raw or "").split())[:80] or "Чат"


def chat_version(data) -> int:
    """Версия формата записи. Файлы без поля считаем нулевой версией."""
    if not isinstance(data, dict):
        return 0
    try:
        value = int(data.get("version", 0))
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _migrate_0_to_1(data: dict) -> dict:
    # Версия 1 отличается от 0 только явным полем version: набор полей тот же,
    # чистку и обрезку по-прежнему делает _record. Шаг нужен как место для
    # будущих переносов (отдельные файлы ленты и истории модели).
    data["version"] = 1
    return data


_MIGRATIONS = {0: _migrate_0_to_1}


def migrate(data):
    """Привести запись чата к ``CHAT_VERSION``. None — формат новее, чем мы умеем читать."""
    if not isinstance(data, dict):
        return None
    version = chat_version(data)
    if version > CHAT_VERSION:
        return None
    while version < CHAT_VERSION:
        step = _MIGRATIONS.get(version)
        if step is None:
            return None
        data = step(data)
        version += 1
    return data


def _clean_lines(raw) -> list[str]:
    if not isinstance(raw, list):
        return []
    lines = []
    # Храним последние строки: хвост беседы нужнее её начала, иначе свежая часть
    # разговора теряется при перезагрузке, а память и файл расходятся.
    for item in raw[-MAX_LINES:]:
        if not isinstance(item, str):
            continue
        text = item.replace("\x00", "").rstrip()
        if text:
            lines.append(text[:MAX_LINE])
    return lines


def _provider(raw) -> str:
    value = str(raw or "").strip().lower()
    return value if value in PROVIDERS else ""


def _clip_str(text: str) -> str:
    text = text.replace("\x00", "")
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[: MAX_MESSAGE_CHARS - 1] + "…"


def _looks_like_data_url(text: str) -> bool:
    value = text.strip().lower()
    return value.startswith("data:image/") and ";base64," in value


def _strip_image_part(part: dict) -> dict | None:
    part_type = str(part.get("type") or "")
    if part_type in ("image_url", "image", "input_image"):
        return {"type": "text", "text": IMAGE_NOTE}
    if part_type == "image_url" or "image_url" in part:
        return {"type": "text", "text": IMAGE_NOTE}
    source = part.get("source")
    if isinstance(source, dict) and (source.get("data") or source.get("type") == "base64"):
        return {"type": "text", "text": IMAGE_NOTE}
    return part


def _clean_part(part):
    if isinstance(part, str):
        return _clip_str(part)
    if not isinstance(part, dict):
        return None
    item = copy.deepcopy(part)
    cleaned = _strip_image_part(item)
    if cleaned is not item:
        return cleaned
    if isinstance(item.get("text"), str):
        item["text"] = _clip_str(item["text"])
    content = item.get("content")
    if isinstance(content, str):
        if _looks_like_data_url(content):
            item["content"] = IMAGE_NOTE
        else:
            item["content"] = _clip_str(content)
    elif isinstance(content, list):
        nested = []
        for sub in content:
            cleaned_sub = _clean_part(sub)
            if cleaned_sub is not None:
                nested.append(cleaned_sub)
        item["content"] = nested
    image_url = item.get("image_url")
    if isinstance(image_url, dict) and isinstance(image_url.get("url"), str):
        if _looks_like_data_url(image_url["url"]):
            return {"type": "text", "text": IMAGE_NOTE}
    return item


def _clean_message(message) -> dict | None:
    if not isinstance(message, dict):
        return None
    role = str(message.get("role") or "").strip()
    if role not in ("user", "assistant", "tool", "system"):
        return None
    item: dict = {"role": role}
    if "name" in message and message["name"] is not None:
        item["name"] = str(message.get("name") or "")[:200]
    if "tool_call_id" in message and message["tool_call_id"] is not None:
        item["tool_call_id"] = str(message.get("tool_call_id") or "")[:200]
    content = message.get("content")
    if isinstance(content, str):
        item["content"] = IMAGE_NOTE if _looks_like_data_url(content) else _clip_str(content)
    elif isinstance(content, list):
        parts = []
        for part in content:
            cleaned = _clean_part(part)
            if cleaned is not None:
                parts.append(cleaned)
        item["content"] = parts
    elif content is None:
        item["content"] = ""
    else:
        item["content"] = _clip_str(str(content))
    tool_calls = message.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        cleaned_calls = []
        for call in tool_calls[:40]:
            if not isinstance(call, dict):
                continue
            entry = {
                "id": str(call.get("id") or "")[:200],
                "type": str(call.get("type") or "function")[:40],
            }
            function = call.get("function")
            if isinstance(function, dict):
                arguments = function.get("arguments")
                if isinstance(arguments, str):
                    arguments = _clip_str(arguments)
                elif arguments is not None:
                    try:
                        arguments = _clip_str(json.dumps(arguments, ensure_ascii=False))
                    except (TypeError, ValueError):
                        arguments = "{}"
                else:
                    arguments = "{}"
                entry["function"] = {
                    "name": str(function.get("name") or "")[:120],
                    "arguments": arguments,
                }
            cleaned_calls.append(entry)
        if cleaned_calls:
            item["tool_calls"] = cleaned_calls
    reasoning = message.get("reasoning_content")
    if not isinstance(reasoning, str) or not reasoning:
        reasoning = message.get("reasoning")
    if isinstance(reasoning, str) and reasoning.strip():
        item["reasoning_content"] = _clip_str(reasoning)
    # reasoning_encrypted / reasoning_id намеренно не сохраняем: это большой base64-блоб,
    # и после перезапуска продолжение рассуждений всё равно не нужно.
    return item


def sanitize_messages(raw) -> list[dict]:
    if not isinstance(raw, list):
        return []
    cleaned = []
    for item in raw[-MAX_MESSAGES:]:
        message = _clean_message(item)
        if message is not None:
            cleaned.append(message)
    while cleaned and len(json.dumps(cleaned, ensure_ascii=False)) > MAX_CHAT_JSON_CHARS:
        cleaned = cleaned[max(1, len(cleaned) // 4) :]
    return cleaned


def _record(data) -> dict | None:
    data = migrate(data)
    if data is None:
        return None
    chat_id = str(data.get("id") or "")
    if not _ID.fullmatch(chat_id):
        return None
    title = _clean_title(data.get("title"))
    project_dir = str(data.get("project_dir") or "")
    updated = str(data.get("updated") or "")
    lines = _clean_lines(data.get("lines"))
    if not project_dir or not lines:
        return None
    messages = sanitize_messages(data.get("messages"))
    provider = _provider(data.get("provider"))
    if not messages or not provider:
        messages = []
        provider = ""
    # version идёт первым: список чатов читает только начало файла.
    return {
        "version": CHAT_VERSION,
        "id": chat_id,
        "title": title,
        "project_dir": project_dir,
        "updated": updated,
        "lines": lines,
        "messages": messages,
        "provider": provider,
    }


def _read_record(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return _record(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError):
        return None


def _read_meta(path: Path) -> dict | None:
    """Метаданные из начала файла — без разбора lines и messages.

    None означает «читай файл целиком»: старый/нестандартный порядок полей,
    битый JSON, пустая лента. Полный разбор остаётся источником истины.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            head = handle.read(META_HEAD_CHARS)
    except OSError:
        return None
    if not head:
        return None
    found_version = _META_VERSION.search(head)
    if found_version is not None and int(found_version.group(1)) > CHAT_VERSION:
        return None
    if _META_EMPTY_LINES.search(head):
        # _record такую запись отбрасывает — ведём себя так же.
        return None
    meta: dict[str, str] = {}
    previous = -1
    for key, pattern in _META_FIELDS:
        match = pattern.search(head)
        if match is None or match.start() <= previous:
            return None
        previous = match.start()
        if key == "id":
            meta[key] = match.group(1)
            continue
        try:
            meta[key] = json.loads(f'"{match.group(1)}"')
        except json.JSONDecodeError:
            return None
    return meta


def save_chat(
    chat_id: str,
    title: str,
    project_dir: str,
    lines: list[str],
    messages: list | None = None,
    provider: str = "",
    fresh: bool = True,
) -> None:
    """Сохранить чат.

    Флаг включён — в беседе появилось новое содержимое, дата меняется.
    Флаг снят — пересохранение без новых сообщений (открытие, переключение,
    закрытие окна): дата берётся из файла. Иначе беседа поднимается наверх списка,
    хотя пользователь ничего в неё не писал.
    """
    record = _record(
        {
            "id": chat_id,
            "title": title,
            "project_dir": project_dir,
            "updated": datetime.now().isoformat(timespec="seconds"),
            "lines": lines,
            "messages": messages or [],
            "provider": provider,
        }
    )
    if record is None:
        raise ValueError("чат не сохранён")
    folder = chats_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = chat_path(record["id"])
    if not fresh:
        # Дату меняет только новое содержимое, а не сам факт сохранения.
        previous = _read_record(path)
        if previous is not None and previous["updated"]:
            record["updated"] = previous["updated"]
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def load_chat(chat_id: str) -> dict | None:
    path = chat_path(chat_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    record = _record(data)
    if record is None or record["id"] != chat_id:
        return None
    return record


def list_chats(project_dir: str) -> list[dict]:
    folder = chats_dir()
    if not folder.is_dir():
        return []
    target = _norm(project_dir)
    found = []
    for path in folder.glob("*.json"):
        if path.suffix != ".json" or path.name.endswith(".tmp"):
            continue
        meta = _read_meta(path)
        if meta is not None and meta["id"] == path.stem:
            if _norm(meta["project_dir"]) == target:
                found.append(
                    {
                        "id": meta["id"],
                        "title": _clean_title(meta["title"]),
                        "updated": meta["updated"],
                    }
                )
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        record = _record(data)
        if record is None or _norm(record["project_dir"]) != target:
            continue
        found.append({"id": record["id"], "title": record["title"], "updated": record["updated"]})
    found.sort(key=lambda item: item["updated"], reverse=True)
    return found


def chat_group(updated: str, today: date) -> str:
    try:
        day = datetime.fromisoformat(updated).date()
    except (TypeError, ValueError):
        return "earlier"
    delta = (today - day).days
    if delta <= 0:
        return "today"
    if delta == 1:
        return "yesterday"
    return "earlier"


def group_chats(items: list[dict], today: date | None = None) -> list[tuple[str, str, list[dict]]]:
    """Группы по дате изменения: (ключ, подпись, чаты). Пустые группы пропускаются."""
    today = today or date.today()
    buckets: dict[str, list[dict]] = {key: [] for key in CHAT_GROUP_LABELS}
    for item in items:
        buckets[chat_group(item.get("updated", ""), today)].append(item)
    return [(key, CHAT_GROUP_LABELS[key], buckets[key]) for key in CHAT_GROUP_LABELS if buckets[key]]


def rename_chat(chat_id: str, title: str) -> str | None:
    """Переименовать сохранённый чат, не меняя дату ``updated`` и историю."""
    record = load_chat(chat_id)
    if record is None:
        return None
    cleaned = _clean_title(title)
    save_chat(
        record["id"],
        cleaned,
        record["project_dir"],
        record["lines"],
        messages=record["messages"],
        provider=record["provider"],
        fresh=False,
    )
    return cleaned


def delete_chat(chat_id: str) -> None:
    path = chat_path(chat_id)
    if path.is_file():
        path.unlink()


# --- Поиск по беседам -------------------------------------------------------
# Текст ленты кэшируется по (mtime, size): при вводе запроса буква за буквой
# один и тот же файл иначе разбирался бы на каждый символ, а json.loads файла
# до 4 МБ — самая дорогая часть поиска.
SEARCH_LIMIT = 60
# Сколько символов ленты брать в кэш одного чата и во весь кэш целиком.
SEARCH_TEXT_CHARS = 2_000_000
SEARCH_CACHE_CHARS = 8_000_000
SEARCH_BEFORE = 30
SEARCH_AFTER = 40
# Что может стоять между словами запроса в ленте: пробелы и markdown-разметка.
SEARCH_GAP = r"[\s*_`~#>|-]+"
_SEARCH_CACHE: dict[str, tuple[float, int, str]] = {}


def _search_pattern(query: str):
    """Шаблон по словам запроса: между словами пробелы или markdown-разметка.

    Лента хранит текст как есть, поэтому внутри фразы может стоять ``**``,
    обратная кавычка или ``#``: без этого класс-разделителя запрос «Версия 3.1.0
    теперь» не находил строку ``**Версия 3.1.0** теперь ...``. Разделитель стоит
    между словами, поэтому начало и конец совпадения по-прежнему указывают
    на текст, а не на служебные символы.
    """
    words = [word for word in str(query or "").split() if word]
    if not words:
        return None
    return re.compile(SEARCH_GAP.join(re.escape(word) for word in words), re.IGNORECASE)


def _cache_search_text(key: str, mtime: float, size: int, text: str) -> None:
    total = len(text) + sum(len(item[2]) for item in _SEARCH_CACHE.values())
    while _SEARCH_CACHE and total > SEARCH_CACHE_CHARS:
        total -= len(_SEARCH_CACHE.pop(next(iter(_SEARCH_CACHE)))[2])
    _SEARCH_CACHE[key] = (mtime, size, text)


def chat_search_text(chat_id: str) -> str:
    """Текст ленты беседы для поиска — только `lines`, без ключей JSON и `messages`."""
    path = chat_path(chat_id)
    try:
        stat = path.stat()
    except OSError:
        return ""
    cached = _SEARCH_CACHE.get(str(path))
    if cached is not None and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return ""
    lines = _clean_lines(data.get("lines") if isinstance(data, dict) else None)
    text = "\n".join(lines)[:SEARCH_TEXT_CHARS]
    _cache_search_text(str(path), stat.st_mtime, stat.st_size, text)
    return text


def search_snippet(text: str, pattern) -> str:
    """Фрагмент вокруг первого совпадения: до 30 символов слева и 40 справа.

    Окно ограничено строкой ленты, в которой нашлась фраза: из склеенного
    текста в него попадали метка времени (она дописывается отдельной строкой)
    и начало соседнего сообщения — находка выглядела мусорно. Фразу, которая
    сама занимает несколько строк, окно не обрезает.
    """
    match = pattern.search(text)
    if match is None:
        return ""
    head = text.rfind("\n", 0, match.start()) + 1
    tail = text.find("\n", match.end())
    if tail < 0:
        tail = len(text)
    start = max(head, match.start() - SEARCH_BEFORE)
    end = min(tail, match.end() + SEARCH_AFTER)
    piece = " ".join(text[start:end].split())
    if not piece:
        return ""
    return f"{'…' if start > head else ''}{piece}{'…' if end < tail else ''}"


def search_chats(project_dir: str, query: str, limit: int = SEARCH_LIMIT) -> tuple[list[dict], list[dict]]:
    """Найти беседы проекта по названию и по строкам ленты.

    Первый список — совпадения в названиях (их хватает префикса файла), второй —
    совпадения в ленте, у каждого в поле ``snippet`` фрагмент вокруг находки.
    Беседа с совпавшим названием во второй список не попадает: иначе она стоит
    в списке дважды и непонятно, зачем.
    """
    pattern = _search_pattern(query)
    if pattern is None:
        return [], []
    by_title: list[dict] = []
    by_text: list[dict] = []
    for item in list_chats(project_dir):
        if pattern.search(item["title"]):
            by_title.append(dict(item))
            continue
        if len(by_text) >= limit:
            # Лимит набран: файлы дальше не читаем, но названия ещё проверяем.
            continue
        snippet = search_snippet(chat_search_text(item["id"]), pattern)
        if not snippet:
            continue
        found = dict(item)
        found["snippet"] = snippet
        by_text.append(found)
    return by_title[:limit], by_text
