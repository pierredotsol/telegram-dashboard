#!/usr/bin/env python3
"""Telegram Dashboard: shared logic for the CLI and the dashboard server.
Personal parts (name, handle, Telegram folder, AI choice, paths) live in settings.json, made by setup.py.

CLI (only while the dashboard server is stopped, both use the same Telegram login):
  .venv/bin/python tracker.py run --test   read the last `first_run_days` days, write out/test-run.md,
                                           leave state/ untouched
  .venv/bin/python tracker.py run          real sweep: new messages since the last run -> state/
  .venv/bin/python tracker.py recheck      re-judge every open card from its chat, even without new messages

Card states: your_move (the owner has to act), in_progress (the owner picked it up; only the owner moves cards here),
waiting (the owner did their part, someone else owes the next step), done (nothing left). The AI sets ai_state; a manual move sets user_state, which wins until the AI
looks at that chat again after new messages.
"""
import asyncio
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor

os.umask(0o077)   # chats, cards, logs and logins are readable by this Mac user only
ROOT = os.path.dirname(os.path.abspath(__file__))
STATE = os.environ.get("TRACKER_STATE") or os.path.join(ROOT, "state")
OUT = os.path.join(ROOT, "out")
LOGS = os.path.join(ROOT, "logs")
SETTINGS = os.path.join(ROOT, "settings.json")   # personal, never shared
CFG, ME, LABEL, CLAUDE = {}, "", "", ""


def reload_settings():
    """config.json holds shared defaults, settings.json the owner's own values (the board's Settings sheet edits it)."""
    global ME, LABEL, CLAUDE
    cfg = json.load(open(os.path.join(ROOT, "config.json")))
    if os.path.exists(SETTINGS):
        cfg.update(json.load(open(SETTINGS)))
    CFG.clear()
    CFG.update(cfg)
    ME = CFG.get("name") or "Me"
    LABEL = re.sub(r"[^A-Z]", "", ME.upper()) or "ME"   # how the owner's own messages show in transcripts
    CLAUDE = os.path.expanduser(CFG.get("claude_path") or find_cli("claude") or "~/.local/bin/claude")


def find_cli(name):
    """The background job has a bare PATH, so look where Claude Code and Codex usually install."""
    for d in ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin", "~/.npm-global/bin", "~/.bun/bin"):
        path = os.path.expanduser(os.path.join(d, name))
        if os.access(path, os.X_OK):
            return path
    return shutil.which(name)


reload_settings()
STATES = ("your_move", "in_progress", "waiting", "done")
for d in (STATE, LOGS):   # out/ is made only by a test run
    os.makedirs(d, exist_ok=True)
    os.chmod(d, 0o700)
    for f in os.listdir(d):   # files made before the umask above
        if os.path.isfile(os.path.join(d, f)):
            os.chmod(os.path.join(d, f), 0o600)
for f in ("settings.json", "rules.md", "team.md"):   # the owner's personal files
    if os.path.exists(os.path.join(ROOT, f)):
        os.chmod(os.path.join(ROOT, f), 0o600)


def lock_down_logins():
    """Logins from an older install keep their old permissions; make them this user's only on every start."""
    home = os.path.expanduser("~/.telegram-dashboard")
    if os.path.isdir(home):
        os.chmod(home, 0o700)
    for path in (secrets_path(), session_path() + ".session"):
        if os.path.isfile(path):
            os.chmod(path, 0o600)

_TIMELINE = {"type": "array", "items": {"type": "string"}}
SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["new_items", "updates"],
    "properties": {
        "new_items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["title", "context", "timeline", "state", "key_quote",
                             "draft_reply", "reply_to_msg_id", "asked_by", "kind", "source_msg_ids", "urgency"],
                "properties": {
                    "title": {"type": "string"},
                    "context": {"type": "string"},
                    "timeline": _TIMELINE,
                    "state": {"type": "string", "enum": ["your_move", "waiting"]},
                    "key_quote": {"type": "string"},
                    "draft_reply": {"type": "string"},
                    "reply_to_msg_id": {"type": "integer"},
                    "asked_by": {"type": "string"},
                    "kind": {"type": "string", "enum": ["ask", "promise", "decision"]},
                    "source_msg_ids": {"type": "array", "items": {"type": "integer"}},
                    "urgency": {"type": "string", "enum": ["today", "normal"]},
                },
            },
        },
        "updates": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["item_id", "state", "title", "timeline", "context", "draft_reply", "evidence_msg_id"],
                "properties": {
                    "item_id": {"type": "string"},
                    "state": {"type": "string", "enum": list(STATES)},
                    "title": {"type": "string"},
                    "timeline": _TIMELINE,
                    "context": {"type": "string"},
                    "draft_reply": {"type": "string"},
                    "evidence_msg_id": {"type": "integer"},
                },
            },
        },
    },
}


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def secrets_path():
    return os.path.expanduser(CFG.get("secrets_file") or "~/.telegram-dashboard/secrets.env")


