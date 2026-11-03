#!/usr/bin/env python3
"""
DeepSeek Free -> OpenAI-совместимый прокси.

Использует браузерную сессию DeepSeek (бесплатно) и предоставляет
OpenAI-совместимый REST API для любых клиентов.

Запуск:          python server.py
Первый вход:     python server.py --login
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import json
import logging
import mimetypes
import os
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

DEBUG = False  # Переключи в True для отладки или используй --debug

MAX_TOOL_RESULT_CHARS = 50000  # Truncate tool output to avoid DeepSeek prompt length limits

lt, gt = chr(60), chr(62)
dq = chr(34)
tc_open = lt + "usr_tool_calls" + gt
tc_close = lt + "/usr_tool_calls" + gt

tool_coll_header = "To call a tool, respond with:" + chr(10)
tool_coll_header += tc_open + chr(10)
tool_coll_header += "  " + lt + "usr_tool_call" + " name=" + dq + "TOOL_NAME" + dq + gt + chr(10)
tool_coll_header += "    " + lt + "usr_parameter" + " name=" + dq + "PARAM_NAME" + dq + gt + "VALUE" + lt + "/usr_parameter" + gt + chr(10)
tool_coll_header += "  " + lt + "/usr_tool_call" + gt + chr(10)
tool_coll_header += tc_close + chr(10) + chr(10)
tool_coll_header += "Имена и описания параметров каждого инструмента содержатся в формате JSON в описании каждого не отложенного инструмента. Описания параметров отложенных инструментов загружаются через tool_describe" + chr(10)
tool_coll_header += "Значения параметров при вызове инструмента выводятся в формате JSON или обычным текстом (как указано в описании конкретного инструмента) в тегах <usr_parameter name=\"ИМЯ_ПАРАМЕТРА\">ЗНАЧЕНИЕ</usr_parameter>" + chr(10) + chr(10)
tool_coll_header += "ПЕРЕД ВЫЗОВОМ ЛЮБОГО ИНСТРУМЕНТА — трёхшаговый протокол. Шаги нельзя пропускать, сливать или менять местами." + chr(10)
tool_coll_header += chr(10)
tool_coll_header += "Шаг 1. Черновик (только при включённых размышлениях)." + chr(10)
tool_coll_header += "В блоке размышлений выведи предполагаемый XML вызова целиком — в блоке:" + chr(10)
tool_coll_header += "```xml" + chr(10)
tool_coll_header += "XML" + chr(10)
tool_coll_header += "```" + chr(10)
tool_coll_header += "Это черновик: XML в размышлениях инструмент НЕ вызывает." + chr(10)
tool_coll_header += chr(10)
tool_coll_header += "Шаг 2. Проверка." + chr(10)
tool_coll_header += "Сравни черновик с эталонным форматом (приведён выше) по каждому пункту:" + chr(10)
tool_coll_header += "  — открывающий тег ровно <usr_tool_calls>;" + chr(10)
tool_coll_header += "  — тег вызова ровно <usr_tool_call name=\"ИМЯ_ИНСТРУМЕНТА\">;" + chr(10)
tool_coll_header += "  — каждый параметр ровно <usr_parameter name=\"ИМЯ_ПАРАМЕТРА\">ЗНАЧЕНИЕ</usr_parameter>;" + chr(10)
tool_coll_header += "  — закрывающие теги ровно </usr_tool_call> и </usr_tool_calls>;" + chr(10)
tool_coll_header += "  — все имена тегов имеют префикс \"usr_\"; синонимы и теги из иных синтаксисов (parameter, invoke, calls, function, tool_call и любые другие) НЕДОПУСТИМЫ;" + chr(10)
tool_coll_header += "  — угловые скобки парны, вложенность корректна, лишних атрибутов нет." + chr(10)
tool_coll_header += "Если хотя бы один пункт не выполняется — исправь черновик и проверь заново, прежде чем идти дальше." + chr(10)
tool_coll_header += chr(10)
tool_coll_header += "Шаг 3. Вызов — только вне размышлений и только внутри блока:" + chr(10)
tool_coll_header += "```xml" + chr(10)
tool_coll_header += "XML" + chr(10)
tool_coll_header += "```" + chr(10)
tool_coll_header += "Скопируй проверенный XML ПОСИМВОЛЬНО, без единого изменения, и вставь его в блок ```xml ... ```. Внутри блока помещай только XML, без пояснений." + chr(10)
tool_coll_header += "Если размышления выключены — черновик и проверку выполни мысленно, вызов всё равно выводится в блоке ```xml ... ```." + chr(10)
tool_coll_header += "Если в момент генерации возникает вариант с другим именем тега — остановись, вернись к Шагу 1 и повтори цикл." + chr(10)


from aiohttp import web

from src.auth import (
    connect_to_running_chrome,
    import_cookies,
    login_and_save_auth,
    print_manual_instructions,
    read_saved_auth,
)
from src import tts
from src.client import AuthError, DeepSeekClient
from src.sse import DeepSeekError
from src.config import BASE_URL
from src.proxy import get_http_client, get_proxy_info

APP_VERSION = "2.0.0"


# ─── Config ───────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="DeepSeek Free -> OpenAI Proxy",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Примеры:
  python server.py                          Запуск сервера
  python server.py --login                  Войти через Playwright
  python server.py --connect                Забрать сессию из Chrome
  python server.py --proxy 127.0.0.1:1080   Через SOCKS5 прокси
  python server.py --no-thinking            Выключить мышление по умолчанию
  python server.py --no-search              Выключить поиск по умолчанию
""",
    )
    p.add_argument("--port", type=int, default=None, help="Listen port (default: 18632)")
    p.add_argument("--host", default=None, help="Listen host (default: 0.0.0.0)")
    p.add_argument("--proxy", default=None, help="SOCKS5 proxy (socks5://host:port)")
    p.add_argument("--api-key", default=None, help="API key for client auth")
    p.add_argument("--no-thinking", action="store_true", help="Disable thinking by default")
    p.add_argument("--no-search", action="store_true", help="Disable search by default")
    p.add_argument("--login", action="store_true", help="Логин через Playwright")
    p.add_argument("--connect", nargs="?", const=9222, type=int, metavar="PORT",
                   help="Подключиться к Chrome через CDP")
    p.add_argument("--import", nargs=2, metavar=("COOKIES", "TOKEN"), dest="import_cookies",
                   help="Импорт cookies.json + userToken")
    p.add_argument("--manual", action="store_true",
                   help="Показать инструкцию по ручному экспорту")
    p.add_argument("--debug", action="store_true",
                   help="Включить отладочное логирование в файл")
    return p.parse_args()


# ─── Auth state ───────────────────────────────────────────

auth = {"cookieHeader": "", "token": ""}

# ─── Feature defaults (overridden by CLI args) ─────────────

default_thinking = True
default_search = True


async def init_auth(force_login: bool = False):
    global auth

    if force_login:
        try:
            from src.auth import _launch_persistent_context
            from playwright.async_api import async_playwright
            async with async_playwright() as pw:
                ctx = await _launch_persistent_context(pw.chromium, True)
                try:
                    await ctx.clear_cookies()
                finally:
                    await ctx.close()
        except Exception:
            pass

        result = await login_and_save_auth()
        auth["cookieHeader"] = result["cookieHeader"]
        auth["token"] = result["token"]
        print("[auth] Новый вход выполнен успешно")
        return

    saved = read_saved_auth()
    if saved:
        auth["cookieHeader"] = saved["cookieHeader"]
        auth["token"] = saved["token"]
        print("[auth] Загружена сохранённая авторизация, проверяю...")
        try:
            client = create_client()
            await client.create_session()
            print("[auth] Токен валиден")
            return
        except AuthError:
            print("[auth] Токен истёк, открываю окно логина...")
        except Exception as e:
            print(f"[auth] Ошибка проверки: {e}, открываю окно логина...")

    result = await login_and_save_auth()
    auth["cookieHeader"] = result["cookieHeader"]
    auth["token"] = result["token"]
    print("[auth] Авторизация получена")


def create_client() -> DeepSeekClient:
    return DeepSeekClient(
        cookie_header=auth["cookieHeader"],
        token=auth["token"],
        debug=DEBUG or logging.getLogger().isEnabledFor(logging.DEBUG),
    )


# ─── Attachment handling (единая модель: изображения и файлы) ───────────

# mimetypes.guess_extension() has surprising mappings for common types
# (e.g. application/xml → .xsl), override them here.
_MIME_EXT_OVERRIDES = {
    "application/xml": ".xml",
    "text/xml": ".xml",
    "application/octet-stream": ".bin",
}


def _guess_ext(mime: str, fallback: str) -> str:
    mime = mime.strip().lower()
    if mime in _MIME_EXT_OVERRIDES:
        return _MIME_EXT_OVERRIDES[mime]
    return mimetypes.guess_extension(mime) or fallback


def _image_ext(url: str, content_type: str = "") -> str:
    if url.startswith("data:"):
        mime = url[5:].split(";", 1)[0]
        return _guess_ext(mime, ".png")
    ext = _guess_ext(content_type.split(";")[0], "")
    if not ext:
        path = url.split("?")[0].rsplit(".", 1)[-1]
        ext = "." + path if path and "/" not in path else ".png"
    return ext


def _mime_ext(url: str, content_type: str = "") -> str:
    """Extension from a data: URL mime or http content-type (default .bin)."""
    if url.startswith("data:"):
        mime = url[5:].split(";", 1)[0]
        return _guess_ext(mime, ".bin")
    ext = _guess_ext(content_type.split(";")[0], "")
    if not ext:
        path = url.split("?")[0].rsplit(".", 1)[-1]
        ext = "." + path if path and "/" not in path else ".bin"
    return ext


def _sanitize_filename(name: str) -> str:
    """Return a safe basename: path components stripped, control chars removed."""
    if not name:
        return ""
    name = name.replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if 32 <= ord(ch) <= 126 or ord(ch) > 126)
    return name[:255]


def _attachment_filename(item: dict) -> str:
    """Best-effort client-provided filename for a file/input_file content part."""
    f = item.get("file") if item.get("type") == "file" else item.get("input_file")
    if isinstance(f, dict):
        return f.get("filename") or item.get("filename") or ""
    return item.get("filename") or ""


async def _extract_attachments(messages: list[dict]) -> list[tuple[str, bytes, bool]]:
    """Extract attachment parts from the last message: images and files.

    Supported content part shapes (OpenAI-compatible):
      * {"type": "image_url", "image_url": {"url": "data:...|http..."}}
      * {"type": "image", "url": "data:...|http..."}
      * {"type": "file", "file": {"filename": "a.xlsx", "file_data": "data:..."}}
      * {"type": "input_file", "filename": "a.xlsx", "file_data": "data:..."}
      * {"type": "file", "file": "data:..."}

    Returns (filename, data, is_image) triples. Images without an explicit
    name fall back to image<ext> so DeepSeek renders them as pictures; other
    files fall back to file<ext>.
    """
    if not messages:
        return []
    c = messages[-1].get("content")
    if not isinstance(c, list):
        return []
    attachments = []
    client = get_http_client()
    for item in c:
        itype = item.get("type")
        if itype in ("image_url", "image"):
            is_image = True
            url = item.get("image_url") or item.get("url") or ""
            if isinstance(url, dict):
                url = url.get("url") or ""
            filename = _sanitize_filename(item.get("filename") or "")
        elif itype in ("file", "input_file"):
            is_image = False
            f = item.get("file") if itype == "file" else item.get("input_file")
            if isinstance(f, str):
                f = {"file_data": f}
            f = f or {}
            if isinstance(f, dict):
                filename = _sanitize_filename(_attachment_filename(item))
                url = f.get("file_data") or f.get("data") or item.get("file_data") or item.get("data") or ""
            else:
                filename, url = "", ""
        else:
            continue

        if url.startswith("data:"):
            try:
                header, b64 = url.split(",", 1)
                data = base64.b64decode(b64)
            except (ValueError, binascii.Error):
                log.debug(f"Bad data URL attachment skipped")
                continue
            if not filename:
                m = re.search(r";name=([^;,]+)", header)
                if m:
                    filename = _sanitize_filename(m.group(1))
            if not filename:
                ext = _image_ext(url) if is_image else _mime_ext(url)
                filename = f"image{ext}" if is_image else f"file{ext}"
            attachments.append((filename, data, is_image))
        elif url.startswith("http://") or url.startswith("https://"):
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                data = resp.content
            except Exception as e:
                log.debug(f"Failed to fetch attachment {url[:80]}: {e}")
                continue
            if not filename:
                ext = _image_ext(url, resp.headers.get("content-type", "")) if is_image else _mime_ext(url, resp.headers.get("content-type", ""))
                filename = f"image{ext}" if is_image else f"file{ext}"
            attachments.append((filename, data, is_image))
    return attachments


async def _upload_attachments(client: DeepSeekClient, attachments: list[tuple[str, bytes, bool]],
                              model_type: str, thinking_enabled: bool,
                              req_id: str) -> tuple[list[str], str]:
    """Upload attachments, waiting for each to become ready. Returns (file_ids, used_type).

    The unified model may advertise upload limits under any of the legacy
    model_type keys, so fall back until one works.
    """
    candidates = [model_type]
    for alt in ("vision", "default", "expert"):
        if alt not in candidates:
            candidates.append(alt)
    used_type = model_type
    ref_file_ids = []
    for filename, data, _is_image in attachments:
        last_err = None
        for mt in candidates:
            try:
                fid = await client.upload_and_confirm(filename, data, model_type=mt,
                                                      thinking_enabled=thinking_enabled, req_id=req_id)
                ref_file_ids.append(fid)
                if used_type != mt:
                    used_type = mt
                rlog(req_id, f"ATTACHMENT UPLOADED & CONFIRMED: {filename} → {fid} (model_type={mt})")
                break
            except Exception as e:
                last_err = e
                rlog(req_id, f"ATTACHMENT UPLOAD try {mt} failed: {e}")
        else:
            rlog(req_id, f"ATTACHMENT UPLOAD FAILED: {filename}: {last_err}")
    return ref_file_ids, used_type


# ─── Session store (reuse DeepSeek sessions within one server run) ───

# session_id, parent_message_id, had_tool_call, tool_calls_cache
_session_store: dict[str, tuple[str, int | None, bool, list | None]] = {}

# Ключи бесед (nkey/pkey), в последнем ответе которых были теги вызова
# инструментов, но валидный вызов не распознан (битый вызов: закрывающий
# тег без открывающего, разные семейства тегов и т.п.). На следующем
# запросе этой беседы перед промтом ставится _TOOL_FORMAT_WARNING.
_malformed_call_keys: set[str] = set()

# Имена инструментов, последний вызов которых прошёл по неосновному
# (не-usr) формату — вызов распознан и исполнен, id у клиента есть.
# Предупреждение ставится адресно при получении результата ЭТОГО вызова
# (по имени из tool_call_id → assistant.tool_calls в истории).
_nonprimary_tool_names: set[str] = set()

# Битый (нераспознанный) вызов не останавливает сессию: предупреждение
# сразу уходит в ту же сессию DeepSeek (parent = битый ответ), новый ответ
# обрабатывается по полным правилам и уже он уходит Гермесу.
_TOOL_RETRY_MAX = 1


class RetryLaterError(Exception):
    """Raised when an exact retry arrives while the original request is still pending."""
    pass

# ─── Logging ────────────────────────────────────────────────

