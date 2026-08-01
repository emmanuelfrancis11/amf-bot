"""Per-user userbot management and the message-forwarding engine.

Each authorized user has one Telethon *user* client (their own account, logged in
via phone+OTP). A single NewMessage handler on that client inspects every incoming
message against the user's active rules and copies matches to the destinations.
"""
import asyncio
import logging
import re
import time

from telethon import TelegramClient, events, utils
from telethon.sessions import StringSession

import config
import database as db

log = logging.getLogger("amf.forwarder")

# user_id -> connected TelegramClient (the logged-in userbot)
clients: dict[int, TelegramClient] = {}

_URL_RE = re.compile(r"https?://\S+|t\.me/\S+|www\.\S+", re.IGNORECASE)

# (chat_id, user_id) -> (is_admin, checked_at) — small cache for admin-only mode
_admin_cache: dict[tuple, tuple] = {}


def _apply_text_edits(rule, text: str) -> str:
    if not text:
        return text
    if rule["remove_links"]:
        text = _URL_RE.sub("", text)
    for r in db.get_replacements(rule["id"]):
        text = text.replace(r["find"], r["repl"])
    return text.strip()


def _keywords_pass(rule_id: int, text: str) -> bool:
    text_l = (text or "").lower()
    blacklist = db.get_keywords(rule_id, "blacklist")
    if any(w in text_l for w in blacklist):
        return False
    whitelist = db.get_keywords(rule_id, "whitelist")
    if whitelist and not any(w in text_l for w in whitelist):
        return False
    return True


async def _is_admin_sender(client, chat_id, message) -> bool:
    # Broadcast-channel posts are authored by the channel itself => treat as admin.
    if getattr(message, "post", False):
        return True
    uid = message.sender_id
    if uid is None:
        return False
    key = (chat_id, uid)
    cached = _admin_cache.get(key)
    if cached and time.time() - cached[1] < 300:
        return cached[0]
    try:
        perm = await client.get_permissions(chat_id, uid)
        is_admin = bool(perm.is_admin or perm.is_creator)
    except Exception:  # noqa: BLE001
        is_admin = False
    _admin_cache[key] = (is_admin, time.time())
    return is_admin


async def _content_pass(client, rule, chat_id, message) -> bool:
    """Filter by the rule's content mode (all/text/photo/video/media/admin)."""
    mode = rule["content_mode"]
    if mode == "all":
        return True
    if mode == "text":
        return bool(message.message) and message.media is None
    if mode == "media":
        return message.media is not None
    if mode == "photo":
        return message.photo is not None
    if mode == "video":
        return message.video is not None
    if mode == "admin":
        return await _is_admin_sender(client, chat_id, message)
    return True


async def _send_copy(client, dest_id, message, text, modified, link_preview, media_only=False):
    """Send a copy of the message to the destination — never fails the caller."""
    try:
        if media_only or (message.media and modified):
            sent = await client.send_file(
                dest_id, message.media, caption=text, link_preview=link_preview
            )
        elif message.media and not modified:
            sent = await client.send_file(
                dest_id, message.media, caption=text or None, link_preview=link_preview
            )
        elif text:
            sent = await client.send_message(dest_id, text, link_preview=link_preview)
        else:
            sent = await client.send_message(dest_id, message, link_preview=link_preview)
        return sent
    except Exception as exc:
        log.warning("send_copy to %s failed: %s", dest_id, exc)
        return None


