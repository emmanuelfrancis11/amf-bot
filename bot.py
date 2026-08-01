"""AMFBot — Auto Message Forwarder.

A Bot-API bot that lets a user log in with their own Telegram account (phone+OTP)
and copy messages from source channels to destination channels using rules.

Run:  python bot.py
"""
import asyncio
import logging
import os

from telethon import TelegramClient, events, functions, Button
from telethon.tl.types import BotCommand, BotCommandScopeDefault
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
    AuthKeyDuplicatedError,
)

import config
import database as db
import forwarder

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
log = logging.getLogger("amf.bot")

bot = TelegramClient(
    os.path.join(config.DATA_DIR, "amf_bot_session"),
    config.API_ID, config.API_HASH
)

# Per-user conversation state for multi-step flows.
pending: dict[int, dict] = {}

COMMANDS = [
    ("start", "Welcome message and bot introduction"),
    ("login", "Login with your Telegram account (phone number + OTP)"),
    ("config", "View detailed configuration of all rules"),
    ("logout", "Logout and delete all data"),
    ("add_rule", "Create a new forwarding rule"),
    ("rules", "View all your forwarding rules"),
    ("set_rule", "Select which rule to configure"),
    ("edit_rule", "Edit an existing rule"),
    ("delete_rule", "Delete a rule"),
    ("toggle_rule", "Activate or deactivate a rule"),
    ("source", "Add source channels to copy from"),
    ("destination", "Add destination channels to forward to"),
    ("remove_source", "Remove sources from current rule"),
    ("remove_destination", "Remove destinations from current rule"),
    ("start_forwarding", "Start message forwarding"),
    ("stop_forwarding", "Stop message forwarding"),
    ("forward_old", "Backfill old messages from sources"),
    ("whitelist_keywords", "Forward only messages containing these keywords"),
    ("blacklist_keywords", "Skip messages containing these keywords"),
    ("cancel", "Cancel the current operation"),
]


# --------------------------------------------------------------- guards / helpers
async def allowed(event) -> bool:
    if config.is_allowed(event.sender_id):
        return True
    await event.respond("⛔ You are not authorized to use this bot.")
    return False


async def require_login(event) -> bool:
    user = db.get_user(event.sender_id)
    if user and user["authorized"]:
        return True
    await event.respond("🔒 You need to log in first. Use /login.")
    return False


def active_rule(user_id: int):
    user = db.get_user(user_id)
    if not user or user["active_rule_id"] is None:
        return None
    return db.get_rule(user["active_rule_id"])


async def require_active_rule(event):
    rule = active_rule(event.sender_id)
    if rule is None:
        await event.respond(
            "No rule selected. Create one with /add_rule or pick one with /set_rule."
        )
        return None
    return rule


def split_refs(text: str) -> list[str]:
    """Split a user's chat list on commas / whitespace / newlines."""
    parts = text.replace(",", "\n").replace(" ", "\n").split("\n")
    return [p.strip() for p in parts if p.strip()]


def _yn(flag) -> str:
    return "✅ Enabled" if flag else "❌ Disabled"


def rule_summary(rule) -> str:
    rid = rule["id"]
    srcs = db.get_chats(rid, "source")
    dsts = db.get_chats(rid, "destination")
    wl = db.get_keywords(rid, "whitelist")
    bl = db.get_keywords(rid, "blacklist")
    reps = db.get_replacements(rid)
    mode = "📤 Forward (with attribution)" if rule["copy_mode"] == "forward" else "📋 Copy (clean)"
    content_labels = {
        "all": "All messages", "text": "Text only", "photo": "Photos only",
        "video": "Videos only", "media": "Media only", "admin": "Admin posts only",
    }
    src_lines = [f"  {i}. {c['title']}" for i, c in enumerate(srcs, 1)] or ["  —"]
    dst_lines = [f"  {i}. {c['title']}" for i, c in enumerate(dsts, 1)] or ["  —"]
    lines = [
        f"⚙️ *Rule {rid}: {rule['name']}*",
        f"Status: {'✅ Active' if rule['active'] else '⚪️ Inactive'}",
        "",
        f"📥 *Sources ({len(srcs)}):*",
        *src_lines,
        f"📤 *Destinations ({len(dsts)}):*",
        *dst_lines,
        "",
        "🛠 *Settings*",
        f"• Send mode: {mode}",
        f"• Content: {content_labels.get(rule['content_mode'], rule['content_mode'])}",
        f"• Delay: {rule['delay']} seconds",
        f"• URL Preview: {_yn(rule['url_preview'])}",
        f"• Remove Links: {_yn(rule['remove_links'])}",
        f"• Delete Sync: {_yn(rule['sync_deletes'])}",
        f"• Text Replacements: {len(reps)}",
        "",
        "🔤 *Keyword Filters*",
        f"• Whitelist: {len(wl)} " + (f"({', '.join(wl)})" if wl else ""),
        f"• Blacklist: {len(bl)} " + (f"({', '.join(bl)})" if bl else ""),
    ]
    return "\n".join(lines)