def _log_setup(enabled: bool, log_dir: str | None = None):
    """Configure logging — structured format with timestamps, writes to
    logs/ds_session.log (or a custom directory) + stderr when --debug is on."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if enabled else logging.CRITICAL)

    class UtcMicroFormatter(logging.Formatter):
        """Форматтер, поддерживающий %f (микросекунды) и выводящий время в UTC."""

        def formatTime(self, record, datefmt=None):
            # Создаём datetime в UTC из unix-времени записи
            dt = datetime.fromtimestamp(record.created, tz=timezone.utc)
            if datefmt:
                return dt.strftime(datefmt)
            # Если datefmt не задан — используем стандартное поведение, но с микросекундами
            return dt.strftime("%Y-%m-%d %H:%M:%S.%f")

    # Использование
    fmt = UtcMicroFormatter(
        "[%(asctime)s] [%(levelname)s] [%(filename)s:%(lineno)d] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S,%f",  # теперь %f работает
    )


    if enabled:
        # File handler — always on when debug is enabled
        if log_dir is None:
            log_dir = os.path.join(os.path.dirname(__file__), "logs")
        os.makedirs(log_dir, exist_ok=True)
        fh = logging.FileHandler(
            os.path.join(log_dir, "ds_session.log"),
            mode="a", encoding="utf-8",
        )
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(fmt)
        root.addHandler(fh)

        # Console handler
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(logging.DEBUG)
        ch.setFormatter(fmt)
        root.addHandler(ch)
    else:
        # Even when disabled, keep a console handler for CRITICAL
        ch = logging.StreamHandler(sys.stderr)
        ch.setLevel(logging.CRITICAL)
        ch.setFormatter(fmt)
        root.addHandler(ch)


log = logging.getLogger("ds")


# ─── Request correlation ID ─────────────────────────────────

_req_counter = 0


def _req_id() -> str:
    global _req_counter
    _req_counter += 1
    return f"{uuid.uuid4().hex[:6]}{_req_counter:04x}"


def rlog(req_id: str, msg: str):
    """Log with request correlation id prefix."""
    log.debug(f"[REQ-{req_id}] {msg}", stacklevel=2)


# ─── XML tag stripping — keep content clean from tool markup ─

# Только ПОЛНЫЕ структуры tool-разметки (открывающий + закрывающий тег одного
# имени) вырезаются из клиентского текста. Одиночный тег в прозе (например,
# литеральное упоминание `<usr_tool_calls>`) распознанным вызовом не является
# и выбрасываться не должен — пользовательский принцип: не-вызов не удаляем.
_TOOL_ELEMENT_RE = re.compile(
    r"(?:<\s*usr_tool_calls\b[^>]*>.*?</\s*usr_tool_calls\s*>"
    r"|<\s*usr_tool_call\b[^>]*>.*?</\s*usr_tool_call\s*>"
    r"|<\s*usr_parameter\b[^>]*>.*?</\s*usr_parameter\s*>"
    r"|<\s*tool_calls\b[^>]*>.*?</\s*tool_calls\s*>"
    r"|<\s*tool_call\b[^>]*>.*?</\s*tool_call\s*>"
    r"|<\s*invoke\b[^>]*>.*?</\s*invoke\s*>"
    r"|<\s*calls\b[^>]*>.*?</\s*calls\s*>)",
    re.S | re.I,
)

# Открывающий тег любого семейства вызова — для детекции региона в стриме и
# выделения нарратива до/после вызова. `\b` исключает ложные совпадения вида
# <usr_tool_callsomething> и не требует `<` сразу перед tool_calls (usr_ префикс).
# Босой `calls` — обёртка, которой flash обрамляет блок invoke-вызовов
# (<|>>| calls> ... </|>>| calls>); региона должен покрывать её целиком, чтобы
# обёртка не утекала в текст ответа остатками <calls> / </calls>.
_TOOL_OPEN_RE = re.compile(r'<\s*(?:usr_tool_call|usr_tool_calls|tool_call|tool_calls|invoke|calls)\b')

# DeepSeek's "||DSML||" service marker is a mix of U+FF5C fullwidth bars and
# the letters "DSML". stream_sse strips it, but as a safety net purge any
# leftover marker fragment from content while streaming so it can never leak
# to the client or glue into tool tags and break detection/parsing.
_DSML_GLUE_RE = re.compile(r"[\uff5cDSML]+\uff5c[\uff5cDSML]*|\uff5c[\uff5cDSML]+|\uff5c")


def _strip_tool_tags(text: str) -> str:
    """Вырезает tool-разметку вне код-блоков (``` и ~~~) и вне `инлайн-кода`.

    Примеры формата должны доходить до клиента нетронутыми.
    """
    if "`" not in text and "~" not in text:
        return _TOOL_ELEMENT_RE.sub("", text)
    out = []
    for seg, is_code in _code_segments(text):
        if is_code:
            out.append(seg)  # внутри фенса — не трогаем
            continue
        out.append(_walk_outside(seg, lambda p: p, lambda p: _TOOL_ELEMENT_RE.sub("", p)))
    return "".join(out)


# ─── Markdown fence defusing — examples in ``` blocks are not tool calls ─

# Обезвреживать разметку внутри код-блоков И `инлайн-спанов` при ПОИСКЕ
# вызовов: слово tool -> t00l, чтобы примеры формата и упоминания тегов
# в тексте не исполнялись и не останавливали стрим. Только для поиска —
# клиенту текст доставляется как есть, без подстановок.
# False — искать разметку везде как в обычном тексте (эксперимент).
MASK_CODE_FENCES = True

_FENCE_RUN_RE = re.compile(r"(?m)^[ \t]{0,3}(?:`{3,}|~{3,})")
_SPAN_TOKEN_RE = re.compile(r"(`{3,}|`)")
# Гравис-обёрнутые туловые теги в прозе: `<tool_calls>`, `</tool_call>`,
# `<parameter name="...">` и т.п. Обезвреживаются точечно, без состояния.
_SPAN_TOOL_TAG_RE = re.compile(r"`(?:</?(?:usr_tool_calls?|usr_parameter|tool_calls?|invoke|parameter|name|arguments)\b[^`]*)`")


def _walk_outside(seg: str, span_fn, outside_fn) -> str:
    """Обход вне-кодового сегмента: серии из 3+ бэктиков дословно (это не
    спаны и не фенсы), одиночные — границы инлайн-спана. К содержимому спанов
    применяется span_fn, к остальному тексту — outside_fn."""
    m = _FENCE_RUN_RE.match(seg)
    prefix = ""
    if m:
        prefix = m.group(0)
        seg = seg[m.end():]
    out = [prefix]
    in_span = False
    pos = 0
    for t in _SPAN_TOKEN_RE.finditer(seg):
        piece = seg[pos:t.start()]
        out.append(span_fn(piece) if in_span else outside_fn(piece))
        token = t.group(0)
        out.append(token)
        if len(token) == 1:
            in_span = not in_span
        pos = t.end()
    tail = seg[pos:]
    out.append(span_fn(tail) if in_span else outside_fn(tail))
    return "".join(out)


def _blank_span(piece: str) -> str:
    """Забеливает содержимое инлайн-спана, сохраняя длину и переводы строк."""
    return "".join(c if c == "\n" else " " for c in piece)


def _code_segments(text: str) -> list[tuple[str, bool]]:
    """Разбивает текст на (сегмент, inside_code).

    Фенс — серия из 3+ бэктиков или тильд НА ОТДЕЛЬНОЙ СТРОКЕ (отступ до
    3 пробелов); внутристрочные серии вроде '```' в значениях параметров —
    обычный текст. Закрывающим считается фенс того же символа и не короче
    открывающего, поэтому вложенные блоки образуют один регион.
    """
    segments: list[tuple[str, bool]] = []
    pos = 0
    inside = False
    open_ch = ""
    open_len = 0
    pending = ""  # фенс-разделитель прикрепляется к следующему сегменту
    for m in _FENCE_RUN_RE.finditer(text):
        segments.append((pending + text[pos:m.start()], inside))
        run = m.group()
        pending = run
        body_len = len(run.lstrip(" \t"))
        if not inside:
            inside, open_ch, open_len = True, run.lstrip()[0], body_len
        elif run.lstrip()[0] == open_ch and body_len >= open_len:
            inside = False
        pos = m.end()
    segments.append((pending + text[pos:], inside))
    return segments


def _defuse_segment(seg: str, inside: bool) -> str:
    """Сегмент кода: tool->t00l; вне кода гравис-обёрнутые туловые теги
    заменяются пробелами (длина сохраняется) — без stateful-обхода спанов,
    чтобы нечётный бэктик не обезвреживал весь хвост ответа."""
    if inside:
        return seg.replace("tool", "t00l")
    m = _FENCE_RUN_RE.match(seg)
    prefix = ""
    if m:
        prefix = m.group(0)
        seg = seg[m.end():]
    return prefix + _SPAN_TOOL_TAG_RE.sub(lambda mm: "`" + " " * (len(mm.group(0)) - 2) + "`", seg)


def _mask_code_fences(text: str, keep_vyzov: bool = False) -> str:
    """Внутри код-блоков и инлайн-спанов заменяет 'tool' на 't00l'.

    Длина сохраняется — смещения совпадают с оригиналом.
    keep_vyzov=True — содержимое блоков ```Вызов ... ``` маски НЕ ИМЕЕТ:
    это реальные инструментальные вызовы (см. tool_coll_header, Шаг 3).
    """
    if "`" not in text and "~" not in text:
        return text
    if keep_vyzov:
        spans = _vyzov_block_spans(text)
        if not spans:
            return "".join(_defuse_segment(seg, code) for seg, code in _code_segments(text))
        out = []
        pos = 0
        for s, e in spans:
            out.append(_mask_code_fences(text[pos:s]))
            out.append(text[s:e])  # блок вызова остаётся нетронутым
            pos = e
        out.append(_mask_code_fences(text[pos:]))
        return "".join(out)
    return "".join(_defuse_segment(seg, code) for seg, code in _code_segments(text))


def _call_block_is_call(text: str, start: int, end: int) -> bool:
    """Есть ли в body[start:end] tool-тег НА УРОВНЕ блока: вне вложенных код-блоков.

    Вложенные код-блоки (в т.ч. демонстрация с двойным экранированием —
    ```` вокруг ```Вызов с XML) реальным вызовом не считаются. Для этого body
    сегментируется по фенсам, и tool-тег ищется только в ВНЕ-кодовых сегментах.
    """
    body = text[start:end]
    for seg, is_code in _code_segments(body):
        if not is_code and _TOOL_OPEN_RE.search(seg):
            return True
    return False


def _vyzov_block_spans(text: str) -> list[tuple[int, int]]:
    """Диапазоны (start, end) завершённых код-блоков ВЕРХНЕГО УРОВНЯ, содержимое
    которых является инструментальным вызовом (включая фенсы).

    Правило контентное: блок ```Вызов ... ```, ```xml <usr_tool_calls> ... ```,
    а также просто ``` ... ``` (любая инфо-строка) становятся регионами вызова,
    если внутри есть tool-тег (`<usr_tool_calls`, `<tool_call`, `<invoke`, ...)
    НА УРОВНЕ БЛОКА. Тильда-фенсы (~~~) — всегда примеры. Вложенный блок
    (двойное экранирование — демонстрация) таковым НЕ считается. Закрывающим
    считается фенс того же символа и не короче открывающего. Незакрытый код-блок
    верхнего уровня с tool-тегом тоже считается вызовом (обрыв на EOF).
    """
    spans: list[tuple[int, int]] = []
    in_block = False
    block_start = 0
    open_len = 0
    open_ch = ""
    info_end = 0
    for m in _FENCE_RUN_RE.finditer(text):
        run = m.group().lstrip()
        ch = run[0]
        ln = len(run)
        if not in_block:
            in_block = True
            block_start = m.start()
            open_len = ln
            open_ch = ch
            nl = text.find("\n", m.end())
            info_end = nl + 1 if nl != -1 else len(text)
            continue
        if ch == open_ch and ln >= open_len:
            if open_ch == "`" and _call_block_is_call(text, info_end, m.start()):
                spans.append((block_start, m.end()))
            in_block = False
    if in_block and open_ch == "`" and _call_block_is_call(text, info_end, len(text)):
        spans.append((block_start, len(text)))
    return spans


def _find_vyzov_open(text: str):
    """Позиция начала первого код-блока верхнего уровня, чьё содержимое — уже
    похоже на вызов (есть tool-тег на уровне блока), иначе None.

    Срабатывает ДО закрывающего фенса (по мере накопления тела). Вложенный код-
    блок (двойное экранирование) вызовом не является; тильда-фенсы — никогда.
    """
    in_block = False
    block_start = 0
    open_len = 0
    open_ch = ""
    info_end = 0
    for m in _FENCE_RUN_RE.finditer(text):
        run = m.group().lstrip()
        ch = run[0]
        ln = len(run)
        if in_block:
            if open_ch == "`" and _call_block_is_call(text, info_end, m.start()):
                return block_start
            if ch == open_ch and ln >= open_len:
                in_block = False
            continue
        in_block = True
        block_start = m.start()
        open_len = ln
        open_ch = ch
        nl = text.find("\n", m.end())
        info_end = nl + 1 if nl != -1 else len(text)
    if in_block and open_ch == "`" and _call_block_is_call(text, info_end, len(text)):
        return block_start
    return None


def _span_containing(spans: list[tuple[int, int]], pos: int):
    """(start, end) блока Вызов, содержащего позицию pos, иначе None."""
    for s, e in spans:
        if s <= pos <= e:
            return (s, e)
    return None


def _closing_fence_re(text: str, pos: int):
    """Regex закрывающего фенса для блока, начинающегося на позиции pos.

    pos указывает на строку открывающего фенса (начало строки). Вернёт скомпи-
    лированный regex или None, если на pos блок Вызов не начинается.
    """
    m = _FENCE_RUN_RE.match(text, pos)
    if not m:
        return None
    run = m.group().lstrip()
    ch = run[0]
    n = len(run)
    return re.compile(r"(?m)^[ \t]{0,3}(?:" + re.escape(ch) + r"{" + str(n) + r",})")


def _strip_leading_fence(text: str) -> str:
    """Отрезает первую строку буфера региона, если она — открывающий фенс
    (```Вызов, ```xml, ```, ...). Остальное содержимое сохраняется целиком."""
    m = _FENCE_RUN_RE.match(text)
    if not m:
        return text
    nl = text.find("\n", m.end())
    return text[nl + 1:] if nl != -1 else ""


def _strip_vyzov_blocks(text: str) -> str:
    """Вырезает ЦЕЛИКОМ (вместе с фенсами) все завершённые блоки-вызовы
    верхнего уровня (контентное правило: внутри есть tool-тег)."""
    spans = _vyzov_block_spans(text)
    if not spans:
        return text
    out = []
    pos = 0
    for s, e in spans:
        out.append(text[pos:s])
        pos = e
    out.append(text[pos:])
    return "".join(out)


def _tool_region_end(masked: str, start: int) -> int:
    """Индекс конца инструментального региона после позиции start.

    Для сырого XML — конец последнего закрывающего тега семейства tool-тегов;
    region внутри блока Вызов закрывается фенсом (обрабатывает вызывающий код).
    """
    last = 0
    for c in re.finditer(r'</\s*(?:usr_tool_calls?|usr_parameter|tool_calls|tool_call|invoke|calls)\b[^>]*>',
                         masked[start:]):
        last = c.end()
    return start + last if last else len(masked)

PREFIX = "dsf-"

# Максимальный размер контекста моделей в токенах, объявляется в /v1/models
CONTEXT_LENGTH = 1000000

_tool_call_counter = 0

def _next_tool_call_id(tool_name: str) -> str:
    global _tool_call_counter
    _tool_call_counter += 1
    return f"call_{abs(hash(tool_name)) % 10000:04d}{_tool_call_counter:04x}"

def strip_prefix(model: str) -> str:
    return model[len(PREFIX):] if model.startswith(PREFIX) else model

def _hash_messages(msgs: list[dict]) -> str:
    raw = json.dumps(msgs, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# Маркер внеполосных (steer) user-сообщений Hermes. Такие сообщения —
# настоящие user-ходы: в хэшах ключей (nkey/pkey) они должны учитываться
# одинаково, иначе ключ продолжения не совпадёт с ключом записи.
_STEER_MARKER = "[OUT-OF-BAND USER MESSAGE"


def _user_messages(msgs: list[dict]) -> list[dict]:
    """Extract only user + system messages — stable across turns."""
    return [{"role": m["role"], "content": m.get("content", "")}
            for m in msgs if m.get("role") in ("user", "system")]


def _strip_tool_results(msgs: list[dict]) -> list[dict]:
    """Remove tool result messages (role=tool, or user preceded by assistant with tool_calls).

    steer-сообщения (OUT-OF-BAND маркер Hermes) НЕ выкидываются, даже если
    стоят после assistant с tool_calls: это настоящие user-сообщения, и их
    выбрасывание ломало соответствие nkey/pkey — ход, записанный под nkey со
    всеми steer, никогда не находился pkey-ом последующего сообщения (steer-ы
    из префикса выпадали), и сессия начиналась заново.
    """
    result: list[dict] = []
    i = 0
    while i < len(msgs):
        m = msgs[i]
        if m.get("role") == "tool":
            i += 1
            continue
        if m.get("role") == "assistant":
            result.append(m)
            i += 1
            if m.get("tool_calls"):
                # Skip following user messages (tool results) — but keep
                # OUT-OF-BAND (steer) user messages: they are real user turns.
                while i < len(msgs):
                    nxt = msgs[i]
                    if nxt.get("role") == "tool":
                        i += 1
                        continue
                    if (nxt.get("role") == "user"
                            and _STEER_MARKER not in str(nxt.get("content", ""))):
                        i += 1
                        continue
                    break
            continue
        result.append(m)
        i += 1
    return result


def _prefix_key(messages: list[dict]) -> str:
    """Hash of user/system messages in prefix (all except last user turn).

    Tool result messages (both role=tool and user role preceded by assistant
    with tool_calls) are excluded so the key stays stable across retries.

    Returns empty string when the prefix has no real user message (i.e. a fresh
    conversation's first turn). A prefix with the first user message is a valid
    continuation key for the second turn — it equals the first turn's nkey, so
    a second message continues the same DeepSeek session instead of starting a
    new one.

    The system prompt alone is NOT a valid key: Hermes sends the same large
    system prompt for every session, so hash([system]) would collide across
    conversations and continue the wrong DeepSeek session.
    """
    prefix = messages[:-1] if len(messages) >= 1 else []
    stable = _strip_tool_results(prefix)
    umsgs = _user_messages(stable)
    if not any(m.get("role") == "user" for m in umsgs):
        return ""
    return _hash_messages(umsgs)


# ─── Turn frames (rollback / regenerate / continuation) ─────
# per session an ordered list of committed turns, used to resolve the
# DeepSeek parent for continue, regenerate and edited rollback requests:
#   {"key": nkey of the user/system messages incl. this turn,
#    "parent_id": response id of the previous frame (DeepSeek parent used),
#    "response_msg_id": DeepSeek id of this turn's assistant message,
#    "user_text": last user content (debug only)}
# Frames are append-only; _frame_for_key returns the LATEST frame for a key,
# so continuing after a regenerated reply points to the newest response.
_session_frames: dict[str, list[dict]] = {}

# Message-keys (nkey/pkey) with a completion currently in flight, mapped to
# (session_id, response_message_id|None). While a key is present here, a
# messages-based TTS request naming this conversation MUST NOT silently fall
# back to the previous committed reply — the answer to the latest prompt is
# still being generated. None = the reply has not been assigned a DeepSeek
# message id yet (retryable "message_pending" error); otherwise the assigned id
# of the in-flight reply is used directly.
_tts_pending: dict[str, tuple[str, int | None]] = {}


def _frame_for_key(session_id: str, key: str) -> dict | None:
    for f in reversed(_session_frames.get(session_id, [])):
        if f.get("key") == key:
            return f
    return None


def _session_tip(session_id: str) -> int | None:
    """Фактический кончик цепочки сообщений сессии: последний записанный
    response_msg_id (кадры append-only, генерации сериализованы семафором).

    steer-режим: каждый steer превращается в новый nkey (в истории появляется
    ещё одно user-сообщение), поэтому поиск кадра по pkey (хэш истории БЕЗ
    новых steer) всегда возвращает старый кадр — steer-запросы цеплялись к
    одному и тому же parent и ветвили сессию: DeepSeek считал каждый новый
    user-кончик перезаписью предыдущего, и вся история между ними терялась.
    """
    ids = [f.get("response_msg_id") for f in _session_frames.get(session_id, [])]
    ids = [i for i in ids if isinstance(i, int)]
    return max(ids) if ids else None


def _follow_session_tip(session_id: str, parent_message_id: int | None, req_id: str) -> int | None:
    """Поднимает parent до фактического кончика сессии, если он новее."""
    tip = _session_tip(session_id)
    if tip is not None and (parent_message_id is None or tip > parent_message_id):
        if tip != parent_message_id:
            rlog(req_id, f"PARENT → session tip {tip} (was {parent_message_id})")
        return tip
    return parent_message_id


def _record_turn(session_id: str, key: str, parent_id: int | None,
                 response_msg_id: int, user_text: str):
    _session_frames.setdefault(session_id, []).append({
        "key": key,
        "parent_id": parent_id,
        "response_msg_id": response_msg_id,
        "user_text": user_text,
    })


# ─── TTS (voice playback of assistant messages) ─────────────
# TTS works only for real DeepSeek chat messages. The proxy resolves the
# message by (chat_session_id, message_index) against the turn frames the
# completion flow recorded — the client does NOT have to resend its history.
# message_index is the 0-based ordinal of the assistant message among the
# session's assistant replies (regenerations keep their slot); negative counts
# from the newest. System-prompt/anchor messages have no frame → not voiceable.
# Audio is cached as Ogg Opus on disk; repeat requests are served from the
# cache. In-flight downloads are deduplicated per cache key.
_tts_inflight: dict[str, asyncio.Future] = {}
_tts_lock = asyncio.Lock()
# The account has ONE current voice (POST /chat/tts/voice), so upstream
# syntheses must never overlap: a concurrent request would switch the voice
# while another is still streaming and corrupt it. The lock wraps
# voice-set + download, keeping the whole sequence atomic and ordered.
_tts_download_lock = asyncio.Lock()

# Bump when the cached audio format changes (e.g. WS counter-stripping) or the
# synthesis parameters feeding the cache key change, so previously generated
# files are not served. v4: voice_id is now sent to DeepSeek — old files
# generated with the default voice must not be served for other voices.
_TTS_CACHE_VERSION = 4

# Voice catalogue, loaded once per session (keyed by auth token). Validation
# fails open: if it cannot be fetched, unknown voices are forwarded and
# DeepSeek itself decides.
_TTS_VOICES: dict | None = None
_tts_voices_lock = asyncio.Lock()


async def get_tts_voices() -> dict:
    """Cached voice catalogue; re-fetched only when the auth token changes."""
    global _TTS_VOICES, _TTS_CURRENT_VOICE
    token = auth["token"]
    cur = _TTS_VOICES
    if cur is not None and cur.get("token") == token:
        return cur
    async with _tts_voices_lock:
        cur = _TTS_VOICES
        if cur is not None and cur.get("token") == token:
            return cur
        client = create_client()
        data = await client.get_tts_voices()
        _TTS_VOICES = {"token": token, **data}
        # New auth session/account: its voice is unknown until we set one.
        _TTS_CURRENT_VOICE = None
        return _TTS_VOICES


def _voice_entries(voices: list[dict]) -> list[dict]:
    """Slim portrait of an upstream voice for the public endpoint."""
    out = []
    for v in voices:
        out.append(
            {
                "voice_id": v.get("voice_id"),
                "name": (v.get("name_i18n") or {}).get("en") or v.get("voice_id"),
                "gender": v.get("gender"),
                "languages": v.get("languages", []),
                "is_default": bool(v.get("is_default")),
                "description": (v.get("description_i18n") or {}).get("en") or "",
            }
        )
    return out


def _validate_voice(voice: str, voices: list[dict]) -> None:
    allowed = [v.get("voice_id") for v in voices]
    if voice not in allowed:
        raise TtsResolveError(
            "invalid_voice",
            f"Unknown voice '{voice}'; allowed voices: {sorted(allowed)}",
            param="voice",
        )


# The DeepSeek TTS handshake carries no voice (see tts_ws_url) — the server
# synthesizes with the account's current voice, changed via POST
# /api/v0/chat/tts/voice. The account starts as "unknown"; before the first
# synthesis we explicitly set the requested voice and remember it in-process,
# so subsequent requests with the same voice skip the upstream call.
_TTS_CURRENT_VOICE: str | None = None
_tts_voice_lock = asyncio.Lock()


def _remember_tts_voice(voice: str) -> None:
    """Store the voice the account is actually set to synthesize with."""
    global _TTS_CURRENT_VOICE
    _TTS_CURRENT_VOICE = voice
    catalog = _TTS_VOICES
    if catalog is not None and catalog.get("token") == auth["token"]:
        catalog["current_voice_id"] = voice


async def _ensure_tts_voice(voice: str, req_id: str = "") -> None:
    """Make the account synthesize with `voice`, setting it only on change.

    Downloads are serialized under `_tts_download_lock`; this is called right
    before each synthesis (still holding that lock). The account starts as
    "unknown" (None), so the very first request always establishes its voice;
    subsequent requests with the same voice skip the upstream call.
    """
    global _TTS_CURRENT_VOICE
    if _TTS_CURRENT_VOICE == voice:
        return
    async with _tts_voice_lock:
        if _TTS_CURRENT_VOICE == voice:
            return
        try:
            rlog(req_id, f"TTS voice: setting account voice {voice}")
            await create_client().set_tts_voice(voice, req_id=req_id)
        except Exception as e:
            log.warning("cannot set TTS voice '%s': [%s] %s -- continuing with account voice", voice, type(e).__name__, e)
            return
        _remember_tts_voice(voice)


class TtsResolveError(Exception):
    """Client-facing TTS contract error.

    error_code is a stable machine-readable code; param names the request
    field that caused the error.
    """

    def __init__(self, error_code: str, message: str, param: str | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.param = param


def _session_turn_keys(session_id: str) -> list[str]:
    """Ordered list of distinct turn keys of a DeepSeek session.

    Frames are append-only; regenerations append a new frame with the SAME
    key. The client's assistant-message numbering maps to the distinct keys in
    first-appearance order — one slot per turn, regenerations reuse the slot.
    """
    keys: list[str] = []
    seen: set[str] = set()
    for f in _session_frames.get(session_id, []):
        k = f.get("key")
        if k and k not in seen:
            seen.add(k)
            keys.append(k)
    return keys


def _validate_session_id(session_id) -> str:
    if not isinstance(session_id, str) or not session_id:
        raise TtsResolveError(
            "invalid_chat_session_id",
            "chat_session_id must be a non-empty string (from the completion "
            "response's chat_session_id field or X-Chat-Session-Id header)",
            param="chat_session_id",
        )
    return session_id


def _resolve_tts_by_session_index(session_id: str, message_index: int | None) -> tuple[str, int]:
    """Canonical resolution: chat_session_id + message_index.

    message_index is 0-based among the session's assistant messages; negative
    counts from the newest. The latest reply of a regenerated turn is used.
    Type errors are reported before session existence, so a bad index is never
    masked by an unknown session id.
    """
    _validate_session_id(session_id)
    idx = -1 if message_index is None else message_index
    if not isinstance(idx, int) or isinstance(idx, bool):
        raise TtsResolveError(
            "invalid_message_index",
            "message_index must be an integer — the 0-based assistant message "
            "number in this session (negative counts from the end)",
            param="message_index",
        )
    if not _session_frames.get(session_id):
        raise TtsResolveError(
            "message_not_voiceable",
            "No assistant messages recorded for this session — only replies "
            "actually generated through this proxy can be voiced",
            param="chat_session_id",
        )
    keys = _session_turn_keys(session_id)
    if idx < 0:
        idx += len(keys)
    if idx < 0 or idx >= len(keys):
        raise TtsResolveError(
            "invalid_message_index",
            f"message_index {message_index} is out of range: session has "
            f"{len(keys)} assistant message(s)",
            param="message_index",
        )
    frame = _frame_for_key(session_id, keys[idx])
    mid = frame.get("response_msg_id") if frame else None
    if mid is None:
        raise TtsResolveError(
            "message_not_voiceable",
            "This assistant message cannot be voiced",
            param="message_index",
        )
    return session_id, mid


def _resolve_tts_raw(session_id: str, message_id: int | str) -> tuple[str, int]:
    """Advanced resolution by the DeepSeek message_id directly."""
    _validate_session_id(session_id)
    if isinstance(message_id, bool) or not isinstance(message_id, (int, str)):
        raise TtsResolveError(
            "invalid_message_id",
            "message_id must be an integer DeepSeek message id "
            "(or a decimal string)",
            param="message_id",
        )
    if isinstance(message_id, str):
        if not message_id.isdigit():
            raise TtsResolveError(
                "invalid_message_id",
                "message_id must be the integer DeepSeek message id of an "
                "assistant reply of this session",
                param="message_id",
            )
        mid = int(message_id)
    else:
        mid = message_id
    for f in _session_frames.get(session_id, []):
        if str(f.get("response_msg_id")) == str(mid):
            return session_id, mid
    raise TtsResolveError(
        "message_not_voiceable",
        "message_id does not belong to this session's assistant messages",
        param="message_id",
    )


def _resolve_tts_by_messages(messages: list[dict]) -> tuple[str, int]:
    """Resolve (session_id, message_id) from a raw OpenAI messages list, like the
    one the client sends to /v1/chat/completions — an alternative to a scheme
    where a client (e.g. Hermes) that cannot recover chat_session_id describes
    the conversation instead.

    The list is keyed exactly like the completion flow (_hash_messages over the
    user/system subset, _prefix_key), so the DeepSeek session created by this
    proxy is found without the client knowing its id. The target reply:
      - the one answering the list's latest prompt, when the list already
        contains it (ends with an assistant or tool message);
      - else the newest completed reply (the list ends with a fresh user prompt).
    While a completion for this conversation is in flight its key is registered
    in _tts_pending: the reply is either voiced directly (its DeepSeek id already
    assigned) or reported as message_pending — never silently replaced by the
    previous committed reply.
    Works only for conversations that went through this running process.
    """
    if not isinstance(messages, list) or not messages:
        raise TtsResolveError(
            "invalid_messages",
            "messages must be a non-empty array of OpenAI messages",
            param="messages",
        )
    for m in messages:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant", "tool", "system"):
            raise TtsResolveError(
                "invalid_messages",
                "messages must be OpenAI message objects with a role",
                param="messages",
            )
    nkey = _hash_messages(_user_messages(messages))
    pkey = _prefix_key(messages)
    pending = _tts_pending.get(nkey)
    if pending is None and pkey:
        pending = _tts_pending.get(pkey)
    if pending is not None:
        session_id, mid = pending
        if mid is not None:
            return session_id, mid
        raise TtsResolveError(
            "message_pending",
            "The reply to the latest prompt is still being generated — "
            "retry in a moment",
            param="messages",
        )
    entry = _session_store.get(nkey)
    if entry is None and pkey:
        entry = _session_store.get(pkey)
    if entry is None:
        raise TtsResolveError(
            "message_not_voiceable",
            "No session recorded for these messages — only replies generated "
            "through this proxy (while it is running) can be voiced",
            param="messages",
        )
    session_id = entry[0]
    frame = _frame_for_key(session_id, nkey)
    if frame is None and pkey:
        frame = _frame_for_key(session_id, pkey)
    mid = frame.get("response_msg_id") if frame else None
    if mid is None:
        raise TtsResolveError(
            "message_not_voiceable",
            "This assistant message cannot be voiced",
            param="messages",
        )
    return session_id, mid


def _map_client_tail(session_id: str, messages: list[dict]) -> dict[int, int]:
    """Map client assistant ordinals to recorded DeepSeek message ids.

    Counts assistant messages in the CLIENT list — which survives a proxy
    restart — and aligns them to recorded frames by turn key, newest first.
    Only the contiguous post-restart tail can map: a client assistant message
    is given the DeepSeek id of its turn's frame; walking stops at the first
    reply that has no frame here (it predates this proxy process).

    Returns {ordinal: message_id} for every mappable client assistant message.
    """
    frames = _session_frames.get(session_id, [])
    by_key: dict[str, list[int]] = {}
    for f in frames:
        k = f.get("key")
        if k:
            by_key.setdefault(k, []).append(f["response_msg_id"])
    # nkey of the conversation state at each assistant reply — exactly the key
    # the completion flow records in _record_turn for that turn.
    key_at: dict[int, str] = {}
    user_system: list[dict] = []
    for pos, m in enumerate(messages):
        if m.get("role") in ("user", "system"):
            user_system.append({"role": m["role"], "content": m.get("content", "")})
        elif m.get("role") == "assistant":
            key_at[pos] = _hash_messages(user_system)
    mapped: dict[int, int] = {}
    ordinal = sum(1 for m in messages if m.get("role") == "assistant") - 1
    for pos in range(len(messages) - 1, -1, -1):
        if messages[pos].get("role") != "assistant":
            continue
        ids = by_key.get(key_at.get(pos))
        if not ids:
            break  # earlier replies predate this proxy process
        mapped[ordinal] = ids.pop()
        ordinal -= 1
    return mapped


def _resolve_tts_by_messages_index(messages: list[dict], message_index) -> tuple[str, int]:
    """message_index counted against the client's assistant messages.

    The passed list is the client's whole conversation: it can include replies
    recorded before this proxy process started (the DeepSeek session itself
    survives via its server-side history even though the proxy restarted).
    Replies are numbered by their position among the assistant messages IN THE
    LIST; the recorded tail (aligned by turn key via _map_client_tail) supplies
    the DeepSeek message ids. A reply outside that tail cannot be voiced — this
    proxy process has never seen its DeepSeek id.
    """
    if not isinstance(messages, list) or not messages:
        raise TtsResolveError(
            "invalid_messages",
            "messages must be a non-empty array of OpenAI messages",
            param="messages",
        )
    for m in messages:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant", "tool", "system"):
            raise TtsResolveError(
                "invalid_messages",
                "messages must be OpenAI message objects with a role",
                param="messages",
            )
    if not isinstance(message_index, int) or isinstance(message_index, bool):
        raise TtsResolveError(
            "invalid_message_index",
            "message_index must be an integer — the 0-based assistant-message "
            "number of this conversation (negative counts from the end)",
            param="message_index",
        )
    nkey = _hash_messages(_user_messages(messages))
    pkey = _prefix_key(messages)
    assistant_total = sum(1 for m in messages if m.get("role") == "assistant")
    idx = message_index
    if idx < 0:
        idx += assistant_total
    if idx < 0 or idx >= assistant_total:
        raise TtsResolveError(
            "invalid_message_index",
            f"message_index {message_index} is out of range: this conversation "
            f"has {assistant_total} assistant message(s)",
            param="message_index",
        )
    # The newest reply (the only one matching the full list) may still be
    # generating — same retryable contract as _resolve_tts_by_messages.
    pending = _tts_pending.get(nkey)
    if pending is None and pkey:
        pending = _tts_pending.get(pkey)
    if pending is not None and idx == assistant_total - 1:
        session_id, mid = pending
        if mid is not None:
            return session_id, mid
        raise TtsResolveError(
            "message_pending",
            "The reply to the latest prompt is still being generated — "
            "retry in a moment",
            param="messages",
        )
    entry = _session_store.get(nkey)
    if entry is None and pkey:
        entry = _session_store.get(pkey)
    if entry is None:
        raise TtsResolveError(
            "message_not_voiceable",
            "No session recorded for these messages — only replies generated "
            "through this proxy (while it is running) can be voiced",
            param="messages",
        )
    session_id = entry[0]
    mid = _map_client_tail(session_id, messages).get(idx)
    if mid is None:
        raise TtsResolveError(
            "message_not_voiceable",
            f"message_index {message_index} (assistant message {idx + 1}) predates "
            "this proxy process — its DeepSeek message id was not recorded here. "
            "Voicing works for replies generated since the proxy started.",
            param="message_index",
        )
    return session_id, mid


def _resolve_tts_target(body: dict) -> tuple[str, int]:
    """Pick a resolution strategy from the request body:
    messages → session+index → session+message_id → session alone (newest reply).

    `messages` (OpenAI history, like /v1/chat/completions) is an alternative to
    `chat_session_id`: the session is recovered from the message history, and an
    optional message_index/message_id refines the target. With messages,
    message_index numbers the ASSISTANT messages of the sent list (stable across
    a proxy restart for the recorded tail); with chat_session_id it numbers the
    proxy's recorded frames only.
    """
    raw_session = body.get("chat_session_id")
    raw_msg = body.get("message_id")
    message_index = body.get("message_index")
    if message_index is None and "index" in body:
        message_index = body["index"]
    messages = body.get("messages")

    if messages is not None:
        if message_index is not None:
            return _resolve_tts_by_messages_index(messages, message_index)
        session_id, mid = _resolve_tts_by_messages(messages)
        if raw_msg is not None:
            return _resolve_tts_raw(session_id, raw_msg)
        return session_id, mid
    if raw_session and message_index is not None:
        return _resolve_tts_by_session_index(raw_session, message_index)
    if raw_session and raw_msg is not None:
        return _resolve_tts_raw(raw_session, raw_msg)
    if raw_session:
        return _resolve_tts_by_session_index(raw_session, None)
    raise TtsResolveError(
        "invalid_chat_session_id",
        "chat_session_id is required (message_index/message_id optional, without "
        "them the latest assistant reply is voiced) — or pass messages to recover "
        "the session from the conversation history",
        param="chat_session_id",
    )


def _truncate_content(text: str, max_chars: int = MAX_TOOL_RESULT_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    tail = f"\n\n[... truncated (originally {len(text)} chars) ...]"
    half = (max_chars - len(tail)) // 2
    if half <= 0:
        return text[:max_chars]
    return text[:half] + tail + text[-half:]

def _pretty_json(text: str) -> str:
    """Pretty-print JSON string if valid, otherwise return as-is."""
    import json as _json
    try:
        obj = _json.loads(text)
        return _json.dumps(obj, indent=2, ensure_ascii=False)
    except (_json.JSONDecodeError, TypeError):
        return text


def _tool_calls_to_xml(tool_calls: list | None) -> str:
    """Convert OpenAI tool_calls to the taught <usr_tool_call> XML format."""
    if not tool_calls:
        return ""
    import json as _json
    lt = chr(60)
    gt = chr(62)
    dq = chr(34)
    lines = []
    for tc in tool_calls:
        func = tc.get("function", {})
        name = func.get("name", "?")
        args_str = func.get("arguments", "{}")
        try:
            args = _json.loads(args_str) if isinstance(args_str, str) else args_str
        except (_json.JSONDecodeError, TypeError):
            args = {}
        lines.append(f"{lt}usr_tool_call name={dq}{name}{dq}{gt}")
        for k, v in args.items():
            lines.append(f"  {lt}usr_parameter name={dq}{k}{dq}{gt}{v}{lt}/usr_parameter{gt}")
        lines.append(f"{lt}/usr_tool_call{gt}")
    return "\n".join(lines)


# ─── OpenAI -> DeepSeek conversion ─────────────────────────


def _format_full_schema(params: dict) -> str:
    """Полная JSON-схема параметров в компактном (однострочном) виде."""
    if not params:
        return "{}"
    return json.dumps(params, ensure_ascii=False, separators=(",", ":"))


def _fix_tool_desc(text: str) -> str:
    """Приводит упоминания формата вызова в описаниях тулов к usr_-префиксам.

    Клиентские описания инструментов могут инструктировать отвечать
    тегами `<tool_call>`. Если их оставить как есть, модель получит два
    противоречивых формата. Простая замена tool_call -> usr_tool_call
    (покрывает и tool_calls -> usr_tool_calls, т.к. подстрока).
    """
    if not text:
        return text
    return text.replace("tool_call", "usr_tool_call")


def _normalize_spaced_tags(text: str) -> str:
    """Сводит "< calls>"/"</ parameter>" к "<calls>"/"</parameter>".

    deepseek-flash оборачивает инструментальные теги пробелом сразу после
    '<' и после '</'. Без нормализации ни парсер, ни клиент не распознают
    вызов (tool_calls=0, сырые теги уходят в текст ответа).
    """
    if not text:
        return text
    text = re.sub(r"</\s+([a-zA-Z_])", r"</\1", text)
    text = re.sub(r"<\s+([a-zA-Z_])", r"<\1", text)
    return text


def _strip_assistant_preamble(content: str) -> str:
    """Убирает остаточный служебный префикс " thinking/response", попавший в
    текст ассистента (старые версии прокси эмитили его как content-чанки).
    Если размышления вырезаются — вместе с тегами."""
    return re.sub(r'^\s*thinking\s*response\s*', '', content, count=1)


_TOOL_FORMAT_WARNING = (
    "Зафиксирован неверный формат вызова инструмента. "
    "Использование правильного формата вызова и протокола его проверки обязательно!"
)

# Ретрай-промт при битом вызове: уходит в ту же сессию сразу после битого
# ответа, чтобы сессия не останавливалась (см. _TOOL_RETRY_MAX).
_TOOL_RETRY_PROMPT = (
    _TOOL_FORMAT_WARNING
    + "\n\nПовтори вызов инструмента целиком — выведи только исправленный XML "
      "в блоке ```xml, строго по Шагу 3 протокола, без пояснений и без повтора "
      "предыдущего ответа."
)

# Теги вызовов инструментов: наши (usr_) и характерные для DeepSeek
# (call/calls/parameter/invoke без префикса). Наличие таких тегов в тексте
# ассистента при отсутствии распознанного вызова — признак битого вызова.
_TOOL_TAG_HINT_RE = re.compile(
    r'<\s*/?\s*(?:usr_)?(?:tool_call|tool_calls|call|calls|invoke|parameter|param)\b',
    re.I,
)


def _call_format_issue(assistant_msg: dict) -> bool:
    """True — в тексте assistant-сообщения (вне код-блоков) есть теги вызова,
    но основного <usr_tool_call...> среди них нет.

    По протоколу правильный вызов живёт ВНУТРИ блока ```xml — при распознанном
    вызове регион вырезается из контента, и клиент возвращает историю без
    тегов вообще (пустая проверка — False, ложных срабатываний на корректные
    вызовы нет). Теги в прозе без usr_-префикса — альтернативный формат,
    который мы исполняем, либо битый вызов.
    """
    c = assistant_msg.get("content")
    text = c if isinstance(c, str) else ""
    outside = "".join(seg for seg, code in _code_segments(text) if not code)
    if "<usr_tool_call" in outside:
        return False  # основной формат — ок
    return bool(_TOOL_TAG_HINT_RE.search(outside))


def _text_has_unparsed_tool_tags(text: str) -> bool:
    """True — в сыром ответе есть теги вызова инструментов (включая содержимое
    код-блоков: по протоколу вызов живёт в блоке ```xml, и битый вызов чаще
    всего находится именно там)."""
    return bool(_TOOL_TAG_HINT_RE.search(text))


def _flag_call_format_issue(messages: list[dict], req_id: str, reason: str) -> None:
    """Запомнить ключи беседы: на следующем запросе перед промтом ставится
    предупреждение _TOOL_FORMAT_WARNING."""
    nkey = _hash_messages(_user_messages(messages))
    _malformed_call_keys.add(nkey)
    pkey = _prefix_key(messages)
    if pkey:
        _malformed_call_keys.add(pkey)
    rlog(req_id, f"FORMAT DETECT: {reason} — flagged keys={nkey}/{pkey or '-'}")


def _unseen_tool_results(session_id: str, messages: list[dict]) -> list[dict]:
    """Результаты инструментов из хвоста client-истории, которые DeepSeek ещё
    не получал: все role=tool сообщения после последней записанной
    assistant-реплики (выравнивание через _map_client_tail).

    steer-режим: Hermes доставляет user-сообщение отдельным ходом; результаты
    вызовов, выполненных после последнего пересланного результата, оказываются
    в истории ПЕРЕД этим user-сообщением. Без этого хелпера continuation-ветка
    шлёт голый steer-текст, а результаты теряются.
    """
    try:
        mapped = _map_client_tail(session_id, messages)
    except Exception:
        return []
    if not mapped:
        return []
    positions = [p for p, m in enumerate(messages) if m.get("role") == "assistant"]
    last_ord = max(mapped)
    if last_ord >= len(positions):
        return []
    cut = positions[last_ord] + 1
    return [m for m in messages[cut:] if m.get("role") == "tool"]


def _last_call_format_issue(messages: list[dict]) -> bool:
    """_call_format_issue для последнего assistant-сообщения с вызовом тула
    (tool_calls или теги вызова в тексте), идя с конца истории."""
    for m in reversed(messages):
        if m.get("role") != "assistant":
            continue
        c = m.get("content")
        text = c if isinstance(c, str) else ""
        if m.get("tool_calls") or _TOOL_TAG_HINT_RE.search(text):
            return _call_format_issue(m)
    return False


def messages_to_prompt(messages: list[dict], tools: list[dict] | None = None) -> str:
    parts = []
    if tools:
        lt, gt = chr(60), chr(62)
        dq = chr(34)
        tc_open = lt + "usr_tool_calls" + gt
        tc_close = lt + "/usr_tool_calls" + gt
        immediate_descs = []
        for t in tools:
            func = t.get("function", {})
            name = func.get("name", "unknown")
            if name == "tool_call":
                desc =  "Invoke a deferred tool. Pass `name` (the exact tool name) and " \
                        "`arguments` (an object matching that tool's schema) as two " \
                        "top-level parameters — one invocation per tool_call." \
                        "Local tools: one invocation per tool_call." \
                        "Argument shapes match each tool's schema (see `tool_describe`). " \
                        "Policy, hooks, and approvals run as for directly-listed tools."
                params = {
                              "type": "object",
                              "properties":
                                  {
                                    "name": {
                                        "type": "string",
                                        "description": "Exact tool name to invoke. Preferred form.",
                                    },
                                    "arguments": {
                                        "type": "object",
                                        "description": "Arguments matching the tool schema. A JSON string is also accepted and parsed.",
                                    }
                                  },
                              "required":["name", "arguments"]
                        }
            else:
                desc = func.get("description", "")
                params = func.get("parameters", {})
            schema = _format_full_schema(params)
            immediate_descs.append(f"  - {name}: {_fix_tool_desc(desc)}\n    params: {_fix_tool_desc(schema)}")

        tool_header = tool_coll_header + chr(10)
        tool_header += chr(10) + "You have access to the following tools:" + chr(10)

        if immediate_descs:
            tool_header += "# Available tools:" + chr(10)
            tool_header += (chr(10) * 2).join(immediate_descs) + chr(10)
        tool_header += chr(10)
        parts.insert(0, tool_header)
    lt = chr(60)
    gt = chr(62)
    dq = chr(34)
    # Префиксы System:/User:/Assistant: нужны только для отделения сообщений
    # от системного промпта. Если системного промпта нет — отправляем чистый
    # текст, чтобы первое сообщение на сайте выглядело естественно.
    has_system = any(m.get("role") == "system" for m in messages)
    user_pfx = "User: " if has_system else ""
    assistant_pfx = "Assistant: " if has_system else ""
    for i, m in enumerate(messages):
        role = m.get("role", "")
        c = m.get("content")
        if isinstance(c, str):
            content = c
        elif isinstance(c, list):
            texts = []
            has_attachments = False
            for item in c:
                if item.get("type") == "text":
                    texts.append(item.get("text", ""))
                elif item.get("type") in ("image_url", "image"):
                    has_attachments = True
                    # Картинки/файлы уходят через ref_file_ids, в текст ставим маркер
                    texts.append("[изображение]")
                elif item.get("type") in ("file", "input_file"):
                    has_attachments = True
                    fname = _sanitize_filename(_attachment_filename(item))
                    texts.append(f"[файл: {fname}]" if fname else "[файл]")
            content = "\n".join(texts)
            if has_attachments:
                log.debug(f"File markers inserted in messages_to_prompt; files go via ref_file_ids")
        else:
            content = ""
        content = _truncate_content(_pretty_json(content))
        if role == "tool":
            tc_id = m.get("tool_call_id", "unknown")
            warn = ""
            if i > 0 and messages[i - 1].get("role") == "assistant":
                prev = messages[i - 1]
                prev_names = [tc.get("function", {}).get("name", "") for tc in (prev.get("tool_calls") or [])]
                name_hit = [n for n in prev_names if n and n in _nonprimary_tool_names]
                if name_hit:
                    for n in name_hit:
                        _nonprimary_tool_names.discard(n)
                    warn = f"{_TOOL_FORMAT_WARNING}\n\n"
                elif _call_format_issue(prev):
                    warn = f"{_TOOL_FORMAT_WARNING}\n\n"
            parts.append(f"{warn}{user_pfx}{lt}tool_result id={dq}{tc_id}{dq}{gt}\n{content}\n{lt}/tool_result{gt}")
        elif role == "assistant":
            tc_xml = _tool_calls_to_xml(m.get("tool_calls"))
            if content and tc_xml:
                content = content + "\n" + tc_xml
            elif tc_xml:
                content = tc_xml
            content = _strip_assistant_preamble(content)
            parts.append(f"{assistant_pfx}{content}")
        elif role == "system":
            parts.append(f"System: {content}")
        elif role == "user" and i > 0:
            # Check if this user message follows an assistant with tool_calls
            prev = messages[i - 1]
            if prev.get("role") == "assistant" and prev.get("tool_calls"):
                tc_id = m.get("tool_call_id", "unknown")
                warn = f"{_TOOL_FORMAT_WARNING}\n\n" if _call_format_issue(prev) else ""
                parts.append(f"{warn}{user_pfx}{lt}tool_result id={dq}{tc_id}{dq}{gt}\n{content}\n{lt}/tool_result{gt}")
            else:
                parts.append(f"{user_pfx}{content}")
        else:
            parts.append(f"{user_pfx}{content}")
    if has_system:
        return "\n\n".join(parts) + "\n\nAssistant:"
    return "\n\n".join(parts)


def openai_chunk(chunk_id: str, created: int, model: str, content: str, finish_reason: str | None = None, reasoning_content: str | None = None) -> str:
    delta: dict = {}
    if content:
        delta["content"] = content
        delta["role"] = "assistant"
    if reasoning_content:
        delta["reasoning_content"] = reasoning_content
        if "role" not in delta:
            delta["role"] = "assistant"
    return (
        f"data: {json.dumps({'id': chunk_id, 'object': 'chat.completion.chunk', 'created': created, 'model': model, 'choices': [{'index': 0, 'delta': delta, 'logprobs': None, 'finish_reason': finish_reason}]})}\n\n"
    )


def openai_done() -> str:
    return "data: [DONE]\n\n"


def openai_tool_calls_chunk(chunk_id, created, model, tool_calls):
    """Generate OpenAI chunk with tool_calls in delta."""
    formatted_calls = []
    for i, tc in enumerate(tool_calls):
        formatted_calls.append({
            "index": i,
            "id": _next_tool_call_id(tc['name']),
            "type": "function",
            "function": {
                "name": tc["name"],
                "arguments": tc["arguments"]
            }
        })
    payload = json.dumps({
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": formatted_calls},
            "logprobs": None,
            "finish_reason": None
        }]
    })
    return f"data: {payload}\n\n"


def openai_tool_calls_response(chunk_id, created, model, tool_calls):
    """Generate full OpenAI response with tool_calls."""
    formatted_calls = []
    for i, tc in enumerate(tool_calls):
        formatted_calls.append({
            "index": i,
            "id": _next_tool_call_id(tc['name']),
            "type": "function",
            "function": {
                "name": tc["name"],
                "arguments": tc["arguments"]
            }
        })
    return json.dumps({
        "id": chunk_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{
            "index": 0,
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": formatted_calls
            },
            "logprobs": None,
            "finish_reason": "tool_calls"
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    })


def parse_tool_calls(text, available_tools=None):
    """Parse tool calls from LLM text output.

    Вызовы ищутся и внутри код-блоков ```Вызов ... ```, ```xml ... ``` и просто
    ``` ... ```: любой код-блок верхнего уровня, содержащий tool-тег на своём
    уровне, — реальный вызов (см. tool_coll_header Шаг 3); его содержимое маски
    НЕ ИМЕЕТ. Вложенные код-блоки (двойное экранирование) и тильда-фенсы (~~~)
    обезвреживаются — примеры формата реальными вызовами не являются.
    """
    import re, json
    if MASK_CODE_FENCES:
        text = _mask_code_fences(text, keep_vyzov=True)
    text = _normalize_spaced_tags(text)
    tool_calls = []
    available_names = set()
    if available_tools:
        for t in available_tools:
            if t.get("type") == "function":
                fn = t.get("function", {})
                name = fn.get("name", "")
                if name:
                    available_names.add(name)

    skip = {"thinking", "think", "tool_calls", "arguments", "name"}

    def _valid(name):
        if not name or name.lower() in skip:
            return False
        return True

    def _clean(s):
        return s.strip().strip(chr(34)).strip(chr(39)).strip(",")

    def _parse_props(txt):
        result = {}
        # Значение параметра заканчивается на первом из: закрывающего тега
        # этого семейства (устойчиво к опечаткам вида `</us_parameter>` вместо
        # `</usr_parameter>`), следующего открывающего тега параметра/вызова
        # или конца текста. Без этого ленивый `.*?` при опечатке в закрытии
        # пожирает весь остаток XML-блока как значение одного параметра.
        param_end = (r'(?=</\s*\w*_?(?:parameter|param)\s*>'
                     r'|<\s*(?:usr_parameter|parameter|param|usr_tool_call|invoke)\b|$)')
        param_pat_usr = '<usr_parameter\\s+name="([^"]+)"[^>]*>(.*?)' + param_end
        param_pat = '<parameter\\s+name="([^"]+)"[^>]*>(.*?)' + param_end
        param_pat2 = '<param\\s+name="([^"]+)"[^>]*>(.*?)' + param_end
        for pat in (param_pat_usr, param_pat):
            for m in re.finditer(pat, txt, re.DOTALL):
                result[m.group(1)] = _clean(m.group(2))
            if result:
                break
        if not result:
            for m in re.finditer(param_pat2, txt, re.DOTALL):
                result[m.group(1)] = _clean(m.group(2))
        if not result:
            try:
                c = txt.strip()
                if c.startswith("{"):
                    result = json.loads(c)
            except (json.JSONDecodeError, ValueError):
                pass
        if not result:
            attr_pat = r"(\w+)\s*=\s*" + chr(34) + '([^"]*)' + chr(34)
            for m in re.finditer(attr_pat, txt):
                result[m.group(1)] = m.group(2)
        return result

    # Format 0: usr_-prefixed taught format (current):
    # <usr_tool_calls> / <usr_tool_call name="..."> / <usr_parameter name="...">value</usr_parameter>
    call_end = (r'(?=</\s*\w*_?tool_call\s*>'
                r'|<\s*(?:usr_tool_call|usr_tool_calls)\b|$)')
    for m in re.finditer('<usr_tool_call\\s+name="([^"]+)"[^>]*>(.*?)' + call_end, text, re.DOTALL):
        name, props = m.group(1), m.group(2)
        if _valid(name):
            args = _parse_props(props) or {}
            tool_calls.append({"name": name, "arguments": json.dumps(args)})

    # Format 1: invoke with parameter tags
    for m in re.finditer('<invoke name="([^"]+)"[^>]*>(.*?)</invoke>', text, re.DOTALL):
        name, props = m.group(1), m.group(2)
        if _valid(name):
            args = _parse_props(props)
            if args:
                tool_calls.append({"name": name, "arguments": json.dumps(args)})

    # Format 2: tool_calls wrapper with invoke
    if not tool_calls:
        tc = re.search('<tool_calls>(.*?)</tool_calls>', text, re.DOTALL)
        if tc:
            for m in re.finditer('<invoke name="([^"]+)"[^>]*>(.*?)</invoke>', tc.group(1), re.DOTALL):
                name, props = m.group(1), m.group(2)
                if _valid(name):
                    args = _parse_props(props)
                    if args:
                        tool_calls.append({"name": name, "arguments": json.dumps(args)})

    # Format 3: tool_calls with JSON
    if not tool_calls:
        tc = re.search('<tool_calls>(.*?)</tool_calls>', text, re.DOTALL)
        if tc:
            try:
                p = json.loads(tc.group(1).strip())
                if isinstance(p, dict) and "name" in p:
                    if _valid(p['name']):
                        args = p.get('arguments', {})
                        if isinstance(args, dict): args = json.dumps(args)
                        tool_calls.append({"name": p["name"], "arguments": args})
                elif isinstance(p, list):
                    for item in p:
                        if isinstance(item, dict) and "name" in item:
                            if _valid(item['name']):
                                args = item.get('arguments', {})
                                if isinstance(args, dict): args = json.dumps(args)
                                tool_calls.append({"name": item["name"], "arguments": args})
            except (json.JSONDecodeError, ValueError): pass

    # Format 4: self-closing XML in tool_calls
    if not tool_calls:
        tc = re.search('<tool_calls>(.*?)</tool_calls>', text, re.DOTALL)
        if tc:
            for m in re.finditer('<(\\w+)\\s+([^>]*?)/>>', tc.group(1)):
                name, attrs = m.group(1), m.group(2)
                if _valid(name):
                    args = {}
                    for am in re.finditer(r"(\w+)=" + chr(34) + '([^"]*)' + chr(34), attrs):
                        args[am.group(1)] = _clean(am.group(2))
                    if args:
                        tool_calls.append({"name": name, "arguments": json.dumps(args)})

    # Format 6: tag with JSON content
    if not tool_calls:
        for m in re.finditer('<\\s*(\\w+)[^>]*>\\s*(\\{.*?\\})\\s*</\\1>', text, re.DOTALL):
            name = m.group(1)
            try:
                p = json.loads(m.group(2))
                if isinstance(p, dict) and _valid(name):
                    if "name" in p and "arguments" in p:
                        tool_calls.append(p)
                    else:
                        tool_calls.append({"name": name, "arguments": json.dumps(p)})
            except (json.JSONDecodeError, ValueError): pass

    # Format 8: colon-separated tag
    if not tool_calls:
        for m in re.finditer('<(\\w+):(\\w+)[^>]*>(.*?)</\\1:\\2>', text):
            tool_name, param_name, value = m.group(1), m.group(2), _clean(m.group(3))
            if value and _valid(tool_name):
                tool_calls.append({"name": tool_name, "arguments": json.dumps({param_name: value})})

    # Format 9: Hermes-style <tool_call name="..."> with parameter tags.
    # Пустые аргументы валидны: явное имя тула — уже вызов (skills_list и т.п.)
    for m in re.finditer('<tool_call\\s+name="([^"]+)"[^>]*>(.*?)</tool_call>', text, re.DOTALL):
        name, props = m.group(1), m.group(2)
        if _valid(name):
            args = _parse_props(props) or {}
            tool_calls.append({"name": name, "arguments": json.dumps(args)})

    # Format 10: nested elements <tool_call><name>X</name><arguments><p>v</p></arguments></tool_call>
    for m in re.finditer(r'<tool_call\s*[^>]*>\s*<name>([^<]+)</name>(.*?)</tool_call>', text, re.DOTALL):
        name, body = m.group(1), m.group(2)
        if _valid(name):
            am = re.search(r'<arguments>(.*?)</arguments>', body, re.DOTALL)
            inner = am.group(1) if am else body
            args = {}
            for pm in re.finditer(r'<([^/>\s]+)>(.*?)</\1>', inner, re.DOTALL):
                args[pm.group(1)] = _clean(pm.group(2))
            if not args:
                # Модель может сымитировать JSON-схему из промпта
                try:
                    c = inner.strip()
                    if c.startswith("{"):
                        args = json.loads(c)
                except (json.JSONDecodeError, ValueError):
                    pass
            tool_calls.append({"name": name, "arguments": json.dumps(args)})

    # Format 11: <tool_calls> wrapper with direct tool-name tags
    # <tool_calls><tool_name><param>value</param></tool_name></tool_calls>
    if not tool_calls:
        tc = re.search(r'<tool_calls>(.*?)</tool_calls>', text, re.DOTALL)
        if tc:
            for m in re.finditer(r'<([^/>\s]+)[^>]*>(.*?)</\1>', tc.group(1), re.DOTALL):
                name, body = m.group(1), m.group(2)
                if not _valid(name):
                    continue
                args = {}
                for pm in re.finditer(r'<([^/>\s]+)[^>]*>(.*?)</\1>', body, re.DOTALL):
                    args[pm.group(1)] = _clean(pm.group(2))
                if not args:
                    try:
                        c = body.strip()
                        if c.startswith("{"):
                            args = json.loads(c)
                    except (json.JSONDecodeError, ValueError):
                        pass
                tool_calls.append({"name": name, "arguments": json.dumps(args)})

    # Bare JSON fallback
    if not tool_calls and available_names:
        try:
            p = json.loads(text.strip())
            if isinstance(p, dict) and "name" in p:
                if _valid(p['name']):
                    args = p.get('arguments', {})
                    if isinstance(args, dict): args = json.dumps(args)
                    tool_calls.append({"name": p["name"], "arguments": args})
            elif isinstance(p, list):
                for item in p:
                    if isinstance(item, dict) and "name" in item:
                        if _valid(item['name']):
                            args = item.get('arguments', {})
                            if isinstance(args, dict): args = json.dumps(args)
                            tool_calls.append({"name": item["name"], "arguments": args})
        except (json.JSONDecodeError, ValueError): pass

    return tool_calls


def openai_full(chunk_id: str, created: int, model: str, content: str) -> str:
    return json.dumps({
        "id": chunk_id,
        "object": "chat.completion",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "logprobs": None, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


# ─── Cached tool call response builder ────────────────────

def _build_cached_tool_call_response(chunk_id: str, created: int, model: str, tool_calls: list, req_id: str) -> dict:
    """Build a streaming response that replays cached tool calls without calling DeepSeek."""
    async def run_stream(on_chunk, on_done, on_error):
        try:
            # Assistant role signal
            payload = json.dumps({
                "id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model,
                "choices": [{"index": 0, "delta": {"role": "assistant"},
                              "logprobs": None, "finish_reason": None}]
            })
            chunk_str = f"data: {payload}\n\n"
            rlog(req_id, f"CACHED CHUNK: role=assistant  size={len(chunk_str)}")
            on_chunk(chunk_str)
            # All tool calls in one chunk with correct indices
            formatted_calls = []
            for i, tc in enumerate(tool_calls):
                formatted_calls.append({
                    "index": i,
                    "id": _next_tool_call_id(tc['name']),
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]}
                })
            payload = json.dumps({
                "id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model,
                "choices": [{"index": 0,
                              "delta": {"role": "assistant", "tool_calls": formatted_calls},
                              "logprobs": None, "finish_reason": None}]
            })
            chunk_str = f"data: {payload}\n\n"
            names = [tc['name'] for tc in tool_calls]
            rlog(req_id, f"CACHED CHUNK: tool_calls({len(tool_calls)}) names={names} size={len(chunk_str)}\n{chunk_str.rstrip()}")
            on_chunk(chunk_str)
            # Final chunk
            payload = json.dumps({
                "id": chunk_id, "object": "chat.completion.chunk",
                "created": created, "model": model,
                "choices": [{"index": 0, "delta": {},
                              "logprobs": None, "finish_reason": "tool_calls"}]
            })
            chunk_str = f"data: {payload}\n\n"
            rlog(req_id, f"CACHED CHUNK: finish_reason=tool_calls  size={len(chunk_str)}")
            on_chunk(chunk_str)
            on_done()
        except Exception as e:
            rlog(req_id, f"CACHED STREAM ERROR: {e}")
            on_error(e)
    return {"type": "stream", "run": run_stream}


# ─── Completion handler ────────────────────────────────────

async def handle_completion(body: dict, req_id: str) -> dict:
    messages = body.get("messages", [])
    stream = body.get("stream", False)
    model = strip_prefix(body.get("model", "deepseek-flash"))
    tools = body.get("tools")

    rlog(req_id, f"=" * 60)
    rlog(req_id, f"→ HERMES → PROXY  model={body.get('model')} stream={stream} tools={len(tools) if tools else 0}")
    rlog(req_id, f"Raw body: {json.dumps(body, ensure_ascii=False)}")

    model_lower = (model or "").lower()
    # Единая модель deepseek-flash: режим (быстрый/expert/vision) больше не
    # выбирается именем модели. Имена legacy-псевдонимов сохраняются для
    # обратной совместимости, но тип берётся из контента запроса.
    model_type = "default"
    if "reasoner" in model_lower or "r1" in model_lower:
        model_type = "expert"
    elif "vision" in model_lower:
        model_type = "vision"

    # deepseek-chat — отдельная логика: формат вызова инструментов и список
    # инструментов в промт НЕ попадают, а вижен и сёрч включаются принудительно,
    # независимо от флагов командной строки (--no-search и т.п.).
    is_chat_model = "chat" in model_lower
    if is_chat_model:
        tools = None
        model_type = "vision"
        rlog(req_id, f"deepseek-chat mode: tools stripped, model_type=vision")

    # reasoning_effort от Hermes: none/minimal/low/medium/high/xhigh/max/ultra/show/hide
    # Перебивается флагом --no-thinking. В единой модели глубокое мышление
    # включено по умолчанию — выключается только явным "none"/"hide" или
    # thinking_enabled=false.
    if not default_thinking:
        thinking_enabled = False
    else:
        reasoning_effort = (body.get("reasoning_effort") or "").lower()
        if reasoning_effort in ("none", "off", "hide", "minimal"):
            thinking_enabled = False
        else:
            thinking_enabled = body.get("thinking_enabled", True)
    search_enabled = body.get("search_enabled", default_search)
    if is_chat_model:
        search_enabled = True
        rlog(req_id, "deepseek-chat mode: search forced on")

    client = create_client()

    # ── Анализ вложений: единая модель сама определяет наличие картинок/файлов ──
    attachments = await _extract_attachments(messages)
    ref_file_ids: list[str] = []
    if any(is_image for _, _, is_image in attachments):
        model_type = "vision"
        rlog(req_id, f"IMAGES DETECTED: {len(attachments)} — switching model_type to vision")
    elif attachments:
        rlog(req_id, f"FILES DETECTED: {len(attachments)} — {[f for f, _, _ in attachments]}")

    chunk_id = f"chatcmpl-{int(time.time() * 1000)}"
    created = int(time.time())

    # ── Session reuse logic ──────────────────────────────────
    last_msg = messages[-1] if messages else {}
    rlog(req_id, f"MESSAGES ({len(messages)}): roles={[m.get('role') for m in messages]}")
    rlog(req_id, f"LAST_MSG role={last_msg.get('role')} content_type={type(last_msg.get('content')).__name__} has_tool_calls={bool(last_msg.get('tool_calls'))}")
    if len(messages) >= 2:
        prev = messages[-2]
        rlog(req_id, f"PREV_MSG role={prev.get('role')} content_type={type(prev.get('content')).__name__} has_tool_calls={bool(prev.get('tool_calls'))}")
    last_content = ""
    c = last_msg.get("content")
    if isinstance(c, str):
        last_content = c
    elif isinstance(c, list):
        texts = []
        for item in c:
            if item.get("type") == "text":
                texts.append(item.get("text", ""))
            elif item.get("type") in ("image_url", "image"):
                texts.append("[изображение]")
            elif item.get("type") in ("file", "input_file"):
                fname = _sanitize_filename(_attachment_filename(item))
                texts.append(f"[файл: {fname}]" if fname else "[файл]")
        last_content = "\n".join(texts)

    session_id: str
    prompt: str
    parent_message_id: int | None = None
    session_new = False

    # ── Detect tool result ───────────────────────────────────
    last_tool_call_id = None
    is_tool_result = False
    _tool_results_acc = []  # (tool_call_id, content) for all consecutive tool msgs

    if last_msg.get("role") == "tool":
        # Collect ALL consecutive tool messages from the end
        j = len(messages) - 1
        while j >= 0 and messages[j].get("role") == "tool":
            msg = messages[j]
            tc_id = msg.get("tool_call_id") or "unknown"
            c = msg.get("content", "")
            if isinstance(c, list):
                texts = [item.get("text", "") for item in c if item.get("type") == "text"]
                c = "\n".join(texts)
            _tool_results_acc.append((tc_id, c))
            j -= 1
        _tool_results_acc.reverse()  # chronological order
        last_tool_call_id = _tool_results_acc[-1][0]  # last tool's id (for reuse key)
        is_tool_result = True
        rlog(req_id, f"DETECT: role=tool → tool_result ({len(_tool_results_acc)} messages, ids={[t[0] for t in _tool_results_acc]})")
    elif last_msg.get("role") == "user":
        # Scan back through consecutive user messages to find preceding assistant
        j = len(messages) - 2
        while j >= 0 and messages[j].get("role") == "user":
            j -= 1
        if j >= 0 and messages[j].get("role") == "assistant":
            prev = messages[j]
            prev_text = prev.get("content") or ""
            if isinstance(prev_text, list):
                prev_text = "\n".join(item.get("text", "") for item in prev_text if item.get("type") == "text")
            _masked_prev = _mask_code_fences(prev_text, keep_vyzov=True) if MASK_CODE_FENCES else prev_text
            if re.search(r'<usr_tool_call\s+name=', _masked_prev) or re.search(r'<tool_call\s+name=', _masked_prev) or re.search(r'<invoke\s+name=', _masked_prev) or re.search(r'<tool_call>\s*<name>', _masked_prev):
                is_tool_result = True
                rlog(req_id, f"DETECT: prev assistant (via scan) has tool_call XML → tool_result")
            elif prev.get("tool_calls"):
                is_tool_result = True
                if not last_tool_call_id:
                    tc0 = prev["tool_calls"][0]
                    last_tool_call_id = tc0.get("id")
                rlog(req_id, f"DETECT: prev assistant (via scan) has tool_calls field → tool_result")

    # ── Determine if this is a session continuation ──────────
    umsgs = _user_messages(messages)
    nkey = _hash_messages(umsgs)
    is_continuation = False
    is_rollback = False

    # ── Session lookup / create ──────────────────────────────
    if last_msg.get("role") in ("user", "tool"):
        rlog(req_id, f"COMPARE nkey={nkey} from {len(umsgs)} user/system msgs: roles={[m['role'] for m in umsgs]} contents={[m['content'] for m in umsgs]}")
        existing = _session_store.get(nkey)
        if existing:
            rlog(req_id, f"STORE HIT nkey={nkey} → session={existing[0]} parent_id={existing[1]} had_tc={existing[2] if len(existing)>=3 else '?'} cached={existing[3] if len(existing)>=4 else '?'}")

        # Tool call retry check — exact match on ALL user/system messages
        if existing and not is_tool_result:
            sid, pid, had_tool_call, cached_tool_calls = existing if len(existing) == 4 else (*existing, None)
            if had_tool_call and cached_tool_calls:
                rlog(req_id, f"TOOL CALL REUSE — returning cached tool call (exact message match)")
                return _build_cached_tool_call_response(chunk_id, created, model, cached_tool_calls, req_id)
            if pid is None:
                # Original request still pending — don't send duplicate to DeepSeek
                rlog(req_id, f"ORIGINAL PENDING — retry for {sid} (wait for stream to complete)")
                raise RetryLaterError()

        # Tool result — reuse session from nkey (same user msgs = same conversation)
        if existing and is_tool_result:
            session_id, parent_message_id, _, _ = existing if len(existing) == 4 else (*existing, None)
            # steer мог уйти в сессию позже записанного parent — цепляемся
            # к фактическому кончику, иначе ветвим историю (см. _session_tip).
            parent_message_id = _follow_session_tip(session_id, parent_message_id, req_id)
            rlog(req_id, f"TOOL RESULT — continue session {session_id} parent={parent_message_id}")
        elif existing:
            # Identical user/system messages already answered → regenerate from the
            # parent the original turn used (frames keep it, unlike _session_store).
            frame_r = _frame_for_key(existing[0], nkey)
            if frame_r is not None and frame_r.get("parent_id") is not None:
                session_id = existing[0]
                parent_message_id = frame_r["parent_id"]
                is_rollback = True
                rlog(req_id, f"REGENERATE nkey={nkey} → session {session_id} parent={parent_message_id}")
            else:
                # First-turn regenerate (no historical parent) → fresh session.
                existing = None
        if not existing:
            # Session continuation check — prefix match
            pkey = _prefix_key(messages)
            rlog(req_id, f"COMPARE pkey={pkey or '(empty)'} (prefix of {len(messages)-1} user/system msgs)")
            existing = _session_store.get(pkey) if pkey else None
            if existing:
                session_id = existing[0]
                # Parent = response of the frame matching this prefix. Frames are
                # append-only, so a rollback/truncation keeps the OLD continuation
                # point instead of following the clobbered latest parent.
                frame_p = _frame_for_key(session_id, pkey)
                parent_message_id = frame_p["response_msg_id"] if frame_p else existing[1]
                # steer-ходы записываются под новыми nkey — кадр по pkey указывает
                # на устаревшее сообщение. Цепляемся к кончику сессии.
                parent_message_id = _follow_session_tip(session_id, parent_message_id, req_id)
                is_continuation = True
                rlog(req_id, f"CONTINUE via pkey={pkey} → session {session_id} parent={parent_message_id}"
                     f"{'' if frame_p else ' (fallback to store)'}")
            else:
                session_id = await client.create_session()
                parent_message_id = None
                session_new = True
                _session_store[nkey] = (session_id, parent_message_id, False, None)
                if pkey:
                    _session_store[pkey] = (session_id, parent_message_id, False, None)
                rlog(req_id, f"STORE MISS → SESSION: NEW {session_id} nkey={nkey} pkey={pkey or '(empty)'}")
    else:
        pkey = _prefix_key(messages)
        rlog(req_id, f"COMPARE pkey={pkey or '(empty)'} (prefix of {len(messages)-1} user/system msgs, last=assistant)")
        existing = _session_store.get(pkey) if pkey else None
        if existing:
            session_id = existing[0]
            frame_p = _frame_for_key(session_id, pkey)
            parent_message_id = frame_p["response_msg_id"] if frame_p else existing[1]
            parent_message_id = _follow_session_tip(session_id, parent_message_id, req_id)
            is_continuation = True
            rlog(req_id, f"CONTINUE via pkey={pkey} → session {session_id} parent={parent_message_id}"
                 f"{'' if frame_p else ' (fallback to store)'}")
        else:
            session_id = await client.create_session()
            parent_message_id = None
            session_new = True
            _session_store[nkey] = (session_id, parent_message_id, False, None)
            if pkey:
                _session_store[pkey] = (session_id, parent_message_id, False, None)
            rlog(req_id, f"SESSION: NEW {session_id} (no user/tool role) nkey={nkey} pkey={pkey or '(empty)'}")

    # ── Build prompt ─────────────────────────────────────────
    # Правила вызова тулов после каждого результата не повторяем — не работает.
    # Вместо этого: если прошлый вызов был битым (теги без валидного вызова,
    # поймано при парсинге ответа) или в неосновном формате (видно из истории),
    # перед промтом ставится точечное предупреждение _TOOL_FORMAT_WARNING.
    _req_nkey = _hash_messages(_user_messages(messages))
    _req_pkey = _prefix_key(messages)
    # Адресная привязка: предупреждение при получении результата вызова,
    # который прошёл по неосновному формату. Связь результата с вызовом —
    # через tool_call_id → assistant.tool_calls → имя инструмента.
    _result_call_names: list[str] = []
    for _m in reversed(messages):
        if _m.get("role") == "assistant" and _m.get("tool_calls"):
            _result_call_names = [
                tc.get("function", {}).get("name", "") for tc in _m["tool_calls"]
            ]
            break
    _name_hits = [n for n in _result_call_names if n and n in _nonprimary_tool_names]
    if _name_hits:
        for n in _name_hits:
            _nonprimary_tool_names.discard(n)
        rlog(req_id, f"FORMAT DETECT: results for non-primary calls {_name_hits} — warning for this turn")
    _flagged = (
        bool(_name_hits)
        or bool(_malformed_call_keys & {_req_nkey, _req_pkey})
        or _last_call_format_issue(messages)
    )
    _malformed_call_keys.discard(_req_nkey)
    _malformed_call_keys.discard(_req_pkey)

    if is_tool_result and session_new:
        # Для tool_result нет маппинга сессии (обрыв/зачистка). Голый
        # <tool_result> первым сообщением нового чата создал бы мусорную
        # переписку — шлём полную историю, чтобы контекст тул-вызова
        # сохранился. Ограничение: на больших сессиях первое сообщение может
        # не пройти по лимиту размера DeepSeek (см. лимит первого сообщения).
        prompt = messages_to_prompt(messages, tools)
        rlog(req_id, f"ACTION: new session (tool_result, no mapping) → full history ({len(prompt)} chars) → messages_to_prompt")
    elif is_tool_result:
        if _tool_results_acc:
            # Multiple consecutive tool messages
            parts = []
            total_orig = 0
            total_display = 0
            for tc_id, tc_content in _tool_results_acc:
                formatted = _truncate_content(_pretty_json(tc_content))
                parts.append(f"<tool_result id=\"{tc_id}\">\n{formatted}\n</tool_result>")
                total_orig += len(tc_content)
                total_display += len(formatted)
            prompt = "\n".join(parts)
            rlog(req_id, f"ACTION: wrap tool_result → DeepSeek ({len(_tool_results_acc)} messages, {total_orig} chars → {total_display} chars{' — TRUNCATED' if total_display < total_orig else ''})")
            for i, (tc_id, tc_content) in enumerate(_tool_results_acc):
                rlog(req_id, f"  Tool #{i+1}: id={tc_id} content_len={len(tc_content)} preview={tc_content[:100]}")
        else:
            # Fallback: single tool result (e.g. detected via user scan)
            tc_id = last_tool_call_id or "unknown"
            content = _truncate_content(_pretty_json(last_content))
            prompt = f"<tool_result id=\"{tc_id}\">\n{content}\n</tool_result>"
            orig_len = len(last_content)
            display_len = len(content)
            rlog(req_id, f"ACTION: wrap tool_result (fallback) → DeepSeek id={tc_id}")
            rlog(req_id, f"Tool result content ({orig_len} chars → {display_len} chars{' — TRUNCATED' if display_len < orig_len else ''}): {content[:500]}")
        if _flagged:
            prompt = _TOOL_FORMAT_WARNING + "\n\n" + prompt
            rlog(req_id, "FORMAT WARNING: prepended to tool_result")
    elif is_rollback:
        prompt = last_content
        if _flagged:
            prompt = _TOOL_FORMAT_WARNING + "\n\n" + prompt
        rlog(req_id, f"ACTION: regenerate (rollback) → raw message (no User: prefix)")
    elif is_continuation:
        # steer-режим: user-сообщение может идти в истории СРАЗУ ЗА
        # непересланными результатами вызовов. Голый last_content терял их
        # (call_182100e7: wrap e6 → steer-only → wrap e8, результат e7
        # пропал). Собираем непересланные результаты из хвоста истории
        # и добавляем steer-текст после них.
        unseen = _unseen_tool_results(session_id, messages)
        if unseen:
            parts = []
            for m in unseen:
                tc_id = m.get("tool_call_id", "unknown")
                formatted = _truncate_content(_pretty_json(m.get("content", "")))
                parts.append(f"<tool_result id=\"{tc_id}\">\n{formatted}\n</tool_result>")
            prompt = "\n".join(parts) + "\n\n" + last_content
            rlog(req_id, f"ACTION: continue session → {len(unseen)} unseen tool_result(s) + raw message")
        else:
            prompt = last_content
            rlog(req_id, f"ACTION: continue session → raw message (no User: prefix)")
        if _flagged:
            prompt = _TOOL_FORMAT_WARNING + "\n\n" + prompt
    else:
        # New session — include full conversation history
        prompt = messages_to_prompt(messages, tools)
        rlog(req_id, f"ACTION: new session ({'tool_result' if is_tool_result else 'full history'}) → messages_to_prompt")
    if _flagged and not is_tool_result:
        # Ветка messages_to_prompt вставляет предупреждения инлайн перед
        # tool_result; для остальных путей — общий префикс (лог для всех).
        rlog(req_id, "FORMAT WARNING: malformed/alt tool call flagged — warning active for this turn")

    # ── LOG: Outgoing to DeepSeek ────────────────────────────
    rlog(req_id, f"← PROXY → DEEPSEEK  session={session_id} parent={parent_message_id}")
    rlog(req_id, f"PROMPT ({len(prompt)} chars):\n{prompt}")

    # ── Upload attached images/files after session resolution ──────
    if attachments:
        ref_file_ids, used_type = await _upload_attachments(client, attachments, model_type, thinking_enabled, req_id)
        if ref_file_ids:
            model_type = used_type
            rlog(req_id, f"REF_FILE_IDS: {ref_file_ids} model_type={model_type}")

    # ── Streaming ────────────────────────────────────────────
    if stream:
        # Shared with handle_chat: current DeepSeek message_id so the proxy can
        # call stop_stream when the client disconnects mid-generation.
        stream_state = {"message_id": None}

        async def run_stream(on_chunk, on_done, on_error):
            session_cleaned = False
            # Mark this conversation's key as in-flight so a messages-based TTS
            # request cannot voice the previous committed reply while the answer
            # to the latest prompt is still being generated.
            stream_nkey = _hash_messages(_user_messages(messages))
            stream_pkey = _prefix_key(messages)
            _tts_pending[stream_nkey] = (session_id, None)
            if stream_pkey:
                _tts_pending[stream_pkey] = (session_id, None)
            try:
                chunk_id = f"chatcmpl-{int(time.time() * 1000)}"
                created = int(time.time())
                payload = json.dumps({
                    "id": chunk_id, "object": "chat.completion.chunk",
                    "created": created, "model": model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"},
                                  "logprobs": None, "finish_reason": None}]
                })
                on_chunk(f"data: {payload}\n\n")

                full_text = ""
                think_text = ""        # accumulated thinking content
                text_buf = ""          # text to send as content
                in_tool_call = False   # true once we detect a tool call starting
                tool_text_buf = ""     # accumulated tool call region (Вызов-block/XML)
                tool_fence_re = None   # closing fence regex of the current Вызов block

                def on_thinking_chunk(text: str):
                    nonlocal think_text
                    think_text += text
                    # Reasoning уходит только через reasoning_content. Литеральные
                    # маркеры в content ("  thinking"/" response") не шлём — они
                    # собирались клиентом в текст ассистента и попадали в саммари.
                    on_chunk(openai_chunk(chunk_id, created, model, "", None, reasoning_content=text))

                def on_text_chunk(text: str):
                    nonlocal full_text, text_buf, in_tool_call, tool_text_buf, tool_fence_re
                    text = _DSML_GLUE_RE.sub("", text)
                    full_text += text

                    if in_tool_call:
                        tool_text_buf += text
                        if tool_fence_re:
                            # Первая строка буфера — это открывающий фенс ```Вызов```;
                            # закрывающий фенс ищем после неё, чтобы не выйти сразу.
                            nl = tool_text_buf.find("\n")
                            search_from = nl + 1 if nl != -1 else len(tool_text_buf)
                            mc = tool_fence_re.search(tool_text_buf, search_from)
                            if mc:
                                tail = tool_text_buf[mc.end():]
                                # Регион (фенсы + тело) не выбрасывается: не-вызов
                                # не должен пропадать из ответа. По порядку —
                                # сначала регион, затем хвост.
                                text_buf += tool_text_buf[:mc.end()]
                                tool_text_buf = ""
                                in_tool_call = False
                                tool_fence_re = None
                                if tail:
                                    text_buf += tail
                        return

                    # Check accumulated context for cross-chunk tool call detection.
                    # Вызовы живут внутри блоков ```Вызов``` (tool_coll_header Шаг 3):
                    # регион открывает строка самого фенса — с неё и буферизуем, а
                    # закрывающий фенс завершает регион. Сырой XML вне блоков (старый
                    # формат) ловится по открывающему тегу и буферизуется до конца.
                    # Длина обезвреженной копии совпадает — смещения валидны.
                    context = text_buf + text
                    ctx = _mask_code_fences(context, keep_vyzov=True) if MASK_CODE_FENCES else context
                    tool_fence = None
                    tool_start = _find_vyzov_open(ctx)
                    if tool_start is not None:
                        tool_fence = _closing_fence_re(ctx, tool_start)
                    else:
                        m2 = _TOOL_OPEN_RE.search(ctx)
                        if m2:
                            span = _span_containing(_vyzov_block_spans(ctx), m2.start())
                            tool_start = span[0] if span else m2.start()
                            tool_fence = _closing_fence_re(ctx, tool_start)
                    if tool_start is not None:
                        # Строка фенса/тега могла прийти обрывками — огрызок строки в
                        # text_buf (до начала полной строки) выбрасываем.
                        ls = context.rfind("\n", 0, tool_start)
                        text_buf = context[:ls + 1] if ls != -1 else ""
                        tool_text_buf = ctx[tool_start:]
                        tool_fence_re = tool_fence
                        in_tool_call = True
                    else:
                        text_buf += text

                def on_message_id_chunk(mid: int):
                    stream_state["message_id"] = mid

                result = await client.complete(
                    session_id=session_id,
                    prompt=prompt,
                    model_type=model_type,
                    parent_message_id=parent_message_id,
                    thinking_enabled=thinking_enabled,
                    search_enabled=search_enabled,
                    ref_file_ids=ref_file_ids,
                    req_id=req_id,
                    on_text=on_text_chunk,
                    on_thinking=on_thinking_chunk,
                    on_message_id=on_message_id_chunk,
                )

                # ── Parse + retry: битый вызов не останавливает сессию ──
                # Текст НЕ стримится живьём (буферизуется в text_buf), поэтому
                # битый ответ можно полностью отбросить: предупреждение уходит
                # в ту же сессию (parent = битый ответ), новый ответ проходит
                # все те же проверки и уже он уходит Гермесу.
                for _attempt in range(_TOOL_RETRY_MAX + 1):
                    rlog(req_id, f"DEEPSEEK RESPONSE (attempt {_attempt + 1}, {len(full_text)} chars text + {len(think_text)} chars think):\n{full_text}")

                    # ── At the end: always parse full_text for tool calls ──
                    tool_calls = parse_tool_calls(full_text, tools)
                    had_tool_call = bool(tool_calls)

                    # DeepSeek reasoning-модели иногда «продумывают» вызов целиком
                    # в think-фрагменте и не дублируют его в content (текст пуст).
                    # Тогда вызов достаём из думания, иначе тул так и не выполнится.
                    think_recovered = False
                    if not had_tool_call and not full_text.strip() and think_text.strip():
                        think_calls = parse_tool_calls(think_text, tools)
                        if think_calls:
                            tool_calls = think_calls
                            had_tool_call = True
                            think_recovered = True
                            rlog(req_id, f"TOOL CALLS recovered from think (content empty): {json.dumps(tool_calls, ensure_ascii=False)}")

                    if tools and not had_tool_call and _text_has_unparsed_tool_tags(full_text):
                        if _attempt < _TOOL_RETRY_MAX and result and result.get("lastAssistantMessageId"):
                            # Битый ответ отбрасываем, предупреждение — сразу в сессию.
                            # Флаг беседы не ставим: если ретрай исправит, предупреждение
                            # на следующий ход не нужно.
                            rlog(req_id, "FORMAT RETRY: broken call — discarding response, warning goes to DeepSeek")
                            full_text = ""
                            think_text = ""
                            text_buf = ""
                            tool_text_buf = ""
                            in_tool_call = False
                            tool_fence_re = None
                            result = await client.complete(
                                session_id=session_id,
                                prompt=_TOOL_RETRY_PROMPT,
                                model_type=model_type,
                                parent_message_id=result["lastAssistantMessageId"],
                                thinking_enabled=thinking_enabled,
                                search_enabled=search_enabled,
                                req_id=req_id,
                                on_text=on_text_chunk,
                                on_thinking=on_thinking_chunk,
                                on_message_id=on_message_id_chunk,
                            )
                            continue
                        _flag_call_format_issue(messages, req_id, "tool tags present but no valid call parsed")
                    elif tools and had_tool_call and not think_recovered and "<usr_tool_call" not in full_text:
                        _nonprimary_tool_names.update(tc["name"] for tc in tool_calls)
                        _flag_call_format_issue(messages, req_id, "call parsed in non-primary (non-usr) format")
                    break

                if had_tool_call:
                    rlog(req_id, f"TOOL CALLS detected ({len(tool_calls)}): {json.dumps(tool_calls, ensure_ascii=False)}")
                    if think_recovered:
                        # Вызов был в думании, content пуст — регион забирать нечего:
                        # think уже ушёл клиенту как reasoning_content, нарратива нет.
                        rlog(req_id, "Tool call in think — region skipped, emitting tool_calls only")
                    else:
                    # Нарратив до/после инструментального региона. Регион — либо
                    # весь блок ```Вызов ... ``` (вместе с фенсами), либо сырой XML.
                        masked_full = _mask_code_fences(full_text, keep_vyzov=True) if MASK_CODE_FENCES else full_text
                        spans = _vyzov_block_spans(masked_full)
                        region = None
                        # Регион — первый блок Вызов верхнего уровня, внутри которого
                        # есть tool-тег. Литеральное упоминание <usr_tool_calls> в прозе
                        # (вне блока) регионом не является.
                        for s, e in spans:
                            if _TOOL_OPEN_RE.search(masked_full, s, e):
                                region = (s, e)
                                break
                        if region is None:
                            m = _TOOL_OPEN_RE.search(masked_full)
                            if m:
                                region = (m.start(), _tool_region_end(masked_full, m.start()))
                        if region:
                            region_start, region_end = region
                            before = full_text[:region_start]
                            if before:
                                before = _strip_tool_tags(before)
                                chunk_str = openai_chunk(chunk_id, created, model, before, None)
                                rlog(req_id, f"STREAM CHUNK: text_before_tool ({len(before)} chars)  size={len(chunk_str)}")
                                on_chunk(chunk_str)
                            tail = _strip_tool_tags(_strip_vyzov_blocks(full_text[region_end:])).lstrip("\n")
                            if tail:
                                chunk_str = openai_chunk(chunk_id, created, model, tail, None)
                                rlog(req_id, f"STREAM CHUNK: text_after_tool ({len(tail)} chars)  size={len(chunk_str)}")
                                on_chunk(chunk_str)
                        else:
                            rlog(req_id, "TOOL CALL PARSE edge: tool tags not found in masked text — regions skipped")
                    # All tool calls in one chunk with correct indices
                    chunk_str = openai_tool_calls_chunk(chunk_id, created, model, tool_calls)
                    names = [tc['name'] for tc in tool_calls]
                    rlog(req_id, f"STREAM CHUNK: tool_calls({len(tool_calls)}) names={names} size={len(chunk_str)}\n{chunk_str.rstrip()}")
                    on_chunk(chunk_str)
                elif in_tool_call:
                    # Mid-stream detected tool call but parsing failed.
                    # Принцип: распознанного вызова нет — текст НЕ выбрасываем.
                    # До региона нарратив мог накопиться в text_buf — его нужно
                    # отдать первым, иначе начало ответа пропадёт.
                    before = text_buf
                    rlog(req_id, f"TOOL CALL PARSE FAILED — sending as text")
                    if before:
                        chunk_str = openai_chunk(chunk_id, created, model, before, None)
                        rlog(req_id, f"STREAM CHUNK: text_before_region raw={len(text_buf)} sent={len(before)}")
                        on_chunk(chunk_str)
                    remaining = _strip_leading_fence(tool_text_buf)
                    rlog(req_id, f"STREAM CHUNK: region_as_text raw={len(tool_text_buf)} sent={len(remaining)}\n{remaining[:1500]}")
                    if remaining:
                        on_chunk(openai_chunk(chunk_id, created, model, remaining, None))
                else:
                    # No tool calls — flush all buffered text verbatim
                    remaining = text_buf
                    rlog(req_id, f"STREAM CHUNK: flush_text raw={len(text_buf)} sent={len(remaining)}\n{remaining[:1500]}")
                    if remaining:
                        on_chunk(openai_chunk(chunk_id, created, model, remaining, None))

                # ── Store session for reuse ──
                cached_tc = tool_calls if had_tool_call else None
                if result and result.get("lastAssistantMessageId"):
                    nkey = _hash_messages(_user_messages(messages))
                    pkey = _prefix_key(messages)
                    _session_store[nkey] = (session_id, result["lastAssistantMessageId"], had_tool_call, cached_tc)
                    if pkey:
                        _session_store[pkey] = (session_id, result["lastAssistantMessageId"], had_tool_call, cached_tc)
                    _record_turn(session_id, nkey, parent_message_id,
                                 result["lastAssistantMessageId"], last_content)
                    rlog(req_id, f"STORE session key={nkey} pkey={pkey or '(empty)'} had_tool_call={had_tool_call}")

                finish_reason = "tool_calls" if had_tool_call else "stop"
                chunk_str = openai_chunk(chunk_id, created, model, "", finish_reason)
                rlog(req_id, f"STREAM CHUNK: finish_reason={finish_reason}  size={len(chunk_str)}")
                on_chunk(chunk_str)

                tc_log = json.dumps(tool_calls, ensure_ascii=False) if tool_calls else "[]"
                rlog(req_id, f"→ PROXY → HERMES  text={len(full_text)}chars think={len(think_text)}chars tool_calls={len(tool_calls)} finish={finish_reason}")
                rlog(req_id, f"→ PROXY → HERMES  text_content (первые 2000 из {len(full_text)}):\n{full_text[:2000]}")
                rlog(req_id, f"→ PROXY → HERMES  think_content (первые 2000 из {len(think_text)}):\n{think_text[:2000]}")
                rlog(req_id, f"→ PROXY → HERMES  tool_calls_content: {tc_log[:2000]}")
                on_done()
            except asyncio.CancelledError:
                rlog(req_id, "STREAM CANCELLED — client disconnected")
                if not session_cleaned:
                    session_cleaned = True
                    for k, v in list(_session_store.items()):
                        if v[0] == session_id and v[1] is None:
                            rlog(req_id, f"Removing pending session {session_id} key={k} from store")
                            del _session_store[k]
                raise
            except DeepSeekError as e:
                rlog(req_id, f"DEEPSEEK ERROR: {e} finish_reason={e.finish_reason}")
                on_error(e)
            except Exception as e:
                rlog(req_id, f"STREAM ERROR: [{type(e).__name__}] {e}")
                if not session_cleaned:
                    session_cleaned = True
                    if bool(full_text) or bool(think_text):
                        for k, v in list(_session_store.items()):
                            if v[0] == session_id:
                                rlog(req_id, f"Removing broken session {session_id} key={k} from store")
                                del _session_store[k]
                    else:
                        # Ничего не эмитировано — то же условие, что у ретрай-стража
                        # клиента: ответ клиенту не начал утекать. Маппинг оставляем,
                        # иначе ретрай tool_result уйдёт в новый чат с голым
                        # <tool_result> первым сообщением (мусорная переписка).
                        rlog(req_id, f"Nothing emitted — keeping session {session_id} mapping for clean retry")
                on_error(e)
            finally:
                # The in-flight answer is no longer pending: either it was
                # committed (STORE above) or the generation ended/errored — a
                # messages-based TTS can fall back to the committed frame again.
                _tts_pending.pop(stream_nkey, None)
                if stream_pkey:
                    _tts_pending.pop(stream_pkey, None)

        return {"type": "stream", "run": run_stream,
                "client": client, "session_id": session_id,
                "state": stream_state}

    # ── Non-streaming ────────────────────────────────────────
    full_text = ""
    full_thinking = ""

    def on_text(text: str):
        nonlocal full_text
        full_text += text

    def on_thinking(text: str):
        nonlocal full_thinking
        full_thinking += text

    # Same in-flight guard as the streaming branch: while this conversation's
    # answer is being generated, messages-based TTS must not voice a stale reply.
    ns_nkey = _hash_messages(_user_messages(messages))
    ns_pkey = _prefix_key(messages)
    _tts_pending[ns_nkey] = (session_id, None)
    if ns_pkey:
        _tts_pending[ns_pkey] = (session_id, None)
    try:
        result = await client.complete(
            session_id=session_id,
            prompt=prompt,
            model_type=model_type,
            parent_message_id=parent_message_id,
            thinking_enabled=thinking_enabled,
            search_enabled=search_enabled,
            ref_file_ids=ref_file_ids,
            req_id=req_id,
            on_text=on_text,
            on_thinking=on_thinking,
        )
    finally:
        _tts_pending.pop(ns_nkey, None)
        if ns_pkey:
            _tts_pending.pop(ns_pkey, None)

    rlog(req_id, f"DEEPSEEK RESPONSE ({len(full_text)} chars):\n{full_text}")

    # Store session for reuse — key is hash of user messages including this turn
    tool_calls = parse_tool_calls(full_text, tools)
    had_tool_call = bool(tool_calls)

    # Ретрай битого вызова (не-стриминг): тот же механизм, что в стриме —
    # предупреждение сразу в сессию, новый ответ заменяет битый.
    for _attempt in range(_TOOL_RETRY_MAX):
        if not (tools and not had_tool_call and _text_has_unparsed_tool_tags(full_text)):
            break
        if not (result and result.get("lastAssistantMessageId")):
            break
        rlog(req_id, "FORMAT RETRY: broken call — discarding response, warning goes to DeepSeek")
        _flag_call_format_issue(messages, req_id, "tool tags present but no valid call parsed (auto-retried)")
        retry_result = await client.complete(
            session_id=session_id,
            prompt=_TOOL_RETRY_PROMPT,
            model_type=model_type,
            parent_message_id=result["lastAssistantMessageId"],
            thinking_enabled=thinking_enabled,
            search_enabled=search_enabled,
            req_id=req_id,
            on_text=on_text,
            on_thinking=on_thinking,
        )
        full_text = ""
        result = retry_result
        rlog(req_id, f"DEEPSEEK RESPONSE (retry, {len(full_text)} chars):\n{full_text}")
        tool_calls = parse_tool_calls(full_text, tools)
        had_tool_call = bool(tool_calls)

    if tools:
        if not had_tool_call and _text_has_unparsed_tool_tags(full_text):
            _flag_call_format_issue(messages, req_id, "tool tags present but no valid call parsed")
        elif had_tool_call and "<usr_tool_call" not in full_text:
            _nonprimary_tool_names.update(tc["name"] for tc in tool_calls)
            _flag_call_format_issue(messages, req_id, "call parsed in non-primary (non-usr) format")
    if result and result.get("lastAssistantMessageId"):
        nkey = _hash_messages(_user_messages(messages))
        pkey = _prefix_key(messages)
        cached_tc = tool_calls if had_tool_call else None
        _session_store[nkey] = (session_id, result["lastAssistantMessageId"], had_tool_call, cached_tc)
        if pkey:
            _session_store[pkey] = (session_id, result["lastAssistantMessageId"], had_tool_call, cached_tc)
        _record_turn(session_id, nkey, parent_message_id,
                     result["lastAssistantMessageId"], last_content)
        rlog(req_id, f"STORE session key={nkey} pkey={pkey or '(empty)'} had_tool_call={had_tool_call}")

    chunk_id = f"chatcmpl-{int(time.time() * 1000)}"
    created = int(time.time())

    if tool_calls:
        rlog(req_id, f"TOOL CALLS detected ({len(tool_calls)}): {json.dumps(tool_calls, ensure_ascii=False)}")
        response_body = json.loads(openai_tool_calls_response(chunk_id, created, model, tool_calls))
    else:
        response_body = json.loads(openai_full(chunk_id, created, model, full_text))

    if full_thinking:
        response_body["thinking"] = full_thinking
        response_body["choices"][0]["message"]["reasoning_content"] = full_thinking

    rlog(req_id, f"→ PROXY → HERMES  response ({len(json.dumps(response_body))} chars)")
    # Позволяем клиенту ссылаться на этот ответ для TTS без передачи истории.
    response_body["chat_session_id"] = session_id
    return {"type": "json", "body": json.dumps(response_body)}


