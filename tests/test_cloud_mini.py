import hmac
import json
import secrets
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from src.cloud_bot import message
from src.cloud_mini import telegram_identity
from src.cloud_slot_backend import SlotTelegram
from src.cloud_slots import Slots


def signed(credential, timestamp):
    fields = {"auth_date": str(timestamp), "user": json.dumps({"id": 123})}
    secret = hmac.digest(b"WebAppData", credential.encode(), "sha256")
    data = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    return urlencode({**fields, "hash": hmac.digest(secret, data.encode(), "sha256").hex()})


def test_bad_and_expired_init_data():
    credential = secrets.token_urlsafe(32)
    valid = signed(credential, 5000)
    assert telegram_identity(valid, credential, 5300) == (123, "")
    with pytest.raises(ValueError):
        telegram_identity(valid.replace("123", "456"), credential, 5100)
    with pytest.raises(ValueError):
        telegram_identity(valid, credential, 5301)
    with pytest.raises(ValueError):
        telegram_identity(valid, credential, 4999)


@pytest.mark.asyncio
async def test_bot_sends_machine_url_and_human_button(tmp_path):
    slots = Slots(tmp_path / "slots.sqlite3", 1)
    with slots.db(write=True) as db:
        assert slots.claim(db, 123) == 1
    sent = []

    async def bot(method, payload):
        sent.append((method, payload))

    await message(bot, slots, 999, "test_bot", "https://login.example",
                  "https://mcp.example/mcp", {"message": {
                      "chat": {"type": "private", "id": 123},
                      "from": {"id": 123}, "text": "/start",
                  }})
    method, payload = sent.pop()
    assert method == "sendMessage"
    assert "https://mcp.example/mcp" in payload["text"]
    button = payload["reply_markup"]["inline_keyboard"][0][0]
    assert button["web_app"]["url"] == "https://login.example/app"


@pytest.mark.asyncio
async def test_login_resumes_without_writing_credentials(tmp_path):
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    phone = "+" + "1" * 12
    client = SimpleNamespace(
        connect=lambda: None,
        disconnect=lambda: None,
    )

    async def connect():
        pass

    async def disconnect():
        pass

    async def send_code_request(phone):
        assert phone == "+" + "1" * 12
        return SimpleNamespace(phone_code_hash="fixture")

    client.connect = connect
    client.disconnect = disconnect
    client.send_code_request = send_code_request
    telegram.client = lambda *args: client
    assert await telegram.configure(key, 123, "status", None) == {"step": "phone"}
    assert await telegram.configure(key, 123, "phone", phone) == {"step": "code"}
    assert await telegram.configure(key, 123, "status", None) == {"step": "code"}
    assert not telegram.encrypted.path.exists()
    telegram.expire(telegram.pending)
    assert telegram.pending is None


@pytest.mark.asyncio
async def test_telegram_account_must_match(tmp_path):
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    calls = []

    class FakeClient:
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def sign_in(self, **data):
            return SimpleNamespace(id=456)

        async def get_me(self):
            return SimpleNamespace(id=456)

        async def log_out(self):
            calls.append("logout")

    telegram.pending = {"user": 123, "client": FakeClient(), "step": "code",
                        "phone": "fixture", "phone_hash": "fixture"}
    result = await telegram.configure(secrets.token_bytes(32), 123, "code", "12345")
    assert result["step"] == "phone"
    assert calls == ["logout"]
    assert telegram.pending is None
    assert not telegram.encrypted.path.exists()


@pytest.mark.asyncio
async def test_password_failure_and_expired_login_are_distinct(tmp_path, monkeypatch):
    from starlette.requests import Request
    from telethon.errors import PasswordHashInvalidError

    from src.cloud_secure import encode

    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    expired = await telegram.configure(key, 123, "password", "unused")
    assert expired["step"] == "phone"
    assert "истекло" in expired["error"]

    async def bad_password(*args):
        raise PasswordHashInvalidError(request=None)

    monkeypatch.setattr(telegram, "configure", bad_password)
    body = json.dumps({"action": "password", "user_id": 123, "value": "fictional"}).encode()

    async def receive():
        return {"type": "http.request", "body": body}

    request = Request({"type": "http", "method": "POST", "path": "/setup",
                       "headers": [(b"x-cloud-session-key", encode(key).encode())]}, receive)
    response = await telegram.configuration(request)
    assert response.status_code == 400
    assert "Telegram не принял пароль" in response.body.decode()
    assert b"fictional" not in response.body