# --------------------------------------------------------------- basic commands
@bot.on(events.NewMessage(pattern=r"^/start$"))
async def cmd_start(event):
    if not await allowed(event):
        return
    pending.pop(event.sender_id, None)
    db.ensure_user(event.sender_id)
    await event.respond(
        "👋 *Welcome to AMFBot — Auto Message Forwarder*\n\n"
        "I copy messages from source channels to destination channels using your "
        "own Telegram account.\n\n"
        "*Getting started*\n"
        "1. /login — sign in with your phone number + OTP\n"
        "2. /add_rule — create a forwarding rule\n"
        "3. /source — add channels to copy *from*\n"
        "4. /destination — add channels to forward *to*\n"
        "5. /start_forwarding — go live\n\n"
        "Use /config any time to see everything. /cancel aborts a step.",
        parse_mode="md",
    )


@bot.on(events.NewMessage(pattern=r"^/cancel$"))
async def cmd_cancel(event):
    if not await allowed(event):
        return
    state = pending.pop(event.sender_id, None)
    # tear down a half-finished login client if any
    if state and state.get("client"):
        try:
            await state["client"].disconnect()
        except Exception:  # noqa: BLE001
            pass
    await event.respond("Cancelled." if state else "Nothing to cancel.")


# --------------------------------------------------------------- login / logout
@bot.on(events.NewMessage(pattern=r"^/login$"))
async def cmd_login(event):
    if not await allowed(event):
        return
    db.ensure_user(event.sender_id)
    pending[event.sender_id] = {"action": "phone"}
    await event.respond(
        "📲 Send me your phone number in international format, e.g. `+14155550123`.\n"
        "Send /cancel to abort.",
        parse_mode="md",
    )


async def _handle_phone(event, state):
    phone = event.raw_text.strip().replace(" ", "")
    client = forwarder.build_client()
    await client.connect()
    try:
        sent = await client.send_code_request(phone)
    except Exception as exc:  # noqa: BLE001
        await client.disconnect()
        pending.pop(event.sender_id, None)
        await event.respond(f"❌ Could not send code: {exc}\nTry /login again.")
        return
    state.update(action="code", client=client, phone=phone, hash=sent.phone_code_hash)
    await event.respond(
        "✅ Code sent. Open Telegram, then send me the login code here.\n\n"
        "⚠️ Telegram may cancel a code that's typed normally. Type it with spaces "
        "between the digits, e.g. `1 2 3 4 5`.",
        parse_mode="md",
    )


async def _handle_code(event, state):
    code = event.raw_text.strip().replace(" ", "")
    client = state["client"]
    try:
        await client.sign_in(phone=state["phone"], code=code, phone_code_hash=state["hash"])
    except SessionPasswordNeededError:
        state["action"] = "password"
        await event.respond("🔐 Two-step verification is on. Send me your password.")
        return
    except (PhoneCodeInvalidError, PhoneCodeExpiredError):
        await event.respond("❌ That code is invalid or expired. Send /login to retry.")
        await client.disconnect()
        pending.pop(event.sender_id, None)
        return
    await _finish_login(event, state)


async def _handle_password(event, state):
    client = state["client"]
    try:
        await client.sign_in(password=event.raw_text.strip())
    except PasswordHashInvalidError:
        await event.respond("❌ Wrong password. Try again, or /cancel.")
        return
    await _finish_login(event, state)