# ─── HTTP routes ──────────────────────────────────────────

async def handle_options(request: web.Request) -> web.Response:
    return web.Response(status=204)


async def handle_models(request: web.Request) -> web.Response:
    now = int(time.time() * 1000)
    models = [
        {"id": f"{PREFIX}deepseek-flash", "object": "model", "created": now, "owned_by": "deepseek", "context_length": CONTEXT_LENGTH},
        # Обратная совместимость: старые имена перенаправляются на ту же модель
        {"id": f"{PREFIX}deepseek-chat", "object": "model", "created": now, "owned_by": "deepseek", "context_length": CONTEXT_LENGTH},
        {"id": f"{PREFIX}deepseek-reasoner", "object": "model", "created": now, "owned_by": "deepseek", "context_length": CONTEXT_LENGTH},
        {"id": f"{PREFIX}deepseek-vision", "object": "model", "created": now, "owned_by": "deepseek", "context_length": CONTEXT_LENGTH},
    ]
    return web.json_response({"object": "list", "data": models})


async def handle_health(request: web.Request) -> web.Response:
    import os
    return web.json_response({
        "status": "ok",
        "version": APP_VERSION,
        "auth_loaded": bool(auth["token"]),
        "port": request.app["port"],
        "deepseek_url": BASE_URL,
    })