async def _forward_one(client, rule, chat_id, message) -> None:
    """Apply filters/edits and copy a single message to all destinations.

    If copy_mode is 'forward' and the source is a protected chat (no-forwards),
    automatically falls back to copy-as-new so forwarding never stops.
    Records the source→destination message-id mapping when delete-sync is on.
    """
    original = message.message or ""
    if not await _content_pass(client, rule, chat_id, message):
        return
    if not _keywords_pass(rule["id"], original):
        return
    if rule["delay"]:
        await asyncio.sleep(rule["delay"])
    new_text = _apply_text_edits(rule, original)
    modified = new_text != original
    link_preview = bool(rule["url_preview"])
    track = bool(rule["sync_deletes"])
    for dest_id in db.get_chat_ids(rule["id"], "destination"):
        sent = None
        try:
            if rule["copy_mode"] == "forward":
                try:
                    sent = await client.forward_messages(dest_id, message)
                except Exception as fwd_err:
                    err_msg = str(fwd_err).lower()
                    if "protected" in err_msg or "not allow" in err_msg:
                        log.info("forward blocked by source (protected chat) → falling back to copy-as-new")
                        sent = await _send_copy(client, dest_id, message, new_text, modified, link_preview)
                    else:
                        raise
            elif not modified:
                sent = await client.send_message(dest_id, message, link_preview=link_preview)
            elif message.media:
                sent = await client.send_file(
                    dest_id, message.media, caption=new_text, link_preview=link_preview
                )
            else:
                sent = await client.send_message(dest_id, new_text, link_preview=link_preview)
            if track and sent:
                sent_msg = sent[0] if isinstance(sent, list) else sent
                db.record_map(rule["id"], chat_id, message.id, dest_id, sent_msg.id)
        except Exception as exc:  # noqa: BLE001 - keep engine alive
            log.warning("forward to %s failed (rule %s): %s", dest_id, rule["id"], exc)


def _make_handler(owner_id: int):
    async def handler(event):
        try:
            user = db.get_user(owner_id)
            if not user or not user["forwarding_active"]:
                return
            chat_id = event.chat_id
            if chat_id is None:
                return
            for rule in db.get_active_rules(owner_id):
                if chat_id in db.get_chat_ids(rule["id"], "source"):
                    await _forward_one(event.client, rule, chat_id, event.message)
        except Exception as exc:  # noqa: BLE001 — never let one bad message crash the handler
            log.warning("handler error for user %s: %s", owner_id, exc)

    return handler