async def _finish_login(event, state):
    client = state["client"]
    session_str = client.session.save()
    db.set_session(event.sender_id, state["phone"], session_str)
    forwarder.adopt_client(event.sender_id, client)
    pending.pop(event.sender_id, None)
    me = await client.get_me()
    await event.respond(
        f"🎉 Logged in as *{me.first_name or ''}* (@{me.username or 'no-username'}).\n"
        "Now create a rule with /add_rule.",
        parse_mode="md",
    )


@bot.on(events.NewMessage(pattern=r"^/logout$"))
async def cmd_logout(event):
    if not await allowed(event):
        return
    uid = event.sender_id
    db.set_forwarding(uid, False)
    client = forwarder.clients.get(uid)
    if client:
        try:
            await client.log_out()
        except Exception:  # noqa: BLE001
            pass
    await forwarder.stop_client(uid)
    db.clear_user(uid)
    pending.pop(uid, None)
    await event.respond("👋 Logged out. All your rules and session data were deleted.")


# --------------------------------------------------------------- rules
@bot.on(events.NewMessage(pattern=r"^/add_rule$"))
async def cmd_add_rule(event):
    if not await allowed(event) or not await require_login(event):
        return
    pending[event.sender_id] = {"action": "rule_name"}
    await event.respond("📝 Send a name for the new rule (e.g. `News mirror`).", parse_mode="md")


async def _handle_rule_name(event, state):
    name = event.raw_text.strip()[:64]
    rule_id = db.add_rule(event.sender_id, name)
    db.set_active_rule(event.sender_id, rule_id)
    pending.pop(event.sender_id, None)
    await event.respond(
        f"✅ Created *Rule {rule_id}: {name}* and selected it.\n"
        "Add channels with /source and /destination.",
        parse_mode="md",
    )


@bot.on(events.NewMessage(pattern=r"^/rules$"))
async def cmd_rules(event):
    if not await allowed(event) or not await require_login(event):
        return
    rules = db.get_rules(event.sender_id)
    if not rules:
        await event.respond("You have no rules yet. Create one with /add_rule.")
        return
    active = db.get_user(event.sender_id)["active_rule_id"]
    lines = ["*Your forwarding rules:*"]
    for r in rules:
        star = " ⭐️" if r["id"] == active else ""
        st = "🟢" if r["active"] else "⚪️"
        n_src = len(db.get_chat_ids(r["id"], "source"))
        n_dst = len(db.get_chat_ids(r["id"], "destination"))
        lines.append(f"{st} `#{r['id']}` *{r['name']}* — {n_src} src → {n_dst} dst{star}")
    lines.append("\n⭐️ = currently selected. Use /set_rule to switch.")
    await event.respond("\n".join(lines), parse_mode="md")


@bot.on(events.NewMessage(pattern=r"^/config$"))
async def cmd_config(event):
    if not await allowed(event) or not await require_login(event):
        return
    rules = db.get_rules(event.sender_id)
    if not rules:
        await event.respond("No rules configured yet. Use /add_rule.")
        return
    user = db.get_user(event.sender_id)
    header = "▶️ forwarding: " + ("🟢 ON" if user["forwarding_active"] else "🔴 OFF")
    blocks = [header] + [rule_summary(r) for r in rules]
    await event.respond("\n\n".join(blocks), parse_mode="md")


@bot.on(events.NewMessage(pattern=r"^/set_rule$"))
async def cmd_set_rule(event):
    if not await allowed(event) or not await require_login(event):
        return
    rules = db.get_rules(event.sender_id)
    if not rules:
        await event.respond("No rules yet. Use /add_rule.")
        return
    pending[event.sender_id] = {"action": "set_rule"}
    listing = "\n".join(f"`#{r['id']}` {r['name']}" for r in rules)
    await event.respond(f"Send the number of the rule to select:\n{listing}", parse_mode="md")