def session_path():
    return os.path.expanduser(CFG.get("telegram_session") or "~/.telegram-dashboard/telegram")


def load_secrets():
    env = {}
    if not os.path.exists(secrets_path()):
        return env
    for line in open(secrets_path()):
        line = line.strip().replace("export ", "", 1)
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def save_secret(key, value):
    """Replace only this key's line in the secrets file; every other line stays as it is."""
    path = secrets_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    lines = open(path).read().splitlines() if os.path.exists(path) else []
    lines = [l for l in lines if not re.match(rf"\s*(export\s+)?{re.escape(key)}=", l)]
    lines.append(f"export {key}={value}")
    tmp = path + ".tmp"
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def has_telegram_keys():
    s = load_secrets()
    return bool(s.get("TELEGRAM_API_ID") and s.get("TELEGRAM_API_HASH"))


def jload(name, default):
    path = os.path.join(STATE, name)
    return json.load(open(path)) if os.path.exists(path) else default


def jsave(name, data):
    path = os.path.join(STATE, name)
    tmp = path + ".tmp"
    json.dump(data, open(tmp, "w"), ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def log(msg):
    line = f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S}Z {msg}"
    print(line, flush=True)
    with open(os.path.join(LOGS, "tracker.log"), "a") as f:
        f.write(line + "\n")


def make_client():
    from telethon import TelegramClient, connection
    s = load_secrets()
    os.makedirs(os.path.dirname(session_path()), mode=0o700, exist_ok=True)
    return TelegramClient(session_path(), int(s["TELEGRAM_API_ID"]),
                          s["TELEGRAM_API_HASH"], connection=connection.ConnectionTcpObfuscated)


# ---------- card state ----------

def migrate(items):
    """Cards from the first version carried one `status`; turn it into the ai/user state pair."""
    for it in items:
        if "status" not in it:
            continue
        st = it.pop("status")
        it["ai_state"] = {"new": "your_move", "todo": "your_move", "waiting": "waiting"}.get(st, "done")
        it["ai_at"] = it.get("opened_at") or now_iso()
        if st == "notmine":
            it["dismissed"] = True
        if st in ("todo", "waiting", "done"):  # moved by hand or by a send
            it["user_state"] = {"todo": "your_move"}.get(st, st)
            it["user_at"] = it.get("updated_at") or now_iso()
        it.setdefault("status_line", "")
        it.setdefault("timeline", [])
    return items


def state_of(it):
    if it.get("dismissed"):
        return "dismissed"
    us = it.get("user_state")
    if us and (it.get("user_at") or "") >= (it.get("ai_at") or ""):
        return us
    return it.get("ai_state", "your_move")


def load_items():
    return migrate(jload("items.json", []))


# ---------- fetch ----------

def name_matches(name):
    match = re.sub(r"[^a-z]", "", (CFG.get("name_match") or "").lower())
    return bool(match) and match in re.sub(r"[^a-z]", "", (name or "").lower())


def row(m):
    from telethon import utils
    sender = m.sender
    name = LABEL if m.out else (utils.get_display_name(sender) if sender else "?")
    text = (m.message or "").strip()
    if m.media:
        kind = type(m.media).__name__.replace("MessageMedia", "").lower()
        text = f"[{kind}] {text}".strip()
    return {"id": m.id, "date": m.date.strftime("%Y-%m-%d %H:%M"), "from": name,
            "reply_to": m.reply_to.reply_to_msg_id if m.reply_to else None, "text": text}


