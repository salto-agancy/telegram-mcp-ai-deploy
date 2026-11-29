import json
import secrets
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastmcp.exceptions import ToolError
from telethon import utils
from telethon.errors import FloodWaitError
from telethon.tl.functions.account import GetNotifySettingsRequest
from telethon.tl.types import (
    ChannelForbidden,
    DialogFilter,
    InputPeerChannel,
    InputPeerUser,
    PeerNotifySettings,
    TextWithEntities,
    User,
)

from src.cloud_folder_acl import folder_fingerprint, folder_matches, selected_folders
from src.cloud_slot_backend import SlotTelegram


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required to exercise the Mini App")
def test_access_screen_submits_link_and_folder_without_listing_all_chats():
    script = r"""
const fs=require('fs'),vm=require('vm'),[html,menuScript]=JSON.parse(fs.readFileSync(0,'utf8')),nodes=[],calls=[],copied=[];
let now=1000,timer,nativeBack;
function el(tag){return {tag,dataset:{},children:[],append(...x){this.children.push(...x)},
  replaceChildren(){this.children=[]},textContent:'',value:''}}
const panel=el('main'),title=el('h1'),messages=el('p');
const document={querySelector(s){return {'#panel':panel,'#title':title,'#messages':messages}[s]},
  createElement(tag){const n=el(tag);nodes.push(n);return n}};
const app={initData:'hash=fixture',ready(){},isVersionAtLeast(){return false},
  BackButton:{onClick(fn){nativeBack=fn},show(){},hide(){}},
  CloudStorage:{getItem(k,cb){cb(null,'a'.repeat(64))}}};
const context={window:{Telegram:{WebApp:app}},document,URLSearchParams,
  sessionStorage:{getItem(){return null},setItem(){}},setTimeout,Date:{now:()=>now},
  setInterval(fn){timer=fn;return 1},clearInterval(){},navigator:{clipboard:{writeText:async text=>copied.push(text)}},
  fetch:async (url,opts)=>{
    calls.push([url,opts]);
    const path=url.split('/').at(-1), data=JSON.parse(opts.body??'{}');
    return {ok:true,json:async()=>({session:{nonce:'fixture'},access:{step:'access'},
      browse:{step:'browse',page:'fixture',more:true,chats:[{id:'1',name:'Первый',enabled:true}]},
      browse_more:{step:'browse',page:'fixture',more:false,chats:[{id:'2',name:'Второй',enabled:false}]},
      browse_set:{step:'browse_saved',changes:data.value?.changes}
    })[path]??{step:'authenticated'}};
  }};
vm.runInNewContext(menuScript.replaceAll('export function', 'function')+'\n'+
  html.split('<script>')[1].split('</script>')[0]+'\nmenu={renderMenu,canLeave};',context);
setTimeout(async()=>{
  context.render({step:'access',chats:[],folders:[{id:'2',name:'Тест',enabled:false}]});
  const input=nodes.find(n=>n.tag==='input');input.value='https://t.me/c/123/4';
  const add=nodes.find(n=>n.tag==='button'&&n.textContent==='Добавить чат');
  if(!add||!nodes.some(n=>n.textContent==='Подключить всю папку'))process.exit(1);
  await add.onclick();
  const call=calls.find(([url])=>url.endsWith('/link_add'));
  if(!call||JSON.parse(call[1].body).value!==input.value)process.exit(2);
  context.render({step:'access',chats:[{id:'3',name:'Чат'}],folders:[{id:'2',name:'Тест',enabled:true}]});
  const enabled=nodes.find(n=>n.tag==='button'&&n.className==='folder-on');
  if(!enabled||enabled.ariaPressed!=='true'||!enabled.textContent.includes('✓ Подключено')||
     !nodes.some(n=>n.className==='connected-label'))process.exit(3);
  await enabled.onclick();
  if(!calls.some(([url])=>url.endsWith('/folder_remove')))process.exit(4);
  await nodes.find(n=>n.textContent==='Тест \u203a').onclick();
  const first=nodes.find(n=>n.type==='checkbox');first.checked=false;first.onchange();
  await nodes.find(n=>n.textContent==='Загрузить ещё').onclick();
  const current=panel.children.filter(n=>n.tag==='label').map(n=>n.children[0]);
  if(current.length!==2||current[0].checked)process.exit(9);
  await panel.children.find(n=>n.textContent==='Сохранить доступ').onclick();
  if(JSON.parse(calls.at(-1)[1].body).value.changes['1']!==false)process.exit(10);
  await nativeBack();
  if(!calls.at(-1)[0].endsWith('/access'))process.exit(11);
  context.render({step:'connected',mcp_url:'https://mcp.example/mcp'});
  const card=nodes.find(n=>n.className==='example');
  const copy=card.children.find(n=>n.tag==='button');await copy.onclick();
  if(!copied[0].includes('ежедневных сценария')||!copied[0].includes('доступных чатов'))process.exit(5);
  context.countdown(2);if(!messages.textContent.includes('2 сек'))process.exit(6);
  now+=2000;timer();if(messages.textContent!=='Можно повторить.')process.exit(7);
  context.render({step:'check',telegram:true,chat:'ok',ai_connected:false});
  if(!nodes.some(n=>n.textContent==='✓ Чат доступен')||!nodes.some(n=>n.textContent==='Подключите ИИ.'))process.exit(8);
},30);
"""
    src = Path(__file__).parents[1] / "src"
    files = [(src / name).read_text() for name in ("cloud_mini.html", "cloud_menu.js")]
    subprocess.run(["node", "-e", script], input=json.dumps(files), text=True, check=True, timeout=10)