async def _handle_set_rule(event, state):
    rid = _parse_id(event.raw_text)
    rule = db.get_rule(rid) if rid else None
    if not rule or rule["user_id"] != event.sender_id:
        await event.respond("No rule with that number. Try again or /cancel.")
        return
    db.set_active_rule(event.sender_id, rid)
    pending.pop(event.sender_id, None)
    await event.respond(f"⭐️ Selected *Rule {rid}: {rule['name']}*.", parse_mode="md")


@bot.on(events.NewMessage(pattern=r"^/toggle_rule$"))
async def cmd_toggle_rule(event):
    if not await allowed(event) or not await require_login(event):
        return
    rules = db.get_rules(event.sender_id)
    if not rules:
        await event.respond("No rules yet. Use /add_rule.")
        return
    pending[event.sender_id] = {"action": "toggle_rule"}
    listing = "\n".join(
        f"`#{r['id']}` {'🟢' if r['active'] else '⚪️'} {r['name']}" for r in rules
    )
    await event.respond(f"Send the number of the rule to toggle:\n{listing}", parse_mode="md")


async def _handle_toggle_rule(event, state):
    rid = _parse_id(event.raw_text)
    rule = db.get_rule(rid) if rid else None
    if not rule or rule["user_id"] != event.sender_id:
        await event.respond("No rule with that number. Try again or /cancel.")
        return
    now = db.toggle_rule(rid)
    pending.pop(event.sender_id, None)
    await event.respond(
        f"Rule {rid} is now {'🟢 active' if now else '⚪️ inactive'}.")


@bot.on(events.NewMessage(pattern=r"^/delete_rule$"))
async def cmd_delete_rule(event):
    if not await allowed(event) or not await require_login(event):
        return
    rules = db.get_rules(event.sender_id)
    if not rules:
        await event.respond("No rules to delete.")
        return
    pending[event.sender_id] = {"action": "delete_rule"}
    listing = "\n".join(f"`#{r['id']}` {r['name']}" for r in rules)
    await event.respond(f"⚠️ Send the number of the rule to *delete*:\n{listing}", parse_mode="md")


async def _handle_delete_rule(event, state):
    rid = _parse_id(event.raw_text)
    rule = db.get_rule(rid) if rid else None
    if not rule or rule["user_id"] != event.sender_id:
        await event.respond("No rule with that number. Try again or /cancel.")
        return
    db.delete_rule(rid)
    if db.get_user(event.sender_id)["active_rule_id"] == rid:
        db.set_active_rule(event.sender_id, None)
    pending.pop(event.sender_id, None)
    await event.respond(f"🗑 Deleted rule {rid}.")


@bot.on(events.NewMessage(pattern=r"^/edit_rule$"))
async def cmd_edit_rule(event):
    if not await allowed(event) or not await require_login(event):
        return
    rule = await require_active_rule(event)
    if not rule:
        return
    pending[event.sender_id] = {"action": "edit_rule"}
    await event.respond(
        f"Editing *Rule {rule['id']}: {rule['name']}*. Send one of:\n"
        "• `name <new name>` — rename\n"
        "• `mode copy` / `mode forward` — clean re-post vs *Forwarded from*\n"
        "• `delay <seconds>` — wait before forwarding\n"
        "• `preview on` / `preview off` — link previews\n"
        "• `links off` / `links on` — strip URLs from text\n"
        "• `content all|text|photo|video|media|admin` — what to forward "
        "(admin = only posts from channel admins)\n"
        "• `deletes on` / `deletes off` — mirror deletions from the source\n"
        "• `replace <find> => <replace>` — add a text replacement "
        "(use empty replace to delete text)\n"
        "• `replace clear` — remove all replacements",
        parse_mode="md",
    )