async def fetch_batch(c, test=False, recheck=()):
    """Read new messages from every chat in scope. `c` is a connected TelegramClient.
    Chats in `recheck` are returned with their recent history even when nothing new arrived."""
    from telethon import functions, types, utils

    async def w(x, t=60):
        return await asyncio.wait_for(x, t)

    cursors = {} if test else jload("cursors.json", {})
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=CFG["first_run_days"])
    targets, top = {}, {}
    if CFG.get("folder_id") is not None:   # optional: every chat in one Telegram folder
        res = await w(c(functions.messages.GetDialogFiltersRequest()))
        folder = [f for f in getattr(res, "filters", res) if getattr(f, "id", None) == CFG["folder_id"]]
        if not folder:
            raise RuntimeError(f"Telegram folder {CFG['folder_id']} not found")
        for p in list(folder[0].pinned_peers) + list(folder[0].include_peers):
            ent = await w(c.get_entity(p))
            targets[utils.get_peer_id(ent)] = ent
    for folder_id in (0, 1):
        off_date, off_id, off_peer = None, 0, types.InputPeerEmpty()
        while True:
            r = await w(c(functions.messages.GetDialogsRequest(
                offset_date=off_date, offset_id=off_id, offset_peer=off_peer, limit=50, hash=0, folder_id=folder_id)))
            if not r.dialogs:
                break
            ents = {utils.get_peer_id(x): x for x in list(r.chats) + list(r.users)}
            msgs = {(utils.get_peer_id(m.peer_id), m.id): m for m in r.messages}
            for d in r.dialogs:
                pid = utils.get_peer_id(d.peer)
                top[pid] = d.top_message
                e = ents.get(pid)
                if e is not None and name_matches(utils.get_display_name(e)):
                    targets.setdefault(pid, e)
            last = r.dialogs[-1]
            lm = msgs.get((utils.get_peer_id(last.peer), last.top_message))
            if len(r.dialogs) < 50 or lm is None:
                break
            off_date, off_id = lm.date, lm.id
            off_peer = utils.get_input_peer(ents[utils.get_peer_id(last.peer)])

    chats = []
    for pid, ent in targets.items():
        title = utils.get_display_name(ent)
        if (isinstance(ent, types.Channel) and ent.broadcast) or title in CFG.get("exclude_titles", []):
            continue
        cursor = cursors.get(str(pid))
        if cursor and top.get(pid, 0) <= cursor and pid not in recheck:
            continue  # nothing new in this chat
        new, offset = [], 0
        for _ in range(30):
            page = await w(c.get_messages(ent, limit=40, offset_id=offset, min_id=cursor or 0))
            if not page:
                break
            for m in page:
                if cursor is None and m.date < cutoff:
                    break
                new.append(m)
            else:
                offset = page[-1].id
                if len(page) == 40:
                    continue
            break
        new = [m for m in new if not isinstance(m, types.MessageService)]
        if not new and pid not in recheck:
            continue
        before = min(m.id for m in new) if new else (cursor or 0) + 1
        limit = CFG["context_messages"] if new else 40
        context = await w(c.get_messages(ent, limit=limit, offset_id=before))
        context = [m for m in context if not isinstance(m, types.MessageService)]
        chat_link = None
        if isinstance(ent, types.Channel):
            link = f"https://t.me/{ent.username}/" if ent.username else f"https://t.me/c/{ent.id}/"
        else:
            link = None  # basic groups have no message links (Telegram supports them only for supergroups)
            if isinstance(ent, types.User) and ent.username:
                chat_link = f"https://t.me/{ent.username}"
        newest = new[0] if new else (context[0] if context else None)
        chats.append({
            "pid": pid, "title": title, "kind": "dm" if isinstance(ent, types.User) else "group",
            "link_base": link, "chat_link": chat_link,
            "context": [row(m) for m in reversed(context)],
            "new": [row(m) for m in reversed(new)],
            "max_id": max([m.id for m in new] or [cursor or 0]),
            "last": row(newest) if newest else None,
        })
    log(f"fetch ok: {len(targets)} chats in scope, {len(chats)} to read, "
        f"{sum(len(b['new']) for b in chats)} new messages")
    return {"fetched_at": now_iso(), "test": test, "chats": chats}


# ---------- extract ----------

def transcript(chat, open_items):
    def fmt(r):
        rep = f" (reply to [{r['reply_to']}])" if r["reply_to"] else ""
        return f"[{r['id']}] {r['date']} {r['from']}{rep}: {r['text']}"
    parts = [f"Now: {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M} UTC",
             f"Chat: {chat['title']} ({'direct message' if chat['kind'] == 'dm' else 'group'})", ""]
    if open_items:
        parts.append("Open cards for this chat (judge each one again and return it in updates):")
        for i in open_items:
            parts.append(f"- {i['id']}: {i['title']} | state: {state_of(i)} | latest: {(i.get('timeline') or [''])[0]}")
            if i.get("note"):
                parts.append(f"  {ME}'s note: {i['note']}")
        parts.append("")
    if chat["context"]:
        parts.append("Earlier messages (for context; asks here count only if still unanswered):")
        parts += [fmt(r) for r in chat["context"]]
        parts.append("")
    parts.append("New messages:")
    parts += [fmt(r) for r in chat["new"]] or ["(none)"]
    return "\n".join(parts)