def folder(**kwargs):
    return DialogFilter(id=2, title=TextWithEntities("Тест", []), pinned_peers=[],
                        include_peers=[], exclude_peers=[], **kwargs)


def dialog(peer, *, archived=False, unread=0, mentions=0, muted=None):
    raw = SimpleNamespace(unread_mentions_count=mentions, unread_count=unread, unread_mark=False,
                          folder_id=1 if archived else 0, notify_settings=PeerNotifySettings(mute_until=muted))
    return SimpleNamespace(id=utils.get_peer_id(peer), input_entity=peer, dialog=raw,
                           is_user=False, is_group=True, is_channel=True,
                           entity=SimpleNamespace(), name="Тестовый чат")


@pytest.mark.asyncio
async def test_browse_pages_save_selection_and_deny_across_folders(tmp_path, monkeypatch):
    first, second = folder(groups=True), folder()
    second.id = 3
    dialogs = [dialog(InputPeerChannel(i, 99)) for i in range(1, 22)]
    for i, item in enumerate(dialogs, 1):
        item.message = SimpleNamespace(id=i)
        item.date = None
        item.entity = item.input_entity
    second.include_peers = [dialogs[0].input_entity]
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.save_state(key, {"user": 1, "session": "fixture", "peers": {},
                              "folders": {"2": folder_fingerprint(first), "3": folder_fingerprint(second)}})
    calls = []

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[first, second])

        async def get_dialogs(self, *, limit, offset_id=0, **kwargs):
            calls.append((limit, offset_id))
            return dialogs[offset_id:offset_id + limit]

        async def iter_dialogs(self):
            for item in dialogs:
                yield item

        async def get_entity(self, peer):
            return peer

        async def get_messages(self, peer, **kwargs):
            assert peer == dialogs[0].input_entity
            return []

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    result = await telegram.configure(key, 1, "browse", "2")
    assert result["more"] and len(result["chats"]) == 20 and result["chats"][0]["enabled"]
    page = {"page": result["page"]}
    target = str(dialogs[0].id)
    with pytest.raises(ValueError):
        await telegram.configure(key, 1, "browse_set", {**page, "changes": {str(dialogs[-1].id): True}})
    result = await telegram.configure(key, 1, "browse_more", page)
    assert not result["more"] and len(result["chats"]) == 1 and calls == [(20, 0), (20, 20)]
    await telegram.configure(key, 1, "browse_set", {**page, "changes": {target: False}})
    assert all(row["chat_id"] != dialogs[0].id for row in await telegram.list_chats(key))
    with pytest.raises(ToolError):
        await telegram.messages(key, dialogs[0].id, "", 1, None)
    await telegram.configure(key, 1, "browse_set", {**page, "changes": {target: True}})
    assert (await telegram.messages(key, dialogs[0].id, "", 1, None))["messages"] == []


