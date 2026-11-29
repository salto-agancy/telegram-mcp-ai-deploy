import secrets
from base64 import b64encode
from datetime import UTC, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from fastmcp.exceptions import ToolError
from PIL import Image
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from telethon import utils
from telethon.tl.functions.messages import SendMessageRequest, TranscribeAudioRequest
from telethon.tl.types import (
    InputPeerChannel,
    MessageEntityTextUrl,
    PageBlockParagraph,
    RichMessage,
    TextPlain,
    TextUrl,
)

from src.cloud_content import DOCX, docx_text, message_body, pdf_text
from src.cloud_folder_acl import folder_fingerprint
from src.cloud_slot_backend import SlotTelegram
from tests.test_cloud_folders import folder


def sample_docx(body=None):
    content = BytesIO()
    with ZipFile(content, "w") as package:
        package.writestr("word/document.xml", body or "<d><p><r><t>Hello</t></r></p></d>")
    return content.getvalue()


@pytest.mark.asyncio
async def test_links_and_documents_preserve_content():
    rich = RichMessage([PageBlockParagraph(TextUrl(TextPlain("Details"), "https://example.org/p", 0))], [], [])
    assert message_body(SimpleNamespace(rich_message=rich)) == ("Details", ["https://example.org/p"])
    entity = MessageEntityTextUrl(0, 4, "https://example.org/q")
    assert message_body(SimpleNamespace(message="Help", entities=[entity])) == ("Help", ["https://example.org/q"])
    assert docx_text(sample_docx()) == "Hello"
    assert docx_text(sample_docx('<!DOCTYPE d [<!ENTITY t "hidden">]><d>&t;</d>')) is None
    assert await pdf_text(b"%PDF-1.4\ntruncated") == ""
    writer = PdfWriter()
    page = writer.add_blank_page(100, 100)
    name = NameObject
    page[name("/Resources")] = DictionaryObject({
        name("/Font"): DictionaryObject({name("/F"): DictionaryObject({
            name("/Subtype"): name("/Type1"), name("/BaseFont"): name("/Helvetica"),
        })}),
    })
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F 10 Tf 12 40 Td (PDF fixture) Tj ET")
    page[name("/Contents")] = writer._add_object(stream)
    raw = BytesIO()
    writer.write(raw)
    assert "PDF fixture" in await pdf_text(raw.getvalue())


@pytest.mark.asyncio
async def test_explicit_folder_members_do_not_depend_on_recent_dialogs(tmp_path, monkeypatch):
    peer = InputPeerChannel(31, 12)
    selected = folder()
    selected.include_peers = [peer]
    slot = SlotTelegram(tmp_path / "state.aes", 1)
    key = secrets.token_bytes(32)
    slot.save_state(key, {"user": 1, "session": "fixture", "peers": {},
                          "folders": {"2": folder_fingerprint(selected)}})

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[selected])

        async def get_entity(self, value):
            assert value == peer
            return peer

        async def get_dialogs(self, **kwargs):
            raise AssertionError("static folder must use its pinned and included peers")

    async def run(state, action):
        return await action(Client())

    monkeypatch.setattr(slot, "run", run)
    result = await slot.configure(key, 1, "browse", "2")
    assert result["folder"]["enabled"] and result["chats"][0]["enabled"]
    assert result["chats"][0]["via"] == ["Тест"]
    assert result["chats"][0]["id"] == str(utils.get_peer_id(peer))
    assert not result["more"]


@pytest.fixture
def allowed_slot(tmp_path, monkeypatch):
    peer = InputPeerChannel(31, 12)
    chat_id = utils.get_peer_id(peer)
    slot = SlotTelegram(tmp_path / "state.aes", 1)
    key = secrets.token_bytes(32)
    state = {"user": 1, "session": "fixture", "peers": {str(chat_id): b64encode(bytes(peer)).decode()}}
    slot.save_state(key, state)
    return slot, key, peer, chat_id