def _make_delete_handler(owner_id: int):
    async def handler(event):
        try:
            chat_id = event.chat_id
            if chat_id is None:
                return
            for msg_id in event.deleted_ids:
                for row in db.pop_maps(chat_id, msg_id):
                    try:
                        await event.client.delete_messages(row["dst_chat"], row["dst_msg"])
                    except Exception as exc:  # noqa: BLE001
                        log.warning("delete-sync failed: %s", exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("delete-handler error for user %s: %s", owner_id, exc)

    return handler


async def backfill(user_id: int, rule, count: int) -> int:
    """Copy the last `count` messages from each source of `rule` to destinations."""
    client = clients.get(user_id)
    if client is None:
        raise RuntimeError("Your account session is not connected. Try /login again.")
    done = 0
    for src_id in db.get_chat_ids(rule["id"], "source"):
        # reverse=True => oldest first, so destination order matches the source
        async for message in client.iter_messages(src_id, limit=count, reverse=True):
            if not message.message and message.media is None:
                continue
            await _forward_one(client, rule, src_id, message)
            done += 1
            await asyncio.sleep(0.5)  # be gentle with rate limits
    return done


def build_client(session: str = "") -> TelegramClient:
    return TelegramClient(StringSession(session), config.API_ID, config.API_HASH)


async def _keep_alive(user_id: int, client: TelegramClient) -> None:
    """Background task: never let the client stay disconnected.
    Checks every 60s and reconnects if the connection drops."""
    while True:
        await asyncio.sleep(60)
        try:
            if not client.is_connected():
                log.warning("userbot %s disconnected — reconnecting…", user_id)
                await client.connect()
                if await client.is_user_authorized():
                    log.info("userbot %s reconnected", user_id)
                else:
                    log.error("userbot %s reconnection failed (session expired)", user_id)
                    break
        except Exception as exc:
            log.warning("keep-alive for %s error: %s", user_id, exc)


async def start_client(user_id: int, session: str) -> bool:
    """Connect a user's client from a stored session and attach the handler.

    Handlers are only registered once the client has successfully connected
    and is authorized — any failure (including things like
    AuthKeyDuplicatedError) is caught here so a broken session can never be
    left half-registered with live event handlers.
    """
    if user_id in clients:
        return True
    client = build_client(session)
    try:
        await client.connect()
        authorized = await client.is_user_authorized()
    except Exception as exc:  # noqa: BLE001
        log.warning("userbot %s failed to connect: %s", user_id, exc)
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
        return False
    if not authorized:
        await client.disconnect()
        return False
    client.add_event_handler(_make_handler(user_id), events.NewMessage())
    client.add_event_handler(_make_delete_handler(user_id), events.MessageDeleted())
    clients[user_id] = client
    asyncio.create_task(_keep_alive(user_id, client))
    log.info("started userbot for %s", user_id)
    return True


def adopt_client(user_id: int, client: TelegramClient) -> None:
    """Reuse an already-connected, authorized client (e.g. right after login)."""
    client.add_event_handler(_make_handler(user_id), events.NewMessage())
    client.add_event_handler(_make_delete_handler(user_id), events.MessageDeleted())
    clients[user_id] = client
    log.info("adopted userbot for %s", user_id)


async def stop_client(user_id: int) -> None:
    client = clients.pop(user_id, None)
    if client:
        await client.disconnect()
        log.info("stopped userbot for %s", user_id)


async def resume_all() -> None:
    """On startup, reconnect every authorized user's client.

    Users with no saved session are skipped. `start_client()` only registers
    event handlers once its client is connected and authorized, so a failed
    reconnection (e.g. AuthKeyDuplicatedError) can never leave an orphaned
    handler behind that would cause duplicate responses to the same message.
    """
    for user in db.all_authorized_users():
        user_id = user["user_id"]
        session = user["session"]
        if not session:
            log.info("skipping resume for %s: no saved session", user_id)
            continue
        try:
            ok = await start_client(user_id, session)
        except Exception as exc:  # noqa: BLE001
            log.warning("could not resume %s: %s", user_id, exc)
            continue
        if ok:
            log.info("resumed userbot for %s", user_id)
        else:
            log.warning("could not resume %s: session invalid or unauthorized", user_id)


async def resolve_chat(user_id: int, raw: str):
    """Resolve a username / id / t.me link to (peer_id, title) using the user's client.

    Returns (chat_id, title) or raises.
    """
    client = clients.get(user_id)
    if client is None:
        raise RuntimeError("Your account session is not connected. Try /login again.")
    ref = raw.strip()
    # Normalise a couple of common link forms into something get_entity accepts.
    if ref.startswith("https://t.me/"):
        ref = ref[len("https://t.me/"):]
    if ref.startswith("t.me/"):
        ref = ref[len("t.me/"):]
    ref = ref.lstrip("@")
    # Numeric id (channel/chat) — keep as int so Telethon treats it as a peer.
    try:
        ref_val = int(ref)
    except ValueError:
        ref_val = ref
    entity = await client.get_entity(ref_val)
    return utils.get_peer_id(entity), utils.get_display_name(entity) or str(raw)


async def list_dialogs(user_id: int, limit: int = 20):
    """Return [(peer_id, title)] for the account's channels/groups.

    Telegram returns pinned dialogs first, so the list naturally shows pinned
    chats at the top followed by the most recent ones. Plain user DMs are skipped
    since forwarding targets channels/groups.
    """
    client = clients.get(user_id)
    if client is None:
        raise RuntimeError("Your account session is not connected. Try /login again.")
    out = []
    async for dialog in client.iter_dialogs():
        if dialog.is_channel or dialog.is_group:
            out.append((utils.get_peer_id(dialog.entity), dialog.name or str(dialog.id)))
        if len(out) >= limit:
            break
    return out