@pytest.mark.asyncio
async def test_folder_membership_exclusions_mentions_and_explicit_peers():
    peer = InputPeerChannel(12345, 99)
    item = dialog(peer, archived=True)
    f = folder(groups=True, exclude_archived=True)
    assert not await folder_matches(None, f, item, {}, 1)
    f.include_peers = [peer]
    assert await folder_matches(None, f, item, {}, 1)
    f.include_peers = []
    f.exclude_peers = [peer]
    item.dialog.folder_id = None
    assert not await folder_matches(None, f, item, {}, 1)
    f.exclude_peers = []
    f.exclude_read = True
    assert not await folder_matches(None, f, item, {}, 1)
    item.dialog.unread_mentions_count = 1
    assert await folder_matches(None, f, item, {}, 1)


@pytest.mark.asyncio
async def test_folder_inherits_global_mute_and_fails_closed_when_filter_removed():
    f = folder(groups=True, exclude_muted=True)
    item = dialog(InputPeerChannel(12345, 99))

    async def client(request):
        if isinstance(request, GetNotifySettingsRequest):
            return PeerNotifySettings(mute_until=datetime.now(UTC) + timedelta(hours=1))
        return SimpleNamespace(filters=[f])

    assert not await folder_matches(client, f, item, {}, 1)
    saved = {"2": folder_fingerprint(f)}
    assert await selected_folders(client, saved) == [f]
    f.title = TextWithEntities("Другая", [])
    assert await selected_folders(client, saved) == []


@pytest.mark.asyncio
async def test_dynamic_folder_rechecks_acl_and_never_reads_removed_chat(tmp_path, monkeypatch):
    f = folder(groups=True, exclude_archived=True)
    peer = InputPeerChannel(12345, 99)
    item = dialog(peer)
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture", "peers": {},
                                             "folders": {"2": folder_fingerprint(f)}}).encode())
    calls = []

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[f])

        async def iter_dialogs(self):
            yield item

        async def get_messages(self, selected, **kwargs):
            assert selected == peer
            calls.append("read")
            return []

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    assert (await telegram.messages(key, item.id, "", 5, None))["messages"] == []
    item.dialog.folder_id = 1
    with pytest.raises(ToolError):
        await telegram.messages(key, item.id, "", 5, None)
    assert calls == ["read"]


@pytest.mark.asyncio
async def test_folder_additions_and_removals_apply_to_each_call(tmp_path, monkeypatch):
    first, second = InputPeerChannel(12345, 11), InputPeerChannel(54321, 22)
    f = folder()
    f.include_peers = [first]
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture", "peers": {},
                                             "folders": {"2": folder_fingerprint(f)}}).encode())
    calls = []

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[f])

        async def iter_dialogs(self):
            raise AssertionError("explicit folder peers must not scan dialogs")
            yield

        async def get_messages(self, peer, **kwargs):
            calls.append(peer)
            return []

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    await telegram.messages(key, utils.get_peer_id(first), "", 5, None)
    f.include_peers = [second]
    with pytest.raises(ToolError):
        await telegram.messages(key, utils.get_peer_id(first), "", 5, None)
    await telegram.messages(key, utils.get_peer_id(second), "", 5, None)
    assert calls == [first, second]


@pytest.mark.asyncio
async def test_two_users_folders_do_not_cross_authorize_chat_ids(tmp_path, monkeypatch):
    first, second = InputPeerChannel(12345, 11), InputPeerChannel(54321, 22)
    for user, own, foreign in ((1, first, second), (2, second, first)):
        f = folder()
        f.include_peers = [own]
        telegram = SlotTelegram(tmp_path / f"{user}.aes", user)
        key = secrets.token_bytes(32)
        telegram.encrypted.write(key, json.dumps({"user": user, "session": "fixture", "peers": {},
                                                 "folders": {"2": folder_fingerprint(f)}}).encode())
        calls = []

        class Client:
            async def __call__(self, request, selected=f):
                return SimpleNamespace(filters=[selected])

            async def get_messages(self, peer, target_calls=calls, **kwargs):
                target_calls.append(peer)
                return []

        async def run(state, operation):
            return await operation(Client())

        monkeypatch.setattr(telegram, "run", run)
        with pytest.raises(ToolError):
            await telegram.messages(key, utils.get_peer_id(foreign), "", 5, None)
        await telegram.messages(key, utils.get_peer_id(own), "", 5, None)
        assert calls == [own]