@pytest.mark.asyncio
async def test_attachments_check_acl_and_open_only_selected_message(allowed_slot, monkeypatch):
    slot, key, peer, chat_id = allowed_slot
    pdf = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(pdf)
    photo = BytesIO()
    Image.new("RGB", (80, 30)).save(photo, format="PNG")
    calls = []
    data = [b"", photo.getvalue(), pdf.getvalue(), sample_docx()]
    media = [
        {"voice": True},
        {"photo": True},
        {"document": SimpleNamespace(mime_type="application/pdf")},
        {"document": SimpleNamespace(mime_type=DOCX)},
    ]

    class Client:
        async def get_messages(self, target, *, ids):
            assert target == peer
            calls.append(ids)
            return SimpleNamespace(id=ids, file=SimpleNamespace(size=len(data[ids-1])), **media[ids-1])

        async def get_entity(self, target):
            return peer

        async def __call__(self, request):
            assert isinstance(request, TranscribeAudioRequest) and request.msg_id == 1
            return SimpleNamespace(text="Transcript text", pending=False)

        async def download_media(self, message, file):
            return data[message.id - 1]

    async def run(state, action):
        return await action(Client())

    monkeypatch.setattr(slot, "run", run)
    with pytest.raises(ToolError):
        await slot.attachment(key, 42, 1)
    assert not calls
    assert await slot.attachment(key, chat_id, 1) == ["Transcript text"]
    assert (await slot.attachment(key, chat_id, 2))[0].type == "image"
    assert (await slot.attachment(key, chat_id, 3))[0].resource.mimeType == "application/pdf"
    assert await slot.attachment(key, chat_id, 4) == ["Hello"]


@pytest.mark.asyncio
async def test_writes_require_app_and_chat_permission_and_confirmation(allowed_slot, monkeypatch):
    slot, key, peer, chat_id = allowed_slot
    ref = secrets.token_urlsafe(24)
    calls = []

    class Client:
        async def get_entity(self, target):
            return peer

        async def __call__(self, request):
            assert isinstance(request, SendMessageRequest)
            assert request.peer == peer
            calls.append(request)

    async def run(state, action):
        return await action(Client())

    monkeypatch.setattr(slot, "run", run)

    def set_mode(mode):
        state = slot.state(key)
        state["delivery"] = {str(chat_id): mode}
        slot.save_state(key, state)
        return state

    with pytest.raises(ToolError):
        await slot.delivery.record(key, ref, chat_id, "Text", "operation1", None)
    set_mode("confirm")
    with pytest.raises(ToolError):
        await slot.delivery.record(key, None, chat_id, "Text", "operation1", None)
    request = await slot.delivery.record(key, ref, chat_id, "Text", "operation1", None)
    assert request["status"] == "awaiting_confirmation" and not calls
    assert await slot.delivery.record(key, ref, chat_id, "Text", "operation1", None) == request
    value = {"id": request["proposal"], "writers": [ref]}
    set_mode("read")
    assert "error" in await slot.configure(key, 1, "approve_delivery", value)
    assert not calls
    set_mode("draft")
    draft = await slot.delivery.record(key, ref, chat_id, "Draft", "operation2", None)
    assert draft["status"] == "draft"
    assert "error" in await slot.configure(key, 1, "approve_delivery", {"id": draft["proposal"], "writers": [ref]})
    set_mode("schedule")
    scheduled = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    request = await slot.delivery.record(key, ref, chat_id, "Scheduled", "operation3", scheduled)
    result = await slot.configure(key, 1, "approve_delivery", {"id": request["proposal"], "writers": [ref]})
    assert result["delivered"] == "schedule" and calls[-1].schedule_date.isoformat() == scheduled
    assert calls[-1].message == "Scheduled"
    set_mode("direct")
    assert await slot.delivery.record(key, ref, chat_id, "Immediate", "operation4", None) == {"status": "sent"}
    assert len(calls) == 2 and calls[-1].message == "Immediate"
