"""Read-only Telegram tools for a slot whose key arrives with each request."""

import asyncio
import json
import math
import os
import re
import secrets
import time
from base64 import b64decode, b64encode
from contextlib import suppress
from typing import Annotated

from cryptography.exceptions import InvalidTag
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from telethon import TelegramClient, utils
from telethon.errors import (
    FloodWaitError,
    PasswordHashInvalidError,
    RPCError,
    SessionPasswordNeededError,
    UnauthorizedError,
)
from telethon.extensions import BinaryReader
from telethon.sessions import StringSession
from telethon.tl.functions.messages import GetDialogFiltersRequest
from telethon.tl.types import (
    ChannelForbidden,
    ChatEmpty,
    ChatForbidden,
    InputPeerChannel,
    PeerChannel,
    UserEmpty,
)

from src.cloud_folder_acl import (
    folder_fingerprint,
    folder_matches,
    folder_title,
    peer_map,
    selected_folders,
)
from src.cloud_secure import SessionFile, decode
from src.cloud_setup import TelegramChat
from src.oauth_proxy import _secret


class SlotTelegram(TelegramChat):
    def __init__(self, path, slot):
        super().__init__(path)
        self.encrypted = SessionFile(path, slot)
        self.access_retry_at = 0
        self.browser = None

    async def browse(self, key, state, action, value):
        if action == "browse":
            if not isinstance(value, str) or not re.fullmatch(r"all|manual|[0-9]{1,10}", value):
                raise ValueError
            session = {"folder": value, "id": secrets.token_urlsafe(18), "offset": {},
                       "peers": {}, "more": True, "manual": list(state["peers"]) if value == "manual" else []}
            self.browser = session

            def expire():
                if self.browser is session:
                    self.browser = None

            asyncio.get_running_loop().call_later(600, expire)
        else:
            session = self.browser
            if session is None or not isinstance(value, dict) or value.get("page") != session["id"]:
                return {"error": "Список устарел. Вернитесь назад и откройте его снова."}  # noqa: RUF001

        if action == "browse_set":
            changes = value.get("changes")
            if (not isinstance(changes, dict) or not 1 <= len(changes) <= 100
                    or any(i not in session["peers"] or type(enabled) is not bool for i, enabled in changes.items())):
                raise ValueError
            excluded = state.setdefault("excluded", {})
            for chat_id, enabled in changes.items():
                if enabled:
                    excluded.pop(chat_id, None)
                    state["peers"][chat_id] = session["peers"][chat_id]
                else:
                    state["peers"].pop(chat_id, None)
                    excluded[chat_id] = True
            self.save_state(key, state)
            return {"step": "browse_saved", "changes": changes}

        remaining = math.ceil(self.access_retry_at - time.monotonic())
        if remaining > 0:
            return {"error": "Telegram попросил подождать.", "retry_after": remaining}
        if not session["more"]:
            raise ValueError

        if session["folder"] == "manual":
            ids = session["manual"][:20]
            peers = {i: state["peers"][i] for i in ids if i in state["peers"]}
            rows = await self.run(state, lambda client: self.manual_chats(client, peers)) if peers else []
            session["manual"] = session["manual"][20:]
            session["peers"].update(peers)
            session["more"] = bool(session["manual"])
            return {"step": "browse", "page": session["id"], "more": session["more"],
                    "chats": [{**row, "enabled": True} for row in rows]}

        async def page(client):
            folder_id = session["folder"]
            filters = []
            if folder_id != "all" or state.get("folders"):
                filters = [f for f in (await client(GetDialogFiltersRequest())).filters if hasattr(f, "id")]
            target = next((f for f in filters if str(f.id) == folder_id), None)
            if folder_id != "all" and target is None:
                raise ValueError
            active = [f for f in filters if state.get("folders", {}).get(str(f.id)) == folder_fingerprint(f)]
            dialogs = await client.get_dialogs(limit=20, **session["offset"])
            rows, peers, defaults = [], {}, {}
            for dialog in dialogs:
                chat_id = str(dialog.id)
                if not dialog.input_entity or chat_id in session["peers"] or chat_id in peers:
                    continue
                if target is not None and not await folder_matches(client, target, dialog, defaults, state["user"]):
                    continue
                try:
                    peer = self.readable_peer(dialog.entity)
                except (TypeError, ValueError):
                    continue
                enabled = chat_id in state["peers"]
                if not enabled and chat_id not in state.get("excluded", {}):
                    for folder in active:
                        if await folder_matches(client, folder, dialog, defaults, state["user"]):
                            enabled = True
                            break
                peers[chat_id] = b64encode(bytes(peer)).decode()
                rows.append({"id": chat_id, "name": dialog.name or "Чат", "enabled": enabled})
            last = next((d for d in reversed(dialogs) if d.message and d.input_entity), None)
            offset = {} if last is None else {"offset_date": last.date, "offset_id": last.message.id,
                                               "offset_peer": last.input_entity, "ignore_pinned": True}
            return rows, peers, offset, len(dialogs) == 20

        rows, peers, offset, full = await self.run(state, page)
        session["more"] = bool(full and offset and offset != session["offset"])
        session["offset"] = offset
        session["peers"].update(peers)
        return {"step": "browse", "page": session["id"],
                "chats": rows, "more": session["more"]}

    async def manual_chats(self, client, peers):
        if not peers:
            return []
        ids = list(peers)
        inputs = [self.decode_peer(peers[i]) for i in ids]
        try:
            entities = [await client.get_entity(inputs[0])] if len(inputs) == 1 else await client.get_entity(inputs)
            titles = {i: utils.get_display_name(entity) for i, entity in zip(ids, entities, strict=True)}
        except FloodWaitError:
            raise
        except (ValueError, KeyError, RPCError):
            titles = {}
        return [{"id": i, "name": titles.get(i) or "Чат " + i} for i in ids]

    def state(self, key):
        return json.loads(self.encrypted.read(key))

    def save_state(self, key, state):
        self.encrypted.write(key, json.dumps(state).encode())

    @staticmethod
    def decode_peer(encoded):
        with BinaryReader(b64decode(encoded)) as reader:
            return reader.tgread_object()

    @staticmethod
    def input_link(value):
        if not isinstance(value, str):
            raise ValueError
        value = value.strip().split("?", 1)[0].split("#", 1)[0]
        private = re.fullmatch(r"(?:https?://)?t\.me/c/(\d+)(?:/\d+){0,2}/?", value, re.I)
        if private:
            return "private", int(private.group(1))
        public = re.fullmatch(r"(?:@|(?:https?://)?t\.me/)?([A-Za-z][A-Za-z0-9_]{0,31})(?:/\d+){0,2}/?", value, re.I)
        if public:
            return "public", public.group(1)
        raise ValueError

    @staticmethod
    def readable_peer(entity, *, private=False):
        if isinstance(entity, (ChannelForbidden, ChatEmpty, ChatForbidden, UserEmpty)) or getattr(entity, "deleted", False):
            raise ValueError
        if private and getattr(entity, "left", False):
            raise ValueError
        return utils.get_input_peer(entity)

    def client(self, session=""):
        return TelegramClient(StringSession(session), int(os.environ["TELEGRAM_API_ID"]),
                              _secret("TELEGRAM_API_HASH"), device_model="Telegram MCP Cloud",
                              flood_sleep_threshold=0, request_retries=0, connection_retries=0, timeout=5)

    async def choices(self, client):
        dialogs = await client.get_dialogs()
        return {
            str(d.id): (d.name or str(d.id), b64encode(bytes(utils.get_input_peer(d.input_entity))).decode())
            for d in dialogs if d.input_entity
        }

    def choice_page(self, pending, notice=None):
        result = {"step": "chats", "choices": [(i, c[0]) for i, c in pending["choices"].items()],
                  "selected": pending["selected"], "has_more": pending["has_more"]}
        if notice:
            result["notice"] = notice
        if pending.get("retry_at", 0) > time.monotonic():
            result["retry_after"] = math.ceil(pending["retry_at"] - time.monotonic())
        return result

    async def load_choices(self, state, pending):
        remaining = math.ceil(pending.get("retry_at", 0) - time.monotonic())
        if remaining > 0:
            return self.choice_page(pending, f"Telegram попросил подождать ещё {remaining} сек.")

        stage = "connect"

        async def page(client):
            nonlocal stage
            stage = "dialogs"
            return await client.get_dialogs(limit=50, **pending.get("offset", {}))

        try:
            dialogs = await self.run(state, page)
        except FloodWaitError as exc:
            print(f"cloud_status={stage}_flood_wait", flush=True)
            pending["retry_at"] = time.monotonic() + exc.seconds
            return self.choice_page(pending, f"Telegram попросил подождать {exc.seconds} сек.")
        for dialog in dialogs:
            if dialog.input_entity:
                pending["choices"][str(dialog.id)] = (
                    dialog.name or str(dialog.id), b64encode(bytes(utils.get_input_peer(dialog.input_entity))).decode())
        pending["has_more"] = len(dialogs) == 50
        if pending["has_more"]:
            last = next((d for d in reversed(dialogs) if d.message and d.input_entity), None)
            if last is None:
                return self.choice_page(pending, "Остальные чаты временно недоступны. Попробуйте позже.")
            pending["offset"] = {"offset_date": last.date, "offset_id": last.message.id,
                                 "offset_peer": utils.get_input_peer(last.input_entity), "ignore_pinned": True}
        return self.choice_page(pending)

    async def access(self, key, state, user, action, value, pending):
        async def filters(client):
            return [f for f in (await client(GetDialogFiltersRequest())).filters if getattr(f, "id", None) is not None]

        async def snapshot(client):
            available = await filters(client)
            folders = [{"id": str(f.id), "name": folder_title(f),
                        "enabled": state.get("folders", {}).get(str(f.id)) == folder_fingerprint(f)} for f in available]
            known = {item["id"] for item in folders}
            folders.extend({"id": i, "name": "Недоступная папка", "enabled": True}
                           for i in state.get("folders", {}) if i not in known)
            peers = dict(list(state["peers"].items())[:20])
            chats = await self.manual_chats(client, peers)
            return {"step": "access", "folders": folders, "chats": chats,
                    "more_manual": len(state["peers"]) > len(peers)}

        async def view():
            def offline(notice, retry_after=0):
                return {"step": "access", "folders": [{"id": i, "name": "Папка " + i, "enabled": True}
                        for i in state.get("folders", {})], "chats": [{"id": i, "name": "Чат " + i}
                        for i in state["peers"]], "notice": notice, "retry_after": retry_after}

            remaining = math.ceil(self.access_retry_at - time.monotonic())
            if remaining > 0:
                return offline(f"Telegram попросил подождать ещё {remaining} сек.", remaining)
            try:
                return await self.run(state, snapshot)
            except FloodWaitError as exc:
                self.access_retry_at = time.monotonic() + exc.seconds
                return offline(f"Telegram попросил подождать {exc.seconds} сек. Затем обновите список.", exc.seconds)
            except (OSError, RPCError):
                notice = "Telegram временно недоступен. Обновите список позже."
            return offline(notice)

        if action in {"access", "folders"}:
            self.pending = None
            self.browser = None
            return await view()
        remaining = math.ceil(self.access_retry_at - time.monotonic())
        if remaining > 0 and action in {"folder_add", "link_add", "link_more"}:
            return {"error": f"Telegram попросил подождать ещё {remaining} сек.", "retry_after": remaining}
        if action in {"folder_add", "folder_remove"}:
            if action == "folder_remove" and str(value) in state.get("folders", {}):
                del state["folders"][str(value)]
                self.save_state(key, state)
                return await view()
            available = await self.run(state, filters)
            folder = next((f for f in available if str(f.id) == str(value)), None)
            if folder is None:
                raise ValueError
            stored = state.setdefault("folders", {})
            stored[str(folder.id)] = folder_fingerprint(folder)
            self.save_state(key, state)
            return await view()
        if action == "peer_remove":
            if str(value) not in state["peers"]:
                raise ValueError
            del state["peers"][str(value)]
            self.save_state(key, state)
            return await view()
        if action == "link_add":
            kind, target = self.input_link(value)
            if kind == "public":
                async def resolve(client):
                    return self.readable_peer(await client.get_entity(target))
                peer = await self.run(state, resolve)
                state["peers"][str(utils.get_peer_id(peer))] = b64encode(bytes(peer)).decode()
                state.get("excluded", {}).pop(str(utils.get_peer_id(peer)), None)
                self.save_state(key, state)
                return await view()
            target = str(utils.get_peer_id(PeerChannel(target)))
            async def from_folders(client):
                for folder in await filters(client):
                    peers = peer_map(getattr(folder, "pinned_peers", []) + getattr(folder, "include_peers", []), user)
                    if target in peers:
                        entity = await client.get_entity(peers[target])
                        peer = self.readable_peer(entity, private=True)
                        if str(utils.get_peer_id(peer)) != target:
                            raise ValueError
                        return peer
                return None
            peer = await self.run(state, from_folders)
            if peer:
                state["peers"][target] = b64encode(bytes(peer)).decode()
                state.get("excluded", {}).pop(target, None)
                self.save_state(key, state)
                return await view()
            pending = {"user": user, "step": "link_search", "target": target, "count": 0}
            self.pending = pending
            asyncio.get_running_loop().call_later(300, self.expire, pending)
        if action in {"link_add", "link_more"} and pending and pending.get("step") == "link_search":
            remaining = math.ceil(pending.get("retry_at", 0) - time.monotonic())
            if remaining > 0:
                return {"step": "link_search", "notice": f"Telegram попросил подождать ещё {remaining} сек.", "retry_after": remaining}
            async def page(client):
                return await client.get_dialogs(limit=50, **pending.get("offset", {}))
            try:
                dialogs = await self.run(state, page)
            except FloodWaitError as exc:
                pending["retry_at"] = time.monotonic() + exc.seconds
                self.access_retry_at = pending["retry_at"]
                return {"step": "link_search", "notice": f"Telegram попросил подождать {exc.seconds} сек.", "retry_after": exc.seconds}
            for dialog in dialogs:
                if str(dialog.id) == pending["target"] and dialog.input_entity:
                    self.readable_peer(dialog.entity, private=True)
                    state["peers"][pending["target"]] = b64encode(bytes(utils.get_input_peer(dialog.input_entity))).decode()
                    state.get("excluded", {}).pop(pending["target"], None)
                    self.save_state(key, state)
                    self.pending = None
                    return await view()
            pending["count"] += len(dialogs)
            if len(dialogs) < 50:
                self.pending = None
                return {"step": "authenticated", "error": "Чат не найден в вашем Telegram. Проверьте ссылку."}
            last = next((d for d in reversed(dialogs) if d.message and d.input_entity), None)
            if not last:
                return {"step": "link_search", "notice": "Продолжить поиск сейчас не удалось. Попробуйте позже."}
            pending["offset"] = {"offset_date": last.date, "offset_id": last.message.id,
                                 "offset_peer": utils.get_input_peer(last.input_entity), "ignore_pinned": True}
            return {"step": "link_search", "notice": f"Проверено чатов: {pending['count']}. Продолжите поиск."}
        raise ValueError

    async def configuration(self, request):
        data = await request.json()
        action, user = data["action"], data["user_id"]
        value = data.get("value")

        def error(message, status, retry_after=0):
            result = {"error": message}
            if retry_after:
                result["retry_after"] = retry_after
            if self.pending and self.pending.get("user") == user and self.pending.get("step") == "authenticated":
                result["step"] = "authenticated"
            return JSONResponse(result, status_code=status)

        try:
            key = decode(request.headers.get("x-cloud-session-key", ""))
            if len(key) != 32:
                return Response(status_code=403)
            async with self.lock:
                return JSONResponse(await self.configure(key, user, action, value))
        except UnauthorizedError:
            return JSONResponse({"error": "Подключите Telegram заново."}, status_code=409)
        except PasswordHashInvalidError:
            return JSONResponse({"error": "Telegram не принял пароль двухэтапной проверки. Проверьте пароль и попробуйте снова."}, status_code=400)
        except FloodWaitError as exc:
            self.access_retry_at = time.monotonic() + exc.seconds
            minutes = max(1, math.ceil(exc.seconds / 60))
            return error(f"Telegram попросил подождать {minutes} мин. Повторите позже.", 429, exc.seconds)
        except (OSError, RPCError):
            return error("Telegram временно недоступен. Попробуйте позже.", 502)
        except (ValueError, InvalidTag):
            return error("Проверьте введённые данные и повторите действие.", 400)

    async def configure(self, key, user, action, value):
        state = self.state(key) if self.encrypted.path.exists() else None
        pending = self.pending if self.pending and self.pending["user"] == user else None
        if state and state["user"] != user:
            raise ValueError
        remaining = math.ceil(self.access_retry_at - time.monotonic())
        if remaining > 0 and action in {"phone", "code", "password", "check"}:
            return {"error": f"Telegram попросил подождать ещё {remaining} сек.", "retry_after": remaining}
        if action == "status":
            if pending:
                result = {"step": pending["step"]}
                if pending["step"] == "chats":
                    return self.choice_page(pending)
                return result
            return {"step": ("connected" if state["peers"] or state.get("folders") else "authenticated") if state else "phone"}
        if action == "check":
            if not state:
                return {"step": "check", "telegram": False, "chat": "none"}
            return await self.check_connection(state)
        if action == "delete":
            if state:
                try:
                    if not await self.run(state, lambda client: client.log_out()):
                        raise ValueError
                except UnauthorizedError:
                    pass
            self.encrypted.delete()
            self.pending = None
            self.browser = None
            return {"step": "deleted"}
        if action == "edit" and not state and pending and pending.get("step") == "authenticated" and pending.get("session"):
            state = {"user": user, "session": pending["session"], "peers": {}}
            self.encrypted.write(key, json.dumps(state).encode())
        if action in {"access", "folders", "folder_add", "folder_remove", "peer_remove", "link_add", "link_more"} and state:
            return await self.access(key, state, user, action, value, pending)
        if action in {"browse", "browse_more", "browse_set"} and state:
            return await self.browse(key, state, action, value)
        if action == "edit" and state:
            pending = {"user": user, "step": "chats", "session": state["session"],
                       "choices": {}, "selected": list(state["peers"]),
                       "existing_peers": state["peers"], "has_more": True}
            self.pending = pending
            asyncio.get_running_loop().call_later(300, self.expire, pending)
            return await self.load_choices(state, pending)
        if action == "more" and state and pending and pending["step"] == "chats" and pending["has_more"]:
            if not isinstance(value, list) or any(i not in pending["choices"] for i in value):
                raise ValueError
            pending["selected"] = [i for i in pending["selected"] if i not in pending["choices"]] + value
            return await self.load_choices(state, pending)
        if action == "chats" and pending and pending["step"] == action:
            choices = pending["choices"]
            if not isinstance(value, list) or not value or any(i not in choices for i in value):
                raise ValueError
            unseen = {i: peer for i, peer in pending.get("existing_peers", {}).items() if i not in choices}
            selected = {**unseen, **{i: choices[i][1] for i in value}}
            state = {**(state or {}), "user": user, "session": pending["session"], "peers": selected}
            for chat_id in selected:
                state.get("excluded", {}).pop(chat_id, None)
            self.encrypted.write(key, json.dumps(state).encode())
            self.pending = None
            return {"step": "connected"}
        if action == "phone" and isinstance(value, str) and re.fullmatch(r"\+[1-9][0-9]{6,14}", value):
            pending = {"user": user, "client": self.client(), "phone": value, "step": "phone"}
            self.pending = pending
            asyncio.get_running_loop().call_later(300, self.expire, pending)
        if not pending and action in {"code", "password"}:
            return {"step": "phone", "error": "Время входа истекло. Откройте Mini App заново и запросите новый код."}
        if not pending or pending["step"] != action or action not in {"phone", "code", "password"}:
            raise ValueError
        return await self.sign_in(pending, action, value, key)

    async def check_connection(self, state):
        async def probe(client):
            me = await client.get_me()
            if me is None or me.id != state["user"]:
                return {"step": "check", "telegram": False, "chat": "none"}
            peer = self.decode_peer(next(iter(state["peers"].values()))) if state["peers"] else None
            excluded = state.get("excluded", {})
            folders = await selected_folders(client, state.get("folders", {})) if peer is None else []
            if peer is None:
                for folder in folders:
                    peers = {i: p for i, p in peer_map(
                        getattr(folder, "pinned_peers", []) + getattr(folder, "include_peers", []), state["user"]
                    ).items() if i not in excluded}
                    if peers:
                        peer = next(iter(peers.values()))
                        break
            if peer is None and folders:
                defaults = {}
                async for dialog in client.iter_dialogs():
                    if str(dialog.id) in excluded:
                        continue
                    for folder in folders:
                        if await folder_matches(client, folder, dialog, defaults, state["user"]):
                            peer = utils.get_input_peer(dialog.input_entity)
                            break
                    if peer is not None:
                        break
            if peer is None:
                return {"step": "check", "telegram": True, "chat": "none"}
            await client.get_messages(peer, limit=1)
            return {"step": "check", "telegram": True, "chat": "ok"}

        return await self.run(state, probe)

    async def sign_in(self, pending, action, value, key):
        client = pending["client"]

        def save_session():
            pending["step"] = "authenticated"
            session = client.session.save()
            pending["session"] = session
            self.encrypted.write(key, json.dumps({"user": pending["user"], "session": session, "peers": {}}).encode())
            return session

        try:
            await client.connect()
            if action == "phone":
                sent = await client.send_code_request(value)
                pending.update(phone_hash=sent.phone_code_hash, step="code")
                return {"step": "code"}
            try:
                if action == "code":
                    identity = await client.sign_in(phone=pending["phone"], code=value, phone_code_hash=pending["phone_hash"])
                else:
                    identity = await client.sign_in(password=value)
            except (OSError, RPCError, ValueError):
                # Telethon marks the account authorised before its post-login requests.
                cached = getattr(getattr(client, "_mb_entity_cache", None), "self_id", None)
                if getattr(client, "_authorized", False):
                    pending["step"] = "blocked"
                    if cached == pending["user"]:
                        save_session()
                    elif cached is not None:
                        self.pending = None
                        with suppress(OSError, RPCError):
                            await client.log_out()
                        return {"step": "phone", "error": "Используйте тот же аккаунт, в котором открыт бот."}
                raise
            pending["step"] = "authenticated"
            if identity.id != pending["user"]:
                self.pending = None
                await client.log_out()
                return {"step": "phone", "error": "Используйте тот же аккаунт, в котором открыт бот."}
            session = save_session()
            user = pending["user"]
            pending.clear()
            pending.update(user=user, session=session, step="authenticated")
            return {"step": "authenticated"}
        except SessionPasswordNeededError:
            pending["step"] = "password"
            return {"step": "password"}
        finally:
            await client.disconnect()

    async def run(self, state, call):
        for attempt in range(2):
            client = self.client(state["session"])
            try:
                await client.connect()
                return await call(client)
            except FloodWaitError as exc:
                if attempt or exc.seconds > 4:
                    raise
                await asyncio.sleep(exc.seconds)
            except (OSError, TimeoutError):
                if attempt:
                    raise
            finally:
                await client.disconnect()
        raise OSError("Telegram retry exhausted")

    async def list_chats(self, key, query="", limit=None, cursor=None):
        paginated = limit is not None or cursor is not None
        page_size, offset = limit or 20, cursor or 0

        def output(items):
            if not paginated:
                return items
            more = len(items) > page_size
            return {"chats": items[:page_size], "has_more": more,
                    "next_cursor": offset + page_size if more else None}

        async with self.lock:
            if not self.encrypted.path.exists():
                return output([])
            state = self.state(key)
            allowed = state["peers"]
            if not allowed and not state.get("folders"):
                return output([])

            async def names(client):
                folders = await selected_folders(client, state.get("folders", {}))
                peers = {i: self.decode_peer(encoded) for i, encoded in allowed.items()}
                for folder in folders:
                    peers.update(peer_map(getattr(folder, "pinned_peers", []) + getattr(folder, "include_peers", []), state["user"]))
                result, seen, matched = [], set(), 0

                def append(chat_id, title):
                    nonlocal matched
                    if chat_id in seen:
                        return False
                    seen.add(chat_id)
                    title = title or ""
                    if query.casefold() not in title.casefold():
                        return False
                    matched += 1
                    if matched > offset:
                        result.append({"chat_id": int(chat_id), "title": title})
                    return paginated and len(result) > page_size

                for chat_id, peer in peers.items():
                    if chat_id in state.get("excluded", {}):
                        continue
                    try:
                        entity = await client.get_entity(peer)
                    except ValueError:
                        continue
                    if append(chat_id, utils.get_display_name(entity)):
                        return output(result)
                dynamic = any(any(getattr(folder, flag, False) for flag in
                                  ("contacts", "non_contacts", "groups", "broadcasts", "bots")) for folder in folders)
                if dynamic:
                    defaults = {}
                    async for dialog in client.iter_dialogs():
                        if str(dialog.id) in state.get("excluded", {}):
                            continue
                        for folder in folders:
                            if await folder_matches(client, folder, dialog, defaults, state["user"]):
                                if append(str(dialog.id), dialog.name):
                                    return output(result)
                                break
                return output(result)

            return await self.run(state, names)

    async def messages(self, key, chat_id, query, limit, cursor, include_source=False):
        async with self.lock:
            if not self.encrypted.path.exists():
                raise ToolError("Доступ к чатам ещё не настроен. Чтение сообщений закрыто.")
            state = self.state(key)
            if str(chat_id) in state.get("excluded", {}):
                raise ToolError("Этот чат не разрешён. Измените доступ в Telegram.")
            encoded = state["peers"].get(str(chat_id))
            if encoded is None and not state.get("folders"):
                raise ToolError("Этот чат не разрешён. Измените доступ в Telegram.")

            async def read(client):
                peer = self.decode_peer(encoded) if encoded is not None else None
                if peer is None:
                    folders = await selected_folders(client, state.get("folders", {}))
                    for folder in folders:
                        peers = peer_map(getattr(folder, "pinned_peers", []) + getattr(folder, "include_peers", []), state["user"])
                        if str(chat_id) in peers:
                            peer = peers[str(chat_id)]
                            break
                    dynamic = any(any(getattr(folder, flag, False) for flag in
                                      ("contacts", "non_contacts", "groups", "broadcasts", "bots")) for folder in folders)
                    if peer is None and dynamic:
                        defaults = {}
                        async for dialog in client.iter_dialogs():
                            if dialog.id == chat_id:
                                for folder in folders:
                                    if await folder_matches(client, folder, dialog, defaults, state["user"]):
                                        peer = utils.get_input_peer(dialog.input_entity)
                                        break
                                break
                if peer is None:
                    raise ToolError("Этот чат не разрешён. Измените доступ в Telegram.")
                rows = await client.get_messages(peer, limit=limit + 1, search=query or None, offset_id=cursor or 0)
                page = [{"id": row.id, "text": (row.message or "")[:1500]} for row in rows[:limit]]
                if include_source:
                    for item, row in zip(page, rows, strict=False):
                        date = getattr(row, "date", None)
                        item["date"] = date.isoformat() if date else None
                        item["url"] = (f"https://t.me/c/{peer.channel_id}/{row.id}"
                                       if isinstance(peer, InputPeerChannel) else None)
                more = len(rows) > limit
                return {"messages": page, "has_more": more, "next_cursor": page[-1]["id"] if more else None}

            return await self.run(state, read)