async def _handle_edit_rule(event, state):
    rule = active_rule(event.sender_id)
    if not rule:
        pending.pop(event.sender_id, None)
        await event.respond("No rule selected.")
        return
    txt = event.raw_text.strip()
    low = txt.lower()
    rid = rule["id"]
    if low.startswith("name "):
        db.rename_rule(rid, txt[5:].strip()[:64])
        await event.respond("✅ Renamed.")
    elif low in ("mode copy", "mode forward"):
        db.set_copy_mode(rid, low.split()[1])
        await event.respond(f"✅ Mode set to `{low.split()[1]}`.", parse_mode="md")
    elif low.startswith("delay "):
        try:
            secs = max(0, int(low.split()[1]))
        except (IndexError, ValueError):
            await event.respond("Use `delay <seconds>`, e.g. `delay 5`.")
            return
        db.set_setting(rid, "delay", secs)
        await event.respond(f"✅ Delay set to {secs}s.")
    elif low in ("preview on", "preview off"):
        db.set_setting(rid, "url_preview", 1 if low.endswith("on") else 0)
        await event.respond("✅ Link preview " + ("enabled." if low.endswith("on") else "disabled."))
    elif low in ("links on", "links off"):
        # "links off" == remove links
        db.set_setting(rid, "remove_links", 1 if low.endswith("off") else 0)
        await event.respond("✅ Remove-links " + ("enabled." if low.endswith("off") else "disabled."))
    elif low in ("deletes on", "deletes off"):
        db.set_setting(rid, "sync_deletes", 1 if low.endswith("on") else 0)
        await event.respond("✅ Delete-sync " + ("enabled." if low.endswith("on") else "disabled."))
    elif low.startswith("content "):
        mode = low.split(maxsplit=1)[1].strip()
        if mode not in ("all", "text", "photo", "video", "media", "admin"):
            await event.respond("Choose: all, text, photo, video, media, or admin.")
            return
        db.set_content_mode(rid, mode)
        await event.respond(f"✅ Content mode set to `{mode}`.", parse_mode="md")
    elif low == "replace clear":
        db.clear_replacements(rid)
        await event.respond("✅ Cleared all text replacements.")
    elif low.startswith("replace "):
        body = txt[len("replace "):]
        if "=>" not in body:
            await event.respond("Format: `replace old text => new text`.", parse_mode="md")
            return
        find, repl = body.split("=>", 1)
        find = find.strip()
        if not find:
            await event.respond("The text to find can't be empty.")
            return
        db.add_replacement(rid, find, repl.strip())
        await event.respond(f"✅ Will replace `{find}` → `{repl.strip()}`.", parse_mode="md")
    else:
        await event.respond("Didn't recognise that. Send /edit_rule again to see the options.")
        return
    pending.pop(event.sender_id, None)


# --------------------------------------------------------------- sources / destinations
@bot.on(events.NewMessage(pattern=r"^/source$"))
async def cmd_source(event):
    await _start_picker(event, "source")


@bot.on(events.NewMessage(pattern=r"^/destination$"))
async def cmd_destination(event):
    await _start_picker(event, "destination")


def _picker_text(state) -> str:
    role = state["role"]
    verb = "copy from" if role == "source" else "forward to"
    lines = [f"*Select {role}s to {verb} for rule '{state['rule_name']}':*", ""]
    for i, (_cid, title) in enumerate(state["items"], 1):
        mark = "✅ " if (i - 1) in state["selected"] else ""
        lines.append(f"`{i}.` {mark}{title}")
    lines.append("")
    lines.append("Tap a number to select/deselect, then *Done*.")
    return "\n".join(lines)


def _picker_buttons(state):
    rows, row = [], []
    for i in range(1, len(state["items"]) + 1):
        label = f"✅{i}" if (i - 1) in state["selected"] else str(i)
        row.append(Button.inline(label, f"pk:{i - 1}".encode()))
        if len(row) == 5:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([Button.inline("✅ Done", b"pk:done")])
    rows.append([Button.inline("⌨️ Type manually instead", b"pk:type")])
    return rows


async def _start_picker(event, role):
    if not await allowed(event) or not await require_login(event):
        return
    rule = await require_active_rule(event)
    if not rule:
        return
    try:
        items = await forwarder.list_dialogs(event.sender_id)
    except Exception as exc:  # noqa: BLE001
        await event.respond(f"⚠️ {exc}")
        return
    if not items:
        pending[event.sender_id] = {"action": "add", "role": role}
        await event.respond(
            f"I couldn't list any channels/groups on your account.\n"
            f"Send the {role} channel(s) as @username / id / t.me link "
            f"(space or newline separated).",
        )
        return
    pending[event.sender_id] = {
        "action": "pick", "role": role, "rule_id": rule["id"],
        "rule_name": rule["name"], "items": items, "selected": set(),
    }
    await event.respond(_picker_text(pending[event.sender_id]),
                        parse_mode="md", buttons=_picker_buttons(pending[event.sender_id]))


