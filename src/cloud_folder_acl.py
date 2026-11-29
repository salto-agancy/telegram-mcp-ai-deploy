"""Read-only Telegram folder membership checks; no chat content is stored."""

import hashlib
from datetime import UTC, datetime

from telethon import utils
from telethon.tl.functions.account import GetNotifySettingsRequest
from telethon.tl.functions.messages import GetDialogFiltersRequest
from telethon.tl.types import (
    InputNotifyBroadcasts,
    InputNotifyChats,
    InputNotifyUsers,
    InputPeerSelf,
)


def folder_title(folder):
    title = getattr(folder, "title", "")
    return getattr(title, "text", title)


def folder_fingerprint(folder):
    return hashlib.sha256(f"{folder.id}\0{folder_title(folder)}".encode()).hexdigest()


def peer_map(peers, own_id):
    return {str(own_id if isinstance(peer, InputPeerSelf) else utils.get_peer_id(peer)): peer for peer in peers}


def folder_peers(folder, own_id):
    return peer_map(getattr(folder, "pinned_peers", []) + getattr(folder, "include_peers", []), own_id)


def dynamic_folder(folder):
    return any(getattr(folder, flag, False) for flag in ("contacts", "non_contacts", "groups", "broadcasts", "bots"))


async def selected_folders(client, saved):
    if not saved:
        return []
    result = await client(GetDialogFiltersRequest())
    return [folder for folder in result.filters if getattr(folder, "id", None) is not None
            and saved.get(str(folder.id)) == folder_fingerprint(folder)]


async def folder_matches(client, folder, dialog, defaults, own_id):
    target = str(dialog.id)
    included = peer_map(getattr(folder, "pinned_peers", []) + getattr(folder, "include_peers", []), own_id)
    if target in included:
        return True
    if target in peer_map(getattr(folder, "exclude_peers", []), own_id):
        return False
    raw = dialog.dialog
    mentions = bool(raw.unread_mentions_count)
    if not mentions and getattr(folder, "exclude_read", False) and not (raw.unread_count or raw.unread_mark):
        return False
    if getattr(folder, "exclude_archived", False) and raw.folder_id == 1:
        return False
    entity = dialog.entity
    if dialog.is_user:
        group = "users"
        category = "bots" if getattr(entity, "bot", False) else (
            "contacts" if getattr(entity, "contact", False) or getattr(entity, "is_self", False) else "non_contacts")
    elif dialog.is_group:
        group, category = "chats", "groups"
    elif dialog.is_channel:
        group, category = "broadcasts", "broadcasts"
    else:
        return False
    if not getattr(folder, category, False):
        return False
    if not mentions and getattr(folder, "exclude_muted", False):
        until = raw.notify_settings.mute_until
        if until is None:
            if group not in defaults:
                kinds = {"users": InputNotifyUsers, "chats": InputNotifyChats, "broadcasts": InputNotifyBroadcasts}
                defaults[group] = (await client(GetNotifySettingsRequest(kinds[group]()))).mute_until
            until = defaults[group]
        if until is not None:
            timestamp = until.replace(tzinfo=UTC).timestamp() if until.tzinfo is None else until.timestamp()
            if timestamp > datetime.now(UTC).timestamp():
                return False
    return True