def test_link_parser_rejects_invites_and_unrelated_domains():
    assert SlotTelegram.input_link("https://t.me/c/12345/678") == ("private", 12345)
    assert SlotTelegram.input_link("@public_name") == ("public", "public_name")
    assert SlotTelegram.input_link("https://t.me/public_name/123?single") == ("public", "public_name")
    for link in ("https://evil.example/c/123/4", "https://t.me/+secret", "https://t.me/c/abc/1"):
        with pytest.raises(ValueError):
            SlotTelegram.input_link(link)


@pytest.mark.asyncio
async def test_add_folder_and_public_chat_keeps_session_encrypted(tmp_path, monkeypatch):
    f = folder(groups=True)
    public = InputPeerChannel(54321, 123)
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture-session", "peers": {}}).encode())

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[f])

        async def get_entity(self, value):
            return public

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    page = await telegram.configure(key, 1, "access", None)
    assert page["folders"][0]["name"] == "Тест" and not page["folders"][0]["enabled"]
    page = await telegram.configure(key, 1, "folder_add", "2")
    assert page["folders"][0]["enabled"]
    await telegram.configure(key, 1, "link_add", "https://t.me/public_name/123")
    state = telegram.state(key)
    assert state["session"] == "fixture-session"
    assert state["folders"] == {"2": folder_fingerprint(f)}
    assert str(utils.get_peer_id(public)) in state["peers"]
    assert b"fixture-session" not in telegram.encrypted.path.read_bytes()
    assert "Тест".encode() not in telegram.encrypted.path.read_bytes()
    await telegram.configure(key, 1, "folder_remove", "2")
    await telegram.configure(key, 1, "peer_remove", str(utils.get_peer_id(public)))
    assert not telegram.state(key)["peers"] and not telegram.state(key)["folders"]


@pytest.mark.asyncio
async def test_private_message_link_uses_folder_peer_without_listing_dialogs(tmp_path, monkeypatch):
    peer = InputPeerChannel(12345, 99)
    f = folder()
    f.include_peers = [peer]
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture", "peers": {}}).encode())

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[f])

        async def get_entity(self, value):
            assert value == peer
            return peer

        async def get_dialogs(self, **kwargs):
            raise AssertionError("private link in folder must not list dialogs")

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    result = await telegram.configure(key, 1, "link_add", "https://t.me/c/12345/8")
    assert result["step"] == "access"
    assert str(utils.get_peer_id(peer)) in telegram.state(key)["peers"]


@pytest.mark.asyncio
async def test_private_link_search_resumes_after_flood_wait(tmp_path, monkeypatch):
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture", "peers": {}}).encode())
    target = InputPeerChannel(12345, 99)
    calls = []

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[])

        async def get_entity(self, value):
            return value

        async def get_dialogs(self, limit, **kwargs):
            start = kwargs.get("offset_id", 0)
            calls.append(start)
            if start == 50 and calls.count(50) == 1:
                raise FloodWaitError(request=None, capture=60)
            peers = [InputPeerChannel(i, 7) for i in range(1, 51)] if start == 0 else [target]
            return [SimpleNamespace(id=utils.get_peer_id(peer), input_entity=peer, entity=peer,
                                    message=SimpleNamespace(id=i), date=None)
                    for i, peer in enumerate(peers, start + 1)]

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    first = await telegram.configure(key, 1, "link_add", "https://t.me/c/12345/8")
    assert first["step"] == "link_search" and calls == [0]
    limited = await telegram.configure(key, 1, "link_more", None)
    assert "60 сек" in limited["notice"] and calls == [0, 50]
    await telegram.configure(key, 1, "link_more", None)
    assert calls == [0, 50]
    telegram.pending["retry_at"] = 0
    telegram.access_retry_at = 0
    result = await telegram.configure(key, 1, "link_more", None)
    assert result["step"] == "access" and calls == [0, 50, 50]
    assert str(utils.get_peer_id(target)) in telegram.state(key)["peers"]


@pytest.mark.asyncio
async def test_forbidden_private_chat_is_not_added(tmp_path, monkeypatch):
    peer = InputPeerChannel(12345, 99)
    f = folder()
    f.include_peers = [peer]
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture", "peers": {}}).encode())

    class Client:
        async def __call__(self, request):
            return SimpleNamespace(filters=[f])

        async def get_entity(self, value):
            return ChannelForbidden(12345, 99, "Недоступный чат")

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    with pytest.raises(ValueError):
        await telegram.configure(key, 1, "link_add", "https://t.me/c/12345/8")
    assert not telegram.state(key)["peers"]