@bot.on(events.CallbackQuery(pattern=b"pk:"))
async def on_pick(event):
    if not config.is_allowed(event.sender_id):
        return
    data = event.data.decode()[3:]
    state = pending.get(event.sender_id)

    if data.startswith("refresh:"):
        role = data.split(":", 1)[1]
        await event.answer("Checking pinned chats…")
        await _start_picker(event, role)
        return

    if not state or state.get("action") != "pick":
        await event.answer("This menu expired — run the command again.", alert=True)
        return

    if data == "type":
        pending[event.sender_id] = {"action": "add", "role": state["role"]}
        await event.edit(
            f"OK — send the {state['role']} channel(s) as @username / id / t.me link "
            "(space or newline separated)."
        )
        return

    if data == "done":
        rule = db.get_rule(state["rule_id"])
        if not rule:
            await event.answer("Rule no longer exists.", alert=True)
            pending.pop(event.sender_id, None)
            return
        added = []
        for idx in sorted(state["selected"]):
            cid, title = state["items"][idx]
            if db.add_chat(state["rule_id"], state["role"], cid, title, title):
                added.append(title)
        pending.pop(event.sender_id, None)
        summary = ("✅ Added " + ", ".join(added)) if added else "Nothing selected."
        await event.edit(f"{summary}\n\nRule *{rule['name']}* updated.", parse_mode="md")
        return

    # toggle a number
    try:
        idx = int(data)
    except ValueError:
        await event.answer()
        return
    if idx in state["selected"]:
        state["selected"].discard(idx)
    else:
        state["selected"].add(idx)
    await event.answer()
    await event.edit(_picker_text(state), parse_mode="md", buttons=_picker_buttons(state))


async def _handle_add_chat(event, state):
    rule = active_rule(event.sender_id)
    if not rule:
        pending.pop(event.sender_id, None)
        await event.respond("No rule selected.")
        return
    role = state["role"]
    refs = split_refs(event.raw_text)
    added, failed = [], []
    for ref in refs:
        try:
            chat_id, title = await forwarder.resolve_chat(event.sender_id, ref)
        except Exception as exc:  # noqa: BLE001
            failed.append(f"{ref} ({exc})")
            continue
        if db.add_chat(rule["id"], role, chat_id, title, ref):
            added.append(title)
        else:
            failed.append(f"{title} (already added)")
    pending.pop(event.sender_id, None)
    msg = []
    if added:
        msg.append(f"✅ Added {role}s: " + ", ".join(added))
    if failed:
        msg.append("⚠️ Skipped: " + "; ".join(failed))
    await event.respond("\n".join(msg) or "Nothing added.")


@bot.on(events.NewMessage(pattern=r"^/remove_source$"))
async def cmd_remove_source(event):
    await _start_remove(event, "source")


@bot.on(events.NewMessage(pattern=r"^/remove_destination$"))
async def cmd_remove_destination(event):
    await _start_remove(event, "destination")


async def _start_remove(event, role):
    if not await allowed(event) or not await require_login(event):
        return
    rule = await require_active_rule(event)
    if not rule:
        return
    chats = db.get_chats(rule["id"], role)
    if not chats:
        await event.respond(f"This rule has no {role}s.")
        return
    mapping = {str(i + 1): c["chat_id"] for i, c in enumerate(chats)}
    pending[event.sender_id] = {"action": "remove", "role": role, "map": mapping}
    listing = "\n".join(f"`{i + 1}` {c['title']}" for i, c in enumerate(chats))
    await event.respond(
        f"Send the number of the {role} to remove:\n{listing}", parse_mode="md"
    )


async def _handle_remove(event, state):
    rule = active_rule(event.sender_id)
    if not rule:
        pending.pop(event.sender_id, None)
        await event.respond("No rule selected.")
        return
    key = event.raw_text.strip()
    chat_id = state["map"].get(key)
    if chat_id is None:
        await event.respond("No item with that number. Try again or /cancel.")
        return
    db.remove_chat(rule["id"], state["role"], chat_id)
    pending.pop(event.sender_id, None)
    await event.respond(f"🗑 Removed from {state['role']}s.")