async def handle_chat(request: web.Request) -> web.StreamResponse:
    req_id = _req_id()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid_json"}, status=400)

    messages = body.get("messages", [])

    if isinstance(messages, list) and messages:
        try:
            us = _user_messages(messages)
            rlog(req_id,
                 f"CHAT messages {len(messages)} total, {len(us)} user/system, "
                 f"nkey={_hash_messages(us)} pkey={_prefix_key(messages)}, "
                 f"tail_user={str(messages[-1].get('content', ''))[:40]!r}")
        except Exception as exc:
            rlog(req_id, f"CHAT: could not fingerprint request: {exc}")

    try:
        result = await handle_completion(body, req_id)
    except AuthError as e:
        return web.json_response({"error": "auth_required", "message": str(e)}, status=401)
    except RetryLaterError:
        return web.json_response({"error": "busy", "message": "Request already in progress"}, status=429)
    except Exception as e:
        return web.json_response({"error": "internal_error", "message": str(e)}, status=500)

    if result["type"] == "json":
        rlog(req_id, f"Response: {result['body']}")
        return web.Response(text=result["body"], content_type="application/json")

    # Streaming response
    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
    }
    session_id = result.get("session_id")
    if session_id:
        headers["X-Chat-Session-Id"] = str(session_id)
    response = web.StreamResponse(status=200, headers=headers)
    await response.prepare(request)

    write_queue = asyncio.Queue()
    closed = False

    async def writer():
        nonlocal closed
        while True:
            data = await write_queue.get()
            if data is None:
                break
            try:
                await response.write(data)
            except Exception:
                closed = True
                break
        if not closed:
            try:
                await response.write(b"data: [DONE]\n\n")
                await response.write_eof()
            except Exception:
                pass

    def on_chunk(chunk: str):
        if not closed:
            if '"finish_reason"' in chunk or '"tool_calls"' in chunk:
                rlog(req_id, f"on_chunk ({chunk.count(chr(10))-1} lines, {len(chunk)} bytes): {chunk.rstrip()}")
            write_queue.put_nowait(chunk.encode("utf-8"))

    def on_done():
        write_queue.put_nowait(None)

    def on_error(error: Exception):
        nonlocal closed
        try:
            print(f"[stream] {error}", file=sys.stderr)
        except OSError:
            pass
        if not closed:
            err_data = json.dumps({"error": str(error)})
            write_queue.put_nowait(f"data: {err_data}\n\n".encode("utf-8"))
            write_queue.put_nowait(None)

    writer_task = asyncio.create_task(writer())
    stream_task = asyncio.create_task(result["run"](on_chunk, on_done, on_error))

    await writer_task

    if closed:
        # Client disconnected mid-stream — stop upstream generation so DeepSeek
        # does not commit a response the client never received.
        stop_client = result.get("client")
        if stop_client:
            session_id = result.get("session_id")
            message_id = (result.get("state") or {}).get("message_id")
            rlog(req_id, f"CLIENT DISCONNECT — stop_stream session={session_id} message_id={message_id}")
            await stop_client.stop_stream(session_id, message_id)
        if not stream_task.done():
            stream_task.cancel()
        try:
            await stream_task
        except (asyncio.CancelledError, Exception):
            pass

    return response