@pytest.mark.asyncio
async def test_successful_login_is_saved_before_flood_wait(tmp_path, monkeypatch):
    from starlette.requests import Request
    from telethon.errors import FloodWaitError

    from src.cloud_secure import encode

    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    calls = []

    class FakeClient:
        session = SimpleNamespace(save=lambda: "fictional-session")

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def sign_in(self, **data):
            calls.append("sign_in")
            return SimpleNamespace(id=123)

        async def get_dialogs(self, **kwargs):
            assert telegram.state(key)["session"] == "fictional-session"
            calls.append("dialogs")
            raise FloodWaitError(request=None, capture=121)

    client = FakeClient()
    telegram.pending = {"user": 123, "client": client, "step": "password"}
    body = json.dumps({"action": "password", "user_id": 123, "value": "fictional"}).encode()

    async def receive():
        return {"type": "http.request", "body": body}

    request = Request({"type": "http", "method": "POST", "path": "/setup",
                       "headers": [(b"x-cloud-session-key", encode(key).encode())]}, receive)
    response = await telegram.configuration(request)
    result = json.loads(response.body)
    assert response.status_code == 200 and result["step"] == "authenticated"
    assert b"fictional-session" not in telegram.encrypted.path.read_bytes()
    assert (await telegram.configure(key, 123, "status", None))["step"] == "authenticated"
    with pytest.raises(ValueError):
        await telegram.configure(key, 123, "password", "fictional")
    assert calls == ["sign_in"]
    restarted = SlotTelegram(telegram.encrypted.path, 1)
    assert (await restarted.configure(key, 123, "status", None))["step"] == "authenticated"
    telegram.client = lambda *args: client
    result = await telegram.configure(key, 123, "edit", None)
    assert result["step"] == "chats" and "121 сек" in result["notice"]
    result = await telegram.configure(key, 123, "more", [])
    assert "сек" in result["notice"] and calls == ["sign_in", "dialogs"]


@pytest.mark.asyncio
async def test_chat_choices_are_paged_and_selection_survives(tmp_path):
    from telethon.errors import FloodWaitError
    from telethon.tl.types import InputPeerUser

    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 123, "session": "fixture", "peers": {}}).encode())
    calls = []

    class FakeClient:
        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def get_dialogs(self, limit, **kwargs):
            assert limit == 50
            start = kwargs.get("offset_id", 0)
            calls.append(start)
            if start == 50 and calls.count(50) == 1:
                raise FloodWaitError(request=None, capture=60)
            return [SimpleNamespace(id=i, name=f"Чат {i}", input_entity=InputPeerUser(i, 7),
                                    message=SimpleNamespace(id=i), date=None)
                    for i in range(start + 1, min(start + 51, 121))]

    telegram.client = lambda *args: FakeClient()
    first = await telegram.configure(key, 123, "edit", None)
    assert len(first["choices"]) == 50 and first["has_more"]
    limited = await telegram.configure(key, 123, "more", ["1"])
    assert len(limited["choices"]) == 50 and "60 сек" in limited["notice"]
    await telegram.configure(key, 123, "more", ["1"])
    assert calls == [0, 50]
    telegram.pending["retry_at"] = 0
    second = await telegram.configure(key, 123, "more", ["1"])
    assert len(second["choices"]) == 100 and second["selected"] == ["1"]
    third = await telegram.configure(key, 123, "more", ["1", "51"])
    assert len(third["choices"]) == 120 and not third["has_more"]
    assert third["selected"] == ["1", "51"] and calls == [0, 50, 50, 100]
    assert await telegram.configure(key, 123, "chats", ["1", "51"]) == {"step": "connected"}
    assert set(telegram.state(key)["peers"]) == {"1", "51"}
    assert "Чат".encode() not in telegram.encrypted.path.read_bytes()


@pytest.mark.asyncio
async def test_flood_wait_inside_telethon_post_login_saves_session(tmp_path):
    from telethon.errors import FloodWaitError

    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)

    class FakeClient:
        session = SimpleNamespace(save=lambda: "fictional-session")
        _authorized = False
        _mb_entity_cache = SimpleNamespace(self_id=None)

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def sign_in(self, **data):
            self._authorized = True
            self._mb_entity_cache.self_id = 123
            raise FloodWaitError(request=None, capture=121)

    telegram.pending = {"user": 123, "client": FakeClient(), "step": "password"}
    with pytest.raises(FloodWaitError):
        await telegram.configure(key, 123, "password", "fictional")
    assert telegram.state(key)["session"] == "fictional-session"
    assert telegram.pending["step"] == "authenticated"
    with pytest.raises(ValueError):
        await telegram.configure(key, 123, "password", "fictional")


@pytest.mark.asyncio
async def test_post_login_flood_wait_for_wrong_account_is_not_saved(tmp_path):
    from telethon.errors import FloodWaitError

    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    calls = []

    class FakeClient:
        _authorized = True
        _mb_entity_cache = SimpleNamespace(self_id=456)

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def sign_in(self, **data):
            raise FloodWaitError(request=None, capture=121)

        async def log_out(self):
            calls.append("logout")

    telegram.pending = {"user": 123, "client": FakeClient(), "step": "password"}
    result = await telegram.configure(key, 123, "password", "fictional")
    assert result["step"] == "phone" and calls == ["logout"]
    assert telegram.pending is None and not telegram.encrypted.path.exists()


@pytest.mark.asyncio
async def test_delete_logs_out_and_erases_session(tmp_path, monkeypatch):
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 123, "session": "fixture", "peers": {}}).encode())
    calls = []

    class FakeClient:
        async def log_out(self):
            calls.append("logout")
            return True

    async def network(state, operation):
        return await operation(FakeClient())

    monkeypatch.setattr(telegram, "run", network)
    assert await telegram.configure(key, 123, "delete", None) == {"step": "deleted"}
    assert calls == ["logout"]
    assert not telegram.encrypted.path.exists()