# --------------------------------------------------------------- keywords
@bot.on(events.NewMessage(pattern=r"^/whitelist_keywords$"))
async def cmd_whitelist(event):
    await _start_keywords(event, "whitelist")


@bot.on(events.NewMessage(pattern=r"^/blacklist_keywords$"))
async def cmd_blacklist(event):
    await _start_keywords(event, "blacklist")


async def _start_keywords(event, kind):
    if not await allowed(event) or not await require_login(event):
        return
    rule = await require_active_rule(event)
    if not rule:
        return
    current = db.get_keywords(rule["id"], kind)
    pending[event.sender_id] = {"action": "keywords", "kind": kind}
    note = (
        "Only messages containing at least one word will be forwarded."
        if kind == "whitelist"
        else "Messages containing any of these words will be skipped."
    )
    await event.respond(
        f"*{kind.title()} keywords* — {note}\n"
        f"Current: {', '.join(current) or '—'}\n\n"
        "Send a comma-separated list to *replace* it (matching is case-insensitive).\n"
        "Send `clear` to remove all.",
        parse_mode="md",
    )


async def _handle_keywords(event, state):
    rule = active_rule(event.sender_id)
    if not rule:
        pending.pop(event.sender_id, None)
        await event.respond("No rule selected.")
        return
    kind = state["kind"]
    txt = event.raw_text.strip()
    db.clear_keywords(rule["id"], kind)
    if txt.lower() == "clear":
        pending.pop(event.sender_id, None)
        await event.respond(f"Cleared {kind} keywords.")
        return
    words = [w.strip() for w in txt.split(",") if w.strip()]
    for w in words:
        db.add_keyword(rule["id"], kind, w)
    pending.pop(event.sender_id, None)
    await event.respond(f"✅ {kind.title()} set to: {', '.join(words) or '—'}")


# --------------------------------------------------------------- forwarding on/off
@bot.on(events.NewMessage(pattern=r"^/start_forwarding$"))
async def cmd_start_forwarding(event):
    if not await allowed(event) or not await require_login(event):
        return
    uid = event.sender_id
    if uid not in forwarder.clients:
        user = db.get_user(uid)
        ok = await forwarder.start_client(uid, user["session"] or "")
        if not ok:
            await event.respond("⚠️ Your session expired. Please /login again.")
            return
    rules = db.get_active_rules(uid)
    ready = [r for r in rules if db.get_chat_ids(r["id"], "source") and db.get_chat_ids(r["id"], "destination")]
    if not ready:
        await event.respond(
            "No active rule has both a source and a destination. "
            "Check /config, then try again."
        )
        return
    db.set_forwarding(uid, True)
    await event.respond(
        f"🟢 *Forwarding started* for {len(ready)} rule(s). New messages will be copied.",
        parse_mode="md",
    )


@bot.on(events.NewMessage(pattern=r"^/stop_forwarding$"))
async def cmd_stop_forwarding(event):
    if not await allowed(event) or not await require_login(event):
        return
    db.set_forwarding(event.sender_id, False)
    await event.respond("🔴 *Forwarding stopped.*", parse_mode="md")


@bot.on(events.NewMessage(pattern=r"^/forward_old$"))
async def cmd_forward_old(event):
    if not await allowed(event) or not await require_login(event):
        return
    rule = await require_active_rule(event)
    if not rule:
        return
    if not (db.get_chat_ids(rule["id"], "source") and db.get_chat_ids(rule["id"], "destination")):
        await event.respond("This rule needs at least one source and one destination first.")
        return
    if event.sender_id not in forwarder.clients:
        ok = await forwarder.start_client(event.sender_id, db.get_user(event.sender_id)["session"] or "")
        if not ok:
            await event.respond("⚠️ Your session expired. Please /login again.")
            return
    pending[event.sender_id] = {"action": "backfill", "rule_id": rule["id"]}
    await event.respond(
        f"⏮ *Backfill old messages* for rule *{rule['name']}*.\n"
        "How many of the most recent messages from each source should I copy? "
        "(e.g. `50`, max 1000)",
        parse_mode="md",
    )