def _route_handlers_for(app: web.Application, path: str) -> dict:
    """Method -> handler for a path registered explicitly (catch-all excluded)."""
    handlers = {}
    for route in app.router.routes():
        if route.method == "*":
            continue
        info = route.resource.get_info()
        canonical = info.get("canonical") or info.get("path") or info.get("formatter")
        if canonical == path:
            handlers[route.method] = route.handler
    return handlers


async def handle_not_found(request: web.Request) -> web.Response:
    path = request.path
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    handlers = _route_handlers_for(request.app, path)
    if handlers:
        method = request.method
        if method in handlers:
            rel = path + (("?" + request.query_string) if request.query_string else "")
            return await handlers[method](request.clone(rel_url=rel))
        allowed = sorted(handlers)
        return web.json_response(
            {
                "error": "method_not_allowed",
                "message": f"Method {method} not allowed for {path}",
                "allowed": allowed,
            },
            status=405,
            headers={"Allow": ", ".join(allowed)},
        )
    return web.json_response(
        {"error": "not_found", "message": f"Path {request.path} not found"},
        status=404,
    )


# ─── TTS handlers ───────────────────────────────────────────

_RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)")


async def _serve_cached_file(request: web.Request, path: Path) -> web.StreamResponse:
    """Stream a cached Ogg Opus file with single-byte-range support."""
    size = path.stat().st_size
    start, end = 0, size - 1
    rng = request.headers.get("Range", "")
    if rng:
        m = _RANGE_RE.match(rng)
        if m:
            a, b = m.group(1), m.group(2)
            if a:
                start = int(a)
            if b:
                end = min(int(b), size - 1)
        if start > end or start >= size:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
    length = end - start + 1

    resp = web.StreamResponse(headers={
        "Content-Type": "audio/ogg; codecs=opus",
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=31536000, immutable",
    })
    if rng:
        resp.set_status(206)
        resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    await resp.prepare(request)
    with open(path, "rb") as f:
        f.seek(start)
        remaining = length
        while remaining > 0:
            chunk = f.read(min(65536, remaining))
            if not chunk:
                break
            await resp.write(chunk)
            remaining -= len(chunk)
    await resp.write_eof()
    return resp