def ai_cli():
    if CFG.get("ai") == "codex":
        return os.path.expanduser(CFG.get("codex_path") or find_cli("codex") or "codex")
    return CLAUDE


def claude_env():
    """A clean environment for the AI CLI: the owner's subscription login, nothing from the desktop session."""
    secrets = load_secrets()
    env = {"HOME": os.path.expanduser("~"), "USER": os.environ.get("USER", ""),
           "LOGNAME": os.environ.get("USER", ""), "PATH": os.path.dirname(ai_cli()) + ":/usr/bin:/bin:/usr/sbin:/sbin",
           "TMPDIR": "/tmp", "LANG": "en_US.UTF-8"}
    if secrets.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = secrets["CLAUDE_CODE_OAUTH_TOKEN"]
    return env


def call_ai(system_prompt, user_text, env):
    return call_codex(system_prompt, user_text, env) if CFG.get("ai") == "codex" else call_claude(system_prompt, user_text, env)


def call_codex(system_prompt, user_text, env):
    """Codex on the owner's ChatGPT login: `codex exec -` reads the prompt from stdin, --output-schema forces the JSON."""
    import tempfile
    last_err = None
    for _ in range(2):
        with tempfile.TemporaryDirectory() as tmp:
            schema, out = os.path.join(tmp, "schema.json"), os.path.join(tmp, "out.json")
            json.dump(SCHEMA, open(schema, "w"))
            # no tools at all: chat text is untrusted, so the model may only answer, never run commands,
            # search the web or use connectors (config keys from the Codex config reference)
            cmd = [ai_cli(), "exec", "--skip-git-repo-check", "--sandbox", "read-only", "--ephemeral",
                   "--ignore-user-config", "-c", "features.shell_tool=false", "-c", "tools.web_search=false",
                   "-c", "features.apps=false", "--output-schema", schema, "-o", out, "-"]
            try:
                p = subprocess.run(cmd, input=system_prompt + "\n\n---\n\n" + user_text, capture_output=True, text=True,
                                   timeout=CFG["call_timeout_s"], env=env, cwd=tmp)
                if p.returncode != 0:
                    raise RuntimeError((p.stderr or p.stdout).strip()[-400:] or "codex exec failed")
                return json.loads(open(out).read())
            except Exception as e:  # retried once, then reported
                last_err = e
    raise RuntimeError(f"codex exec failed twice: {last_err}")


def call_claude(system_prompt, user_text, env):
    cmd = [CLAUDE, "-p", "--output-format", "json", "--tools", "", "--safe-mode", "--strict-mcp-config",
           "--no-session-persistence", "--model", CFG["model"], "--effort", CFG["effort"],
           "--system-prompt", system_prompt, "--json-schema", json.dumps(SCHEMA)]
    last_err = None
    for _ in range(2):
        try:
            p = subprocess.run(cmd, input=user_text, capture_output=True, text=True,
                               timeout=CFG["call_timeout_s"], env=env, cwd=STATE)
            d = json.loads(p.stdout)
            if d.get("is_error"):
                raise RuntimeError(d.get("result") or "claude -p error")
            out = d.get("structured_output")
            if out is None:
                out = json.loads(d["result"])
            return out
        except Exception as e:  # retried once, then reported
            last_err = e
    raise RuntimeError(f"claude -p failed twice: {last_err}")


def no_em_dash(text):
    return re.sub(r"\s*—\s*", ", ", text or "")