async def _handle_backfill(event, state):
    try:
        count = int(event.raw_text.strip())
    except ValueError:
        await event.respond("Send a number, e.g. `50`, or /cancel.", parse_mode="md")
        return
    count = max(1, min(count, 1000))
    rule = db.get_rule(state["rule_id"])
    if not rule:
        pending.pop(event.sender_id, None)
        await event.respond("That rule no longer exists.")
        return
    pending.pop(event.sender_id, None)
    await event.respond(f"⏳ Copying up to {count} message(s) per source… this can take a while.")
    try:
        done = await forwarder.backfill(event.sender_id, rule, count)
    except Exception as exc:  # noqa: BLE001
        await event.respond(f"❌ Backfill stopped: {exc}")
        return
    await event.respond(f"✅ Backfill complete — copied {done} message(s).")


# --------------------------------------------------------------- catch-all (flow input)
@bot.on(events.NewMessage(func=lambda e: e.is_private and not (e.raw_text or "").startswith("/")))
async def catch_all(event):
    if not config.is_allowed(event.sender_id):
        return
    state = pending.get(event.sender_id)
    if not state:
        await event.respond("Not sure what you mean. Send /start to see what I can do.")
        return
    action = state["action"]
    handlers = {
        "phone": _handle_phone,
        "code": _handle_code,
        "password": _handle_password,
        "rule_name": _handle_rule_name,
        "set_rule": _handle_set_rule,
        "toggle_rule": _handle_toggle_rule,
        "delete_rule": _handle_delete_rule,
        "edit_rule": _handle_edit_rule,
        "add": _handle_add_chat,
        "remove": _handle_remove,
        "keywords": _handle_keywords,
        "backfill": _handle_backfill,
    }
    fn = handlers.get(action)
    if fn:
        await fn(event, state)


def _parse_id(text: str):
    t = text.strip().lstrip("#").strip()
    try:
        return int(t)
    except ValueError:
        return None


# --------------------------------------------------------------- startup
SESSION_PATH = os.path.join(config.DATA_DIR, "amf_bot_session.session")

INITIAL_BACKOFF = 5  # seconds
MAX_RETRIES = 8


def _remove_session_file() -> None:
    """Delete the (possibly corrupted / blacklisted) bot session file."""
    try:
        if os.path.exists(SESSION_PATH):
            os.remove(SESSION_PATH)
            log.warning("Removed session file at %s", SESSION_PATH)
    except OSError as exc:  # noqa: BLE001
        log.error("Failed to remove session file %s: %s", SESSION_PATH, exc)


async def _start_bot_with_retry() -> bool:
    """Start the bot client with exponential backoff on auth failures.

    Returns True if the bot started successfully, False if it exhausted
    all retries and should exit gracefully.
    """
    delay = INITIAL_BACKOFF
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            await bot.start(bot_token=config.BOT_TOKEN)
            return True
        except AuthKeyDuplicatedError as exc:
            log.error(
                "AuthKeyDuplicatedError on attempt %d/%d: %s. "
                "The session was likely used from another IP; removing it.",
                attempt, MAX_RETRIES, exc,
            )
            _remove_session_file()
        except Exception as exc:  # noqa: BLE001
            log.error(
                "Failed to start bot on attempt %d/%d: %s", attempt, MAX_RETRIES, exc
            )

        if attempt == MAX_RETRIES:
            break

        log.warning("Retrying bot start in %d seconds...", delay)
        await asyncio.sleep(delay)
        delay *= 2

    log.error(
        "Exhausted %d retries starting the bot. Exiting gracefully instead of "
        "crash-looping.", MAX_RETRIES,
    )
    return False


async def main():
    config.validate()
    db.connect()

    started = await _start_bot_with_retry()
    if not started:
        return

    await bot(functions.bots.SetBotCommandsRequest(
        scope=BotCommandScopeDefault(),
        lang_code="",
        commands=[BotCommand(command=c, description=d) for c, d in COMMANDS],
    ))
    await forwarder.resume_all()
    log.info("AMFBot is running.")
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