async def _tts_stream(
    request: web.Request,
    req_id: str,
    session_id: str,
    message_id: int,
    voice: str,
    cache_file: Path,
    fut: asyncio.Future,
) -> web.Response:
    """Stream TTS audio to the client while writing it to the cache file.

    The download task feeds every emitted page into a queue; the writer copies
    it into the cache temp file and to the HTTP response. On clean finish the
    temp file is atomically renamed into the cache. Errors before the first
    page return a JSON error; mid-stream failures just cut the response.
    """
    queue: asyncio.Queue = asyncio.Queue()
    meta: dict = {}
    err: Exception | None = None

    def on_page(page: bytes):
        queue.put_nowait(page)

    async def run():
        nonlocal err
        try:
            client = create_client()
            async with _tts_download_lock:
                # Downloads are sequential (one account voice); the voice is
                # switched here, right before this synthesis, when it changed
                # from the previous request. Before the first request the
                # account voice is unknown, so the requested voice is always
                # applied.
                await _ensure_tts_voice(voice)
                meta.update(await tts.download_tts(
                    client, session_id, message_id, voice=voice,
                    on_page=on_page, req_id=req_id,
                    debug=DEBUG or logging.getLogger().isEnabledFor(logging.DEBUG),
                ))
                # The "ready" WS event reports the voice DeepSeek ACTUALLY used
                # for this synthesis. POST /chat/tts/voice answers code 0 even
                # when the switch does not stick, so trust the ready event and
                # remember it: if it differs from the requested voice, the next
                # request will detect the change and try to set the voice again.
                actual = meta.get("voice_id")
                if actual:
                    if actual != voice:
                        rlog(req_id, f"TTS voice MISMATCH: requested '{voice}', "
                                     f"DeepSeek synthesized with '{actual}' — remembering actual")
                    _remember_tts_voice(actual)
        except Exception as e:
            err = e
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(run())
    response = web.StreamResponse(headers={"Content-Type": "audio/ogg; codecs=opus"})
    response.enable_chunked_encoding()
    prepared = False
    total = 0

    tmp = cache_file.with_suffix(".part")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(tmp, "wb") as out:
            while True:
                page = await queue.get()
                if page is None:
                    break
                if not prepared:
                    await response.prepare(request)
                    prepared = True
                out.write(page)
                total += len(page)
                await response.write(page)

        if err is not None:
            if isinstance(err, tts.TtsSynthesisError):
                rlog(req_id, f"TTS cannot voice: {err.error_code}: {err.message}")
                tmp.unlink(missing_ok=True)
                fut.set_result(False)
                if not prepared:
                    return web.json_response(
                        {"error": err.error_code, "message": err.message, "param": None},
                        status=400,
                    )
                return response
            rlog(req_id, f"TTS ERROR after {total} bytes: [{type(err).__name__}] {err}")
            tmp.unlink(missing_ok=True)
            if not prepared:
                fut.set_result(False)
                return web.json_response(
                    {"error": "tts_failed", "message": str(err)}, status=502
                )
            fut.set_result(False)
            await response.write_eof()
            return response

        if total:
            os.replace(tmp, cache_file)
        else:
            tmp.unlink(missing_ok=True)
        await response.write_eof()
        fut.set_result(True)
        rlog(req_id, f"TTS done: mode={meta.get('mode')} frames={meta.get('packets')} "
                     f"bytes={total} cached={cache_file.name}")
        return response
    except asyncio.CancelledError:
        raise
    except Exception as e:
        rlog(req_id, f"TTS CLIENT DISCONNECT: {e}")
        task.cancel()
        try:
            await task
        except Exception:
            pass
        tmp.unlink(missing_ok=True)
        fut.set_result(False)
        if prepared:
            try:
                await response.write_eof()
            except Exception:
                pass
        return response