def slot_backend(telegram):
    server = FastMCP("Telegram cloud", mask_error_details=True)
    readonly = ToolAnnotations(readOnlyHint=True, openWorldHint=False)

    async def invoke(call, *args):
        try:
            key = decode(get_http_headers().get("x-cloud-session-key", ""))
            if len(key) != 32:
                raise ValueError
            return await call(key, *args)
        except (InvalidTag, FileNotFoundError, ValueError):
            raise ToolError("Сессия заблокирована. Откройте Mini App и проверьте подключение.") from None
        except UnauthorizedError:
            raise ToolError("Сессия Telegram отозвана. Подключитесь заново через Mini App.") from None
        except FloodWaitError as exc:
            raise ToolError(f"Telegram попросил подождать {exc.seconds} сек. Повторите позже.") from None
        except (RPCError, OSError):
            raise ToolError("Telegram временно недоступен. Повторите запрос позже.") from None

    @server.tool(annotations=readonly)
    async def list_chats(
        query: Annotated[str, Field(max_length=128)] = "",
        limit: Annotated[int, Field(ge=1, le=100)] | None = None,
        cursor: Annotated[int, Field(ge=0, le=1000000)] | None = None,
    ) -> dict:
        """List allowed chats. Filter by title with query; use limit and next_cursor for pages."""
        result = await invoke(telegram.list_chats, query, limit, cursor)
        return result if isinstance(result, dict) else {"chats": result}

    @server.tool(annotations=readonly)
    async def get_messages(
        chat_id: int,
        query: str = "",
        limit: Annotated[int, Field(ge=1, le=20)] = 10,
        cursor: Annotated[int, Field(ge=1)] | None = None,
        include_source: bool = False,
    ) -> dict:
        """Read/search one allowed chat. Use next_cursor for more; include_source adds date and Telegram link."""
        return await invoke(telegram.messages, chat_id, query, limit, cursor, include_source)

    async def health(request):
        return Response(status_code=200)

    app = server.http_app(path="/v1/mcp", stateless_http=True, json_response=True)
    app.router.routes.append(Route("/health", health))
    app.router.routes.append(Route("/setup", telegram.configuration, methods=["POST"]))
    return app