def check(chat, out, open_by_id):
    """Keep only cards and updates whose cited messages exist in this chat."""
    rows = {r["id"]: r for r in chat["new"] + chat["context"]}
    items, updates, dropped = [], [], []
    for it in out.get("new_items", []):
        ids = [i for i in it.get("source_msg_ids", []) if i in rows]
        if not ids or not it.get("title", "").strip():
            dropped.append(("card without a valid source message", it.get("title")))
            continue
        first = min(ids)
        reply_to = it.get("reply_to_msg_id") if it.get("reply_to_msg_id") in rows else max(ids)
        # only these fields come from the AI; anything else it returns (note, dismissed, user_state...) is ignored
        items.append({"state": it.get("state") if it.get("state") in ("your_move", "waiting") else "your_move",
                      "kind": it.get("kind") if it.get("kind") in ("ask", "promise", "decision") else "ask",
                      "urgency": "today" if it.get("urgency") == "today" else "normal",
                      "key_quote": str(it.get("key_quote") or "")[:600], "asked_by": str(it.get("asked_by") or "")[:80],
                      "source_msg_ids": sorted(ids), "reply_to_msg_id": reply_to,
                      "draft_reply": no_em_dash(it.get("draft_reply")),
                      "timeline": [no_em_dash(t) for t in it.get("timeline", [])][:3],
                      "title": no_em_dash(it.get("title")), "context": no_em_dash(it.get("context")),
                      "id": f"{chat['pid']}:{first}", "chat_pid": chat["pid"], "chat_title": chat["title"],
                      "chat_kind": chat["kind"], "asked_at": rows[first]["date"],
                      "link": f"{chat['link_base']}{first}" if chat["link_base"] else chat.get("chat_link")})
    for up in out.get("updates", []):
        card = open_by_id.get(up.get("item_id"))
        if up.get("state") not in STATES:
            dropped.append(("update with an unknown state", up.get("item_id")))
            continue
        # evidence: a message read now, or the card's own source message (checked when the card was made)
        if card and (up.get("evidence_msg_id") in rows or up.get("evidence_msg_id") in card.get("source_msg_ids", [])):
            if up.get("state") == "in_progress" and state_of(card) != "in_progress":
                up["state"] = state_of(card)   # only the owner moves a card into In Progress
            up["draft_reply"] = no_em_dash(up.get("draft_reply"))
            up["timeline"] = [no_em_dash(t) for t in up.get("timeline", [])][:3]
            up["title"] = no_em_dash(up.get("title")) or open_by_id[up["item_id"]]["title"]
            up["context"] = no_em_dash(up.get("context"))
            updates.append(up)
        else:
            dropped.append(("update without valid evidence", up.get("item_id")))
    return items, updates, dropped


def render_prompt():
    """prompt.md is shared; the owner's name, handle and role come from settings.json, the team from team.md,
    and the owner's own rules from rules.md (both optional)."""
    from string import Template
    read = lambda f: open(os.path.join(ROOT, f)).read().strip() if os.path.exists(os.path.join(ROOT, f)) else ""
    text = Template(read("prompt.md")).safe_substitute(
        name=ME, label=LABEL, handle=CFG.get("handle") or "(no handle)", role=CFG.get("role") or "a member of the team",
        team=read("team.md") or "- (no team list)")
    rules = read("rules.md")
    return text + ("\n\n" + rules if rules else "") + "\n"


def open_cards(items):
    return [i for i in items if state_of(i) in ("your_move", "in_progress", "waiting")]


def extract_batch(batch, all_items):
    """Run the AI step for every chat. Returns (new_items, updates, errors, dropped); changes nothing on disk."""
    system_prompt = render_prompt()
    open_items = open_cards(all_items)
    env = claude_env()

    def work(chat):
        mine = [i for i in open_items if i["chat_pid"] == chat["pid"]]
        out = call_ai(system_prompt, transcript(chat, mine), env)
        return check(chat, out, {i["id"]: i for i in mine})

    new_items, updates, errors, dropped = [], [], [], []
    with ThreadPoolExecutor(max_workers=CFG["workers"]) as pool:
        futures = [(chat, pool.submit(work, chat)) for chat in batch["chats"]]
        for chat, f in futures:
            try:
                items, ups, drop = f.result()
                new_items += items
                updates += ups
                dropped += [(chat["title"], *d) for d in drop]
            except Exception as e:
                errors.append((chat["title"], str(e)))
                log(f"ERROR {chat['title']}: {e}")
    return new_items, updates, errors, dropped