async def handle_tts(request: web.Request) -> web.Response:
    """POST /v1/audio/tts — voice an existing assistant message.

    Контракт:
        {"chat_session_id": "<id>", "message_index": 0|-1, "voice": "mira"}
    message_index — 0-based номер ассистентского ответа в сессии (только
    assistant-сообщения; регенерации индекс не меняют); минус — с конца.
    Если message_index не указан — озвучивается последний ответ сессии.

    Альтернативы:
        {"chat_session_id": "...", "message_id": <DeepSeek id>}
        {"messages": [OpenAI-история], "voice": "mira"} — сессия и ответ
        восстанавливаются по истории (ответ на последний prompt, если он уже
        в списке, иначе самый свежий); работает только для ответов,
        сгенерированных через этот работающий прокси.
    Ответ — поток Ogg Opus, повторные запросы отдаются из кэша.

    Ошибки: 400 — невалидный запрос, цель не доступна (message_not_voiceable,
    invalid_message_index) или сообщение без текста (no_content — ответ
    состоял только из think-блока); 503 — ответ ещё генерируется
    (message_pending, стоит повторить); 502 — сбой синтеза на стороне DeepSeek.
    """
    req_id = _req_id()
    try:
        body = await request.json()
    except ValueError:
        return web.json_response(
            {"error": "invalid_json", "message": "Request body must be JSON",
             "param": None},
            status=400,
        )
    if not isinstance(body, dict):
        return web.json_response(
            {"error": "invalid_json", "message": "Request body must be a JSON object",
             "param": None},
            status=400,
        )

    voice = body.get("voice", "mira")
    if not isinstance(voice, str) or not voice:
        voice = "mira"

    raw_session = body.get("chat_session_id")
    raw_msg = body.get("message_id")
    message_index = body.get("message_index")
    if message_index is None and "index" in body:
        message_index = body["index"]
    if raw_session and raw_msg is None and message_index is None:
        rlog(req_id, "TTS: no message_index — using newest assistant reply")

    messages_body = body.get("messages")
    if isinstance(messages_body, list) and messages_body:
        try:
            us = _user_messages(messages_body)
            fp = ", ".join(
                f"{m.get('role')}:{hashlib.sha256(json.dumps(m.get('content', ''), ensure_ascii=False).encode()).hexdigest()[:10]}"
                for m in messages_body
            )
            rlog(req_id,
                 f"TTS messages {len(messages_body)} total, {len(us)} user/system, "
                 f"nkey={_hash_messages(us)} pkey={_prefix_key(messages_body)}, "
                 f"index={message_index}, fp=[{fp}]")
        except Exception as exc:
            rlog(req_id, f"TTS: could not fingerprint messages body: {exc}")

    try:
        catalog = await get_tts_voices()
        _validate_voice(voice, catalog["voices"])
    except TtsResolveError as e:
        rlog(req_id, f"TTS resolve error: {e.error_code}: {e.message}")
        return web.json_response(
            {"error": e.error_code, "message": e.message, "param": e.param},
            status=400,
        )
    except Exception as e:
        rlog(req_id, f"TTS: voice catalogue unavailable ({e}) — skipping validation")

    try:
        target = _resolve_tts_target(body)
    except TtsResolveError as e:
        rlog(req_id, f"TTS resolve error: {e.error_code}: {e.message}")
        # message_pending (503) is transient: the reply to the latest prompt is
        # still being generated, so the client should retry — unlike contract
        # errors (400) which mean the request itself is wrong.
        status = 503 if e.error_code == "message_pending" else 400
        return web.json_response(
            {"error": e.error_code, "message": e.message, "param": e.param},
            status=status,
        )
    session_id, message_id = target

    key = hashlib.sha256(
        f"{session_id}:{message_id}:{voice}:v{_TTS_CACHE_VERSION}".encode()
    ).hexdigest()
    cache_file = tts.tts_cache_dir() / f"{key}.ogg"

    if cache_file.exists():
        rlog(req_id, f"TTS CACHE HIT {session_id} msg={message_id} voice={voice} "
                     f"({cache_file.stat().st_size} bytes)")
        return await _serve_cached_file(request, cache_file)

    async with _tts_lock:
        fut = _tts_inflight.get(key)
        if fut is not None and fut.done():
            _tts_inflight.pop(key, None)
            fut = None
        if fut is None:
            fut = asyncio.get_running_loop().create_future()
            _tts_inflight[key] = fut
            owner = True
        else:
            owner = False

    if not owner:
        rlog(req_id, f"TTS DEDUP — waiting for in-flight {key[:8]}")
        try:
            await asyncio.shield(fut)
        except Exception:
            pass
        if cache_file.exists():
            rlog(req_id, f"TTS CACHE HIT after wait {key[:8]}")
            return await _serve_cached_file(request, cache_file)
        return web.json_response(
            {"error": "tts_failed",
             "message": "TTS generation failed on the upstream"}, status=502
        )

    try:
        return await _tts_stream(
            request, req_id, session_id, message_id, voice, cache_file, fut
        )
    finally:
        async with _tts_lock:
            _tts_inflight.pop(key, None)