@pytest.mark.asyncio
async def test_folder_access_remains_visible_and_removable_during_flood_wait(tmp_path, monkeypatch):
    f = folder()
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture", "peers": {},
                                             "folders": {"2": folder_fingerprint(f)}}).encode())
    calls = []

    async def run(state, operation):
        calls.append("network")
        raise FloodWaitError(request=None, capture=60)

    monkeypatch.setattr(telegram, "run", run)
    result = await telegram.configure(key, 1, "access", None)
    assert result["folders"][0]["enabled"] and "60 сек" in result["notice"] and result["retry_after"] == 60
    result = await telegram.configure(key, 1, "folder_remove", "2")
    assert not result["folders"] and not telegram.state(key)["folders"]
    assert calls == ["network"]


@pytest.mark.asyncio
async def test_search_and_pagination_only_include_allowed_chats(tmp_path, monkeypatch):
    from base64 import b64encode

    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    peers = {str(i): b64encode(bytes(InputPeerUser(i, 10))).decode() for i in (1, 2, 3)}
    telegram.encrypted.write(key, json.dumps({"user": 9, "session": "fixture", "peers": peers}).encode())
    calls = []

    class Client:
        async def get_entity(self, peer):
            calls.append(peer.user_id)
            return User(id=peer.user_id, first_name={1: "Альфа", 2: "Бета", 3: "Альбом"}[peer.user_id])

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    first = await telegram.list_chats(key, "аль", 1, None)
    assert [row["chat_id"] for row in first["chats"]] == [1]
    assert first["has_more"] and first["next_cursor"] == 1
    second = await telegram.list_chats(key, "АЛЬ", 1, first["next_cursor"])
    assert [row["chat_id"] for row in second["chats"]] == [3] and not second["has_more"]
    assert set(calls) <= {1, 2, 3}
    assert isinstance(await telegram.list_chats(key), list)


@pytest.mark.asyncio
async def test_message_sources_are_optional_and_cannot_bypass_acl(tmp_path, monkeypatch):
    from base64 import b64encode

    peer = InputPeerChannel(12345, 99)
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    chat_id = utils.get_peer_id(peer)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture",
                            "peers": {str(chat_id): b64encode(bytes(peer)).decode()}}).encode())
    date = datetime(2025, 1, 1, tzinfo=UTC)
    calls = []

    class Client:
        async def get_messages(self, target, **kwargs):
            assert target == peer
            calls.append("read")
            return [SimpleNamespace(id=5, message="Тест", date=date)]

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    legacy = await telegram.messages(key, chat_id, "", 1, None)
    assert legacy["messages"] == [{"id": 5, "text": "Тест"}]
    source = await telegram.messages(key, chat_id, "", 1, None, True)
    assert source["messages"][0]["date"] == date.isoformat()
    assert source["messages"][0]["url"] == "https://t.me/c/12345/5"
    with pytest.raises(ToolError):
        await telegram.messages(key, -100999999, "", 1, None, True)
    assert calls == ["read", "read"]


@pytest.mark.asyncio
async def test_connection_check_uses_only_a_selected_chat(tmp_path, monkeypatch):
    from base64 import b64encode

    peer = InputPeerChannel(12345, 99)
    telegram = SlotTelegram(tmp_path / "session.aes", 1)
    key = secrets.token_bytes(32)
    chat_id = utils.get_peer_id(peer)
    telegram.encrypted.write(key, json.dumps({"user": 1, "session": "fixture",
                            "peers": {str(chat_id): b64encode(bytes(peer)).decode()}}).encode())
    calls = []

    class Client:
        async def get_me(self):
            return SimpleNamespace(id=1)

        async def get_messages(self, target, **kwargs):
            calls.append((target, kwargs))
            return []

    async def run(state, operation):
        return await operation(Client())

    monkeypatch.setattr(telegram, "run", run)
    result = await telegram.configure(key, 1, "check", None)
    assert result == {"step": "check", "telegram": True, "chat": "ok"}
    assert calls == [(peer, {"limit": 1})]
