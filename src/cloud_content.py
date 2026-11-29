"""Bounded attachment and link handling for an authorized Telegram message."""

import asyncio
import sys
from contextlib import suppress
from io import BytesIO
from urllib.parse import urlsplit
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

from fastmcp.exceptions import ToolError
from fastmcp.utilities.types import File, Image
from PIL import Image as PillowImage
from telethon import helpers
from telethon.tl.functions.messages import TranscribeAudioRequest
from telethon.tl.types import (
    MessageEntityTextUrl,
    MessageEntityUrl,
    PageBlockEmbed,
    TextPlain,
    TextUrl,
)

MAX_ATTACHMENT = 2 * 1024 * 1024
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def message_body(row):
    plain = getattr(row, "message", "") or ""
    links, fragments = [], []

    def add_url(value):
        try:
            if (isinstance(value, str) and 0 < len(value) <= 2048 and not any(c.isspace() for c in value)
                    and urlsplit(value).scheme in {"http", "https"} and urlsplit(value).hostname
                    and value not in links and len(links) < 30):
                links.append(value)
        except ValueError:
            pass

    surrogate = helpers.add_surrogate(plain)
    for entity in getattr(row, "entities", None) or ():
        if isinstance(entity, MessageEntityTextUrl):
            add_url(entity.url)
        elif isinstance(entity, MessageEntityUrl):
            add_url(helpers.del_surrogate(surrogate[entity.offset:entity.offset + entity.length]))

    stack = [getattr(row, "rich_message", None)]
    for _ in range(1500):
        if not stack:
            break
        node = stack.pop()
        if isinstance(node, (TextUrl, PageBlockEmbed)):
            add_url(node.url)
        if isinstance(node, TextPlain):
            fragments.append(node.text)
            continue
        for field in reversed(("blocks", "items", "texts", "text", "title", "caption", "credit", "author", "cells", "rows")):
            child = getattr(node, field, None)
            if isinstance(child, list):
                stack.extend(reversed(child[:1500]))
            elif child is not None and not isinstance(child, (str, int, bytes)):
                stack.append(child)
    return (plain or " ".join(fragments))[:1500], links


def attachment_kind(row):
    if getattr(row, "voice", None):
        return "voice"
    if getattr(row, "photo", None):
        return "image"
    mime = getattr(getattr(row, "document", None), "mime_type", "")
    return {
        "application/pdf": "pdf", DOCX: "docx",
        "image/jpeg": "image", "image/png": "image", "image/webp": "image",
    }.get(mime)


def docx_text(raw):
    try:
        with ZipFile(BytesIO(raw)) as package:
            info = package.getinfo("word/document.xml")
            if info.file_size > MAX_ATTACHMENT:
                return None
            with package.open(info) as part:
                content = part.read(MAX_ATTACHMENT + 1)
        if len(content) > MAX_ATTACHMENT:
            return None
        xml = content.decode("utf-8-sig")
        if "<!DOCTYPE" in xml.upper() or "<!ENTITY" in xml.upper():
            return None
        document = ElementTree.fromstring(xml)
    except (BadZipFile, KeyError, ValueError, RuntimeError, ElementTree.ParseError):
        return None
    return "\n".join(
        "".join(paragraph.itertext()) for paragraph in document.iterfind(".//{*}p")
    ).strip()[:16000]


def thumbnail(raw):
    with PillowImage.open(BytesIO(raw), formats=("JPEG", "PNG", "WEBP")) as photo:
        if photo.width * photo.height > 16_000_000:
            raise ValueError
        photo.thumbnail((1200, 1200))
        output = BytesIO()
        photo.convert("RGB").save(output, format="JPEG", quality=80)
        return output.getvalue()


async def pdf_text(raw):
    pipe = asyncio.subprocess.PIPE
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "src.cloud_pdf", stdin=pipe, stdout=pipe,
        stderr=asyncio.subprocess.DEVNULL, env={"PYTHONUTF8": "1"},
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(raw), timeout=5)
        return out.decode() if process.returncode == 0 else ""
    except TimeoutError:
        return ""
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def open_attachment(client, peer, message_id):
    row = await client.get_messages(peer, ids=message_id)
    if not row or row.id != message_id:
        raise ToolError("Сообщение не найдено.")
    kind = attachment_kind(row)
    if not kind:
        raise ToolError("Доступны голосовые, изображения, PDF и DOCX.")
    if getattr(row, "noforwards", False) or getattr(await client.get_entity(peer), "noforwards", False):
        raise ToolError("Для этого вложения Telegram ограничил сохранение.")
    if kind == "voice":
        voice = await client(TranscribeAudioRequest(peer, message_id))
        return ["Telegram ещё готовит расшифровку." if voice.pending else (voice.text or "Расшифровка недоступна.")]
    file = getattr(row, "file", None)
    size = getattr(file, "size", None)
    if not size or size > MAX_ATTACHMENT:
        raise ToolError("Размер вложения должен быть известен и не превышать 2 МиБ.")
    raw = await client.download_media(row, file=bytes)
    if not raw or len(raw) > MAX_ATTACHMENT:
        raise ToolError("Вложение пустое или превышает 2 МиБ.")
    if kind == "docx":
        text = await asyncio.to_thread(docx_text, raw)
        return [text or "В DOCX нет доступного текста."]  # noqa: RUF001
    if kind == "pdf":
        if not raw.startswith(b"%PDF-"):
            raise ToolError("Telegram вернул некорректный PDF.")
        text = await pdf_text(raw)
        if text:
            return [text]
        return [File(data=raw, format="pdf", name="document.pdf").to_resource_content()]
    try:
        return [Image(data=await asyncio.to_thread(thumbnail, raw), format="jpeg").to_image_content()]
    except (OSError, ValueError, PillowImage.DecompressionBombError):
        raise ToolError("Не удалось открыть изображение.") from None  # noqa: RUF001