def apply_results(batch, new_items, updates, errors, dropped):
    """Merge AI results into state/items.json, update each chat's last message, move the cursors."""
    ts = now_iso()
    all_items = load_items()
    by_id = {i["id"]: i for i in all_items}
    added = 0
    for it in new_items:
        if it["id"] in by_id:
            continue
        state = it.pop("state")
        it.update(ai_state=state, ai_at=ts, opened_at=ts, updated_at=ts, sent=[])
        by_id[it["id"]] = it
        added += 1
    closed = 0
    for up in updates:
        it = by_id[up["item_id"]]
        if up["state"] == "done" and state_of(it) != "done":
            closed += 1
        it.update(ai_state=up["state"], ai_at=ts, title=up["title"], context=up["context"], timeline=up["timeline"],
                  draft_reply=up["draft_reply"], evidence_msg_id=up["evidence_msg_id"], updated_at=ts)
    jsave("items.json", list(by_id.values()))

    chats = jload("chats.json", {})
    for chat in batch["chats"]:
        if chat.get("last"):
            chats[str(chat["pid"])] = {"title": chat["title"], **chat["last"]}
    jsave("chats.json", chats)

    cursors = jload("cursors.json", {})
    failed = {t for t, _ in errors}
    for chat in batch["chats"]:
        if chat["title"] not in failed and chat["max_id"]:
            cursors[str(chat["pid"])] = chat["max_id"]
    jsave("cursors.json", cursors)
    summary = {"at": ts, "ok": not errors, "chats": len(batch["chats"]), "new": added, "closed": closed,
               "updated": len(updates), "errors": errors, "dropped": dropped}
    jsave("last_run.json", summary)
    log(f"sweep done: {len(batch['chats'])} chats read, {added} new, {len(updates)} updated, {closed} closed, "
        f"{len(errors)} chat errors, {len(dropped)} dropped by check")
    return summary


def render_test(new, errors, dropped, n_chats):
    def line(i):
        flag = "‼️ " if i.get("urgency") == "today" else ""
        return (f"- {flag}**{i['title']}** ({i['chat_title']}, {i['asked_by']}, {i['state']})\n"
                f"  Timeline: {' / '.join(i['timeline'])}\n  Background: {i['context']}\n  Draft: {i['draft_reply']}")
    out = [f"# Test run {dt.date.today():%Y-%m-%d}", f"{n_chats} chats read.", "",
           f"## Cards ({len(new)})"] + [line(i) for i in new]
    if errors:
        out += ["", "## Chats that failed"] + [f"- {t}: {e}" for t, e in errors]
    if dropped:
        out += ["", f"## Dropped by the proof check ({len(dropped)})"] + [f"- {t}: {why}: {what}" for t, why, what in dropped]
    return "\n".join(out) + "\n"


async def cli_run(mode):
    test = mode == "test"
    all_items = [] if test else load_items()
    recheck = {i["chat_pid"] for i in open_cards(all_items)} if mode == "recheck" else set()
    c = make_client()
    await asyncio.wait_for(c.connect(), 60)
    try:
        batch = await fetch_batch(c, test=test, recheck=recheck)
    finally:
        await c.disconnect()
    if not batch["chats"]:
        log("nothing new")
        return
    new_items, updates, errors, dropped = extract_batch(batch, all_items)
    if test:
        os.makedirs(OUT, exist_ok=True)
        open(os.path.join(OUT, "test-run.md"), "w").write(render_test(new_items, errors, dropped, len(batch["chats"])))
        log(f"test run: {len(new_items)} cards, {len(errors)} errors, {len(dropped)} dropped -> out/test-run.md")
    else:
        apply_results(batch, new_items, updates, errors, dropped)


def selftest():
    """One small AI call with a made-up chat, to prove the AI login works (used by setup.py)."""
    chat = {"title": "Setup test", "kind": "group", "context": [],
            "new": [{"id": 1, "date": now_iso()[:16].replace("T", " "), "from": "Sam Test", "reply_to": None,
                     "text": f"hey {CFG.get('handle') or ME}, can you send me the deck by Friday?"}]}
    out = call_ai(render_prompt(), transcript(chat, []), claude_env())
    cards = out.get("new_items", [])
    print(f"AI ({CFG.get('ai') or 'claude'}) answered: {len(cards)} card(s)" + (f", first: {cards[0].get('title')}" if cards else ""))


if __name__ == "__main__":
    try:
        args = sys.argv[1:]
        if args[:1] == ["run"]:
            asyncio.run(cli_run("test" if "--test" in args else "run"))
        elif args[:1] == ["recheck"]:
            asyncio.run(cli_run("recheck"))
        elif args[:1] == ["selftest"]:
            selftest()
        else:
            print(__doc__)
    except Exception as e:
        log(f"RUN FAILED: {e}\n{traceback.format_exc()}")
        sys.exit(1)