# ─── OpenAPI schema ────────────────────────────────────────

OPENAPI_SPEC: dict = {
    "openapi": "3.0.3",
    "info": {
        "title": "DeepSeek Free -> OpenAI-compatible Proxy",
        "version": APP_VERSION,
        "description": (
            "Прокси над бесплатной веб-сессией DeepSeek. OpenAI-совместимые "
            "completions плюс нестандартный TTS-эндпоинт для озвучивания "
            "собственных ответов ассистента (DeepSeek умеет синтезировать "
            "только реальные сообщения чата, поэтому произвольный текст "
            "нельзя озвучить)."
        ),
    },
    "servers": [{"url": "/", "description": "Тот же origin, где запущен прокси"}],
    "paths": {
        "/v1/chat/completions": {
            "post": {
                "summary": "Chat completions (OpenAI-совместимый).",
                "responses": {
                    "200": {"description": "SSE stream или JSON-ответ"},
                    "401": {"description": "Требуется авторизация DeepSeek"},
                    "429": {"description": "Запрос уже выполняется"},
                    "500": {"description": "Внутренняя ошибка"},
                },
            }
        },
        "/v1/audio/tts": {
            "post": {
                "summary": "Озвучить существующее ассистентское сообщение.",
                "description": (
                    "Канонический контракт: chat_session_id + message_index. "
                    "Прокси сам отслеживает сообщения по сессии, history "
                    "передавать не нужно. chat_session_id берётся из "
                    "completion-ответа (поле chat_session_id в JSON-ответе "
                    "или заголовок X-Chat-Session-Id у SSE)."
                ),
                "requestBody": {
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/TtsRequest"}
                        }
                    },
                },
                "responses": {
                    "200": {
                        "description": "Оgg Opus-аудио поток (audio/ogg)",
                        "content": {
                            "audio/ogg; codecs=opus": {
                                "schema": {"type": "string", "format": "binary"}
                            }
                        },
                    },
                    "400": {"$ref": "#/components/responses/TtsError"},
                    "405": {"description": "Только POST"},
                    "503": {"description": (
                        "The reply to the latest prompt is still being generated "
                        "(error: message_pending) — transient; the client should "
                        "retry the same request."
                    )},
                    "502": {"description": (
                        "Ошибка синтеза на стороне DeepSeek "
                        "(error: tts_failed). Частая причина: "
                        "voice_unsupported_language — текст ответа на языке, "
                        "которого нет в languages выбранного голоса; клиенту "
                        "стоит выбрать голос из пересечения languages голоса и "
                        "языка текста."
                    )},
                },
            }
        },
        "/v1/audio/voices": {
            "get": {
                "summary": "Список поддерживаемых TTS-голосов.",
                "description": (
                    "Каталог голосов DeepSeek, загружается один раз на "
                    "сессию и кэшируется. voice в /v1/audio/tts должен "
                    "принадлежать этому списку."
                ),
                "responses": {
                    "200": {
                        "description": "Список голосов",
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/VoicesList"}
                            }
                        },
                    },
                    "401": {"description": "Требуется авторизация DeepSeek"},
                    "502": {"description": "Каталог не удалось получить с DeepSeek"},
                },
            }
        },
        "/v1/models": {
            "get": {
                "summary": "Список доступных моделей.",
                "responses": {
                    "200": {
                        "description": "OpenAI-совместимый список моделей",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            },
        },
        "/health": {
            "get": {
                "summary": "Статус сервера.",
                "responses": {
                    "200": {
                        "description": "status + version + состояние авторизации",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            },
        },
        "/openapi.json": {
            "get": {
                "summary": "Эта схема.",
                "responses": {
                    "200": {
                        "description": "Эта OpenAPI-схема",
                        "content": {"application/json": {"schema": {"type": "object"}}},
                    }
                },
            },
        },
    },
    "components": {
        "schemas": {
            "TtsRequest": {
                "type": "object",
                "required": [],
                "description": (
                    "Озвучивание ассистентского ответа сессии DeepSeek.\n"
                    "Требуется chat_session_id или messages: id сессии из "
                    "completion-ответа, либо полная OpenAI-история messages — "
                    "тогда сессия и нужный ответ восстанавливаются по истории "
                    "(только ответы, сгенерированные через этот работающий "
                    "прокси).\n"
                    "message_index необязателен: без него озвучивается "
                    "последний ответ сессии; 0-based номер — конкретный ответ "
                    "(только assistant-сообщения; регенерации индекс не "
                    "меняют); отрицательные значения считаются с конца.\n"
                    "Вместо message_index можно передать message_id (виден в "
                    "отладке). Озвучивать можно только ответы, "
                    "сгенерированные DeepSeek через этот прокси."
                ),
                "properties": {
                    "chat_session_id": {
                        "type": "string",
                        "description": "DeepSeek session id из completion-ответа "
                        "(нужен, если не передан messages).",
                    },
                    "messages": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "OpenAI-сообщения как в "
                        "/v1/chat/completions — альтернатива chat_session_id. "
                        "Сессия и ассистентский ответ восстанавливаются по "
                        "истории: озвучивается ответ на последний prompt "
                        "списка, если он уже в истории (список заканчивается "
                        "assistant/tool), иначе самый свежий ответ сессии. "
                        "message_index при messages нумерует assistant-"
                        "сообщения СПИСКА (0-based) — это работает и после "
                        "перезапуска прокси: прокси записывает ответы с "
                        "момента запуска и выравнивает хвост истории по ключам "
                        "поворотов; более ранние ответы недоступны "
                        "(message_not_voiceable). message_id уточняет цель "
                        "внутри найденной сессии. Если на ключ этой истории "
                        "идёт живая генерация — 503 message_pending (временная "
                        "ошибка, клиенту стоит повторить запрос).",
                    },
                    "message_index": {
                        "type": "integer",
                        "default": -1,
                        "description": "0-based номер ассистентского ответа; "
                        "без него — последний ответ (-1 = самый свежий). При "
                        "chat_session_id — номер среди записанных прокси "
                        "ответов сессии; при messages — номер среди "
                        "assistant-сообщений переданного списка.",
                    },
                    "message_id": {
                        "type": "integer",
                        "description": "(advanced) Идентификатор ответа внутри "
                        "DeepSeek; десятичная строка цифр тоже принимается, "
                        "прочее — ошибка invalid_message_id.",
                    },
                    "voice": {
                        "type": "string",
                        "default": "mira",
                        "description": "Голос синтеза. Должен входить в каталог "
                        "GET /v1/audio/voices (загружается один раз на сессию); "
                        "неизвестный голос — ошибка invalid_voice. Также должен "
                        "поддерживать язык озвучиваемого текста — см. languages "
                        "голоса в каталоге (иначе 502 "
                        "voice_unsupported_language). Голос применяется к "
                        "аккаунту DeepSeek перед первой озвучкой и "
                        "запоминается в процессе.",
                    },
                },
            },
            "Voice": {
                "type": "object",
                "properties": {
                    "voice_id": {"type": "string"},
                    "name": {"type": "string", "description": "Английское имя"},
                    "gender": {"type": "string", "enum": ["male", "female"]},
                    "languages": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Коды языков (ISO 639-1, плюс yue) этого "
                        "голоса. Голос озвучивает только текст на этих языках: "
                        "несовместимый язык даёт 502 с message "
                        "voice_unsupported_language.",
                    },
                    "is_default": {"type": "boolean"},
                    "description": {"type": "string"},
                },
            },
            "VoicesList": {
                "type": "object",
                "description": (
                    "Каталог голосов DeepSeek. default_voice_id — голос по "
                    "умолчанию DeepSeek; current_voice_id — голос, выбранный "
                    "в аккаунте DeepSeek (состояние аккаунта), на запросы с "
                    "явным voice не влияет — синтез использует переданный voice."
                ),
                "properties": {
                    "object": {"type": "string"},
                    "default_voice_id": {"type": "string", "nullable": True},
                    "current_voice_id": {
                        "type": "string",
                        "nullable": True,
                        "description": "Голос, выбранный в аккаунте DeepSeek. "
                        "На запросы /v1/audio/tts с явным voice не влияет, но "
                        "показывает, каким голосом синтез шёл бы без voice.",
                    },
                    "data": {"type": "array", "items": {"$ref": "#/components/schemas/Voice"}},
                },
            },
            "Error": {
                "type": "object",
                "properties": {
                    "error": {"type": "string", "description": "Машинный код ошибки"},
                    "message": {"type": "string"},
                    "param": {"type": "string", "nullable": True},
                },
            },
        },
        "responses": {
            "TtsError": {
                "description": (
                    "Контрактная ошибка. error ∈ "
                    "{invalid_chat_session_id, invalid_message_index, "
                    "invalid_message_id, invalid_voice, "
                    "message_not_voiceable, message_pending, no_content}. "
                    "message_pending приходит со статусом 503 и значит, что "
                    "ответ на последний prompt ещё генерируется — запрос "
                    "корректен, его надо повторить. no_content — цель найдена, "
                    "но в ответе нет текста для озвучки (только think-блок). "
                    "Ошибка синтеза приходит со "
                    "статусом 502 как error=tts_failed; message="
                    "voice_unsupported_language означает, что текст ответа на "
                    "языке, которого нет в languages выбранного голоса."
                ),
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/Error"}
                    }
                },
            },
        },
    },
}


async def handle_openapi(request: web.Request) -> web.Response:
    return web.json_response(OPENAPI_SPEC)


async def handle_voices(request: web.Request) -> web.Response:
    """GET /v1/audio/voices — TTS voice catalogue (cached per session)."""
    req_id = _req_id()
    try:
        catalog = await get_tts_voices()
    except AuthError as e:
        return web.json_response(
            {"error": "auth_required", "message": str(e)}, status=401
        )
    except Exception as e:
        rlog(req_id, f"TTS voices failed: {e}")
        return web.json_response(
            {"error": "upstream_error", "message": str(e)}, status=502
        )
    return web.json_response(
        {
            "object": "list",
            "default_voice_id": catalog.get("default_voice_id"),
            "current_voice_id": catalog.get("current_voice_id"),
            "data": _voice_entries(catalog["voices"]),
        }
    )


# ─── CORS middleware ───────────────────────────────────────

@web.middleware
async def cors_middleware(request, handler):
    if request.method == "OPTIONS":
        resp = web.Response(status=204)
    else:
        try:
            resp = await handler(request)
        except web.HTTPException as ex:
            resp = ex
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization"
    resp.headers["Access-Control-Expose-Headers"] = "X-Chat-Session-Id"
    resp.headers["Access-Control-Max-Age"] = "86400"
    path = request.path
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    allowed = [m for m in _route_handlers_for(request.app, path)]
    if allowed:
        resp.headers["Access-Control-Allow-Methods"] = ", ".join(allowed + ["OPTIONS"])
    else:
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    return resp


def build_app(port: int) -> web.Application:
    app = web.Application(middlewares=[cors_middleware], client_max_size=0)
    app["port"] = port

    app.router.add_route("GET", "/v1/models", handle_models)
    app.router.add_route("GET", "/health", handle_health)
    app.router.add_route("GET", "/", handle_health)
    app.router.add_route("GET", "/openapi.json", handle_openapi)
    app.router.add_route("POST", "/v1/chat/completions", handle_chat)
    app.router.add_route("POST", "/v1/audio/tts", handle_tts)
    app.router.add_route("GET", "/v1/audio/voices", handle_voices)
    app.router.add_route("*", "/{path:.*}", handle_not_found)
    return app


# ─── Main ─────────────────────────────────────────────────

async def run_server(port: int, host: str):
    app = build_app(port)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()

    proxy_info = get_proxy_info()
    proxy_line = (
        f"SOCKS5:  {proxy_info['host']}:{proxy_info['port']}"
        + (" (auth)" if proxy_info["hasAuth"] else "")
        if proxy_info
        else "SOCKS5:  off"
    )

    try:
        print(f"""
╔══════════════════════════════════════════════════╗
║     DeepSeek Free -> OpenAI Proxy                ║
║══════════════════════════════════════════════════║
║  Port:    {str(port):<39}║
║  Host:    {host:<39}║
║  {proxy_line:<48}║
║══════════════════════════════════════════════════║
║  POST http://localhost:{port}/v1/chat/completions ║
║  POST http://localhost:{port}/v1/audio/tts        ║
║  GET  http://localhost:{port}/v1/audio/voices     ║
║  GET  http://localhost:{port}/v1/models           ║
║  GET  http://localhost:{port}/openapi.json        ║
║  GET  http://localhost:{port}/health              ║
╚══════════════════════════════════════════════════╝
        """)
    except UnicodeEncodeError:
        safe_line = proxy_line.encode("ascii", "replace").decode()
        print(f"""
+--------------------------------------------------+
|     DeepSeek Free -> OpenAI Proxy                |
+--------------------------------------------------+
|  Port:    {str(port):<39}|
|  Host:    {host:<39}|
|  {safe_line:<48}|
+--------------------------------------------------+
|  POST http://localhost:{port}/v1/chat/completions |
|  POST http://localhost:{port}/v1/audio/tts        |
|  GET  http://localhost:{port}/v1/audio/voices     |
|  GET  http://localhost:{port}/v1/models           |
|  GET  http://localhost:{port}/openapi.json        |
|  GET  http://localhost:{port}/health              |
+--------------------------------------------------+
        """)

    try:
        await init_auth()
        print("\nСервер готов к работе!\n")
    except Exception as e:
        print(f"\nАвторизация не загружена: {e}")
        print("   Выполни: python server.py --login\n")

    try:
        while True:
            await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await runner.cleanup()


async def validate_and_login():
    saved = read_saved_auth()
    if saved:
        auth["cookieHeader"] = saved["cookieHeader"]
        auth["token"] = saved["token"]
        print("[auth] Загружена сохранённая авторизация, проверяю...")
        try:
            client = create_client()
            await client.create_session()
            print("[auth] Токен валиден")
            return
        except AuthError:
            print("[auth] Токен истёк, открываю окно логина...")
        except Exception as e:
            print(f"[auth] Ошибка проверки: {e}, открываю окно логина...")

    result = await login_and_save_auth()
    auth["cookieHeader"] = result["cookieHeader"]
    auth["token"] = result["token"]
    print("[auth] Авторизация получена")


def main():
    global default_thinking, default_search
    args = parse_args()

    _log_setup(DEBUG or args.debug)

    default_thinking = not args.no_thinking
    default_search = not args.no_search

    if args.proxy:
        os.environ["SOCKS5_PROXY"] = args.proxy

    if args.manual:
        print_manual_instructions()
        return

    if args.import_cookies:
        cookies_file, token_str = args.import_cookies
        try:
            import_cookies(cookies_file, token_str)
            print("Импорт готов. Запускай: python server.py")
        except Exception as e:
            print(f"Ошибка: {e}", file=sys.stderr)
            sys.exit(1)
        return

    if args.connect is not None:
        try:
            asyncio.run(connect_to_running_chrome(args.connect))
            print("Подключение готово. Запускай: python server.py")
        except Exception as e:
            print(f"Ошибка: {e}", file=sys.stderr)
            sys.exit(1)
        return

    if args.login:
        asyncio.run(init_auth(force_login=True))
        return

    port = args.port or int(__import__("os").environ.get("PORT", "18632"))
    host = args.host or __import__("os").environ.get("HOST", "0.0.0.0")
    asyncio.run(run_server(port, host))


if __name__ == "__main__":
    main()
