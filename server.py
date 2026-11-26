#!/usr/bin/env python3
"""To-do board: serves it on http://127.0.0.1:<port>, reads the chats every `sweep_every_min` minutes,
and sends a reply as the owner only when they press Send and confirm.

  .venv/bin/python server.py
"""
import asyncio
import datetime as dt
import json
import os
import subprocess
import sys
import traceback

from aiohttp import web
from telethon import functions

import onboarding
import tracker as t

lock = asyncio.Lock()
state = {"client": None, "sweeping": False, "last_error": None, "alerted": False, "offline": False, "retry_at": None}
OFFLINE_RETRY = dt.timedelta(minutes=2)
CHECK_LIMIT_S = 20 * 60   # a whole check; a stuck one must never block the next


class Offline(Exception):
    pass


class NotReady(Exception):
    pass


async def ensure_connected():
    """The laptop sleeps and goes offline. Reconnect to Telegram before every check and every Send."""
    if state["client"] is None:   # no Telegram app keys yet (setup in the browser adds them)
        if not t.has_telegram_keys():
            raise NotReady("no Telegram app keys yet")
        state["client"] = t.make_client()
    c = state["client"]
    if not c.is_connected():
        try:
            await asyncio.wait_for(c.connect(), 30)
        except (OSError, asyncio.TimeoutError) as e:   # OSError covers ConnectionError and "network unreachable"
            raise Offline(str(e)) from e
        t.log("reconnected to Telegram")
    return c


def went_offline(e):
    """Offline is normal for a laptop: no failure, no alert, try again in a few minutes or on the check button."""
    if not state["offline"]:
        t.log(f"offline, checks paused until the network is back ({e})")
    state.update(offline=True, last_error=None, retry_at=dt.datetime.now(dt.timezone.utc) + OFFLINE_RETRY)


def find(items, item_id):
    for it in items:
        if it["id"] == item_id:
            return it
    raise web.HTTPNotFound(text="card not found")


def view(it):
    return {**it, "state": t.state_of(it)}


@web.middleware
async def guard(request, handler):
    """Only this Mac's browser: the Host must be localhost (blocks DNS rebinding), other websites can't call the API,
    and writes need a custom header, the same origin and a JSON object, so no other web page can trigger a send or a login."""
    try:
        if request.host.split(":")[0] not in ("localhost", "127.0.0.1"):
            raise web.HTTPForbidden(text="blocked")
        if request.headers.get("Sec-Fetch-Site") == "cross-site" and request.headers.get("Sec-Fetch-Mode") != "navigate":
            raise web.HTTPForbidden(text="blocked")   # another website calling the API
        if request.method != "GET":
            origin = request.headers.get("Origin")
            if request.headers.get("X-Tracker") != "1" or (origin and origin.split("://")[-1] != request.host):
                raise web.HTTPForbidden(text="blocked")
            if request.can_read_body:
                try:
                    body = await request.json()
                except ValueError:
                    raise web.HTTPBadRequest(text="bad request")
                if not isinstance(body, dict):
                    raise web.HTTPBadRequest(text="bad request")
        response = await handler(request)
    except web.HTTPException as e:   # error responses get the same headers
        e.headers.update(SECURITY_HEADERS)
        raise
    response.headers.update(SECURITY_HEADERS)
    return response


SECURITY_HEADERS = {   # no framing by other sites (clickjacking), no outside scripts, nothing cached for others
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                               "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
}


async def index(_):
    return web.FileResponse(os.path.join(t.ROOT, "static", "index.html"), headers={"Cache-Control": "no-cache"})


async def get_items(_):
    return web.json_response({"items": [view(i) for i in t.load_items() if not i.get("dismissed")],
                              "chats": t.jload("chats.json", {}), "last_run": t.jload("last_run.json", None),
                              "every_min": t.CFG["sweep_every_min"],
                              "sweeping": state["sweeping"], "last_error": state["last_error"],
                              "offline": state["offline"], "me": t.LABEL, "setup": not t.CFG.get("setup_done")})


async def patch_item(request):
    body = await request.json()
    async with lock:
        items = t.load_items()
        it = find(items, request.match_info["id"])
        if "state" in body:
            if body["state"] not in t.STATES:
                raise web.HTTPBadRequest(text="bad state")
            it.update(user_state=body["state"], user_at=t.now_iso())
        if body.get("dismissed"):
            it["dismissed"] = True
        if "draft_edit" in body:
            it["draft_edit"] = str(body["draft_edit"])[:4096]
        if "note" in body:   # the owner's own note; the AI reads it but never writes it
            it.update(note=str(body["note"]).strip()[:500], note_at=t.now_iso())
        it["updated_at"] = t.now_iso()
        t.jsave("items.json", items)
    return web.json_response(view(it))


async def send_item(request):
    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text or len(text) > 4096:
        raise web.HTTPBadRequest(text="empty or too long")
    async with lock:
        it = find(t.load_items(), request.match_info["id"])
    try:
        c = await ensure_connected()
    except Offline:
        raise web.HTTPServiceUnavailable(text="You're offline. Send it again when you're back online.")
    except NotReady:
        raise web.HTTPConflict(text="Finish the setup first.")
    entity = await asyncio.wait_for(c.get_input_entity(it["chat_pid"]), 30)
    msg = await asyncio.wait_for(c.send_message(entity, text, reply_to=it.get("reply_to_msg_id")), 30)
    t.log(f"SENT to {it['chat_title']} (card {it['id']}, msg {msg.id})")
    ts = t.now_iso()
    async with lock:
        items = t.load_items()
        it = find(items, request.match_info["id"])
        it.setdefault("sent", []).append({"at": ts, "text": text, "msg_id": msg.id})
        it.update(user_state="waiting", user_at=ts, draft_edit=None, draft_reply="", updated_at=ts)
        words = text.split()
        short = " ".join(words[:8]) + ("…" if len(words) > 8 else "")
        it["timeline"] = ([f"{dt.datetime.now():%b %d}, You: {short}"] + it.get("timeline", []))[:3]
        t.jsave("items.json", items)
        chats = t.jload("chats.json", {})
        chats[str(it["chat_pid"])] = {"title": it["chat_title"], "id": msg.id, "from": t.LABEL,
                                      "date": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"), "text": text}
        t.jsave("chats.json", chats)
    return web.json_response(view(it))


# ---------- settings (the board's Settings sheet) ----------

TEXT_FILES = {"team": "team.md", "rules": "rules.md"}   # who is who, the owner's own rules: personal, never shared
FIELDS = {"name": 60, "handle": 40, "role": 120, "name_match": 60}


def read_text(key):
    path = os.path.join(t.ROOT, TEXT_FILES[key])
    return open(path).read().strip() if os.path.exists(path) else ""


def cli_works(name):
    path = t.find_cli(name)
    if not path:
        return False
    try:
        return subprocess.run([path, "--version"], capture_output=True, timeout=15, env=t.claude_env()).returncode == 0
    except Exception:
        return False


async def get_settings(_):
    loop = asyncio.get_running_loop()
    claude_ok, codex_ok = await asyncio.gather(loop.run_in_executor(None, cli_works, "claude"),
                                               loop.run_in_executor(None, cli_works, "codex"))
    c = t.CFG
    return web.json_response({"name": c.get("name", ""), "handle": c.get("handle", ""), "role": c.get("role", ""),
                              "folder_id": c.get("folder_id"), "name_match": c.get("name_match", ""),
                              "exclude_titles": c.get("exclude_titles", []), "ai": c.get("ai") or "claude",
                              "available": {"claude": claude_ok, "codex": codex_ok},
                              "team": read_text("team"), "rules": read_text("rules")})


async def patch_settings(request):
    body = await request.json()
    try:   # check everything before anything is written
        folder_id = int(body["folder_id"]) if body.get("folder_id") not in (None, "") else None
        skip = [str(x).strip() for x in body.get("exclude_titles", []) if str(x).strip()][:50]
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text="bad settings")
    if "ai" in body and body["ai"] not in ("claude", "codex"):
        raise web.HTTPBadRequest(text="unknown AI")
    if "ai" in body and not t.find_cli(body["ai"]):
        raise web.HTTPBadRequest(text=f"{body['ai'].title()} isn't installed on this Mac.")
    async with lock:
        for key, name in TEXT_FILES.items():
            if key in body:
                with open(os.path.join(t.ROOT, name), "w") as f:
                    f.write(str(body[key])[:20000].strip() + "\n")
        mine = json.load(open(t.SETTINGS)) if os.path.exists(t.SETTINGS) else {}
        for key, limit in FIELDS.items():
            if key in body:
                mine[key] = str(body[key]).strip()[:limit]
        if "handle" in body and mine["handle"] and not mine["handle"].startswith("@"):
            mine["handle"] = "@" + mine["handle"]
        if "folder_id" in body:
            mine["folder_id"] = folder_id
        if "exclude_titles" in body:
            mine["exclude_titles"] = skip
        if "ai" in body:
            mine.update(ai=body["ai"], **{f"{body['ai']}_path": t.find_cli(body["ai"])})
        tmp = t.SETTINGS + ".tmp"
        with open(tmp, "w") as f:
            json.dump(mine, f, indent=2)
            f.write("\n")
        os.replace(tmp, t.SETTINGS)
        t.reload_settings()
    return await get_settings(request)


async def get_folders(_):
    try:
        c = await ensure_connected()
        res = await asyncio.wait_for(c(functions.messages.GetDialogFiltersRequest()), 30)
    except (Offline, NotReady):
        return web.json_response({"offline": True, "folders": []})
    folders = [{"id": f.id, "title": getattr(f.title, "text", f.title)} for f in getattr(res, "filters", res) if hasattr(f, "title")]
    return web.json_response({"offline": False, "folders": folders})


async def test_ai(_):
    """One small AI call (the same one setup runs), so a switch to Codex or a new login can be checked from the board."""
    def run():
        p = subprocess.run([sys.executable, os.path.join(t.ROOT, "tracker.py"), "selftest"], cwd=t.ROOT,
                           capture_output=True, text=True, timeout=t.CFG["call_timeout_s"] + 30)
        return p.returncode == 0, (p.stdout.strip().splitlines() or [""])[-1]
    ok, line = await asyncio.get_running_loop().run_in_executor(None, run)
    return web.json_response({"ok": ok, "message": line if ok else "The AI didn't answer. Check that you're logged in, then try again."})


async def sweep():
    if state["sweeping"] or not t.CFG.get("setup_done"):
        return
    state["sweeping"] = True
    try:
        c = await ensure_connected()
        batch = await t.fetch_batch(c)
        if state["offline"]:
            t.log("back online")
        state.update(offline=False, retry_at=None)
        if batch["chats"]:
            snapshot = t.load_items()
            results = await asyncio.get_running_loop().run_in_executor(None, t.extract_batch, batch, snapshot)
            async with lock:
                summary = t.apply_results(batch, *results)
        else:
            summary = {"at": t.now_iso(), "ok": True, "chats": 0, "new": 0, "closed": 0, "updated": 0, "errors": [], "dropped": []}
            t.jsave("last_run.json", summary)
        state["last_error"] = None
        if summary["errors"]:
            await alert_once(f"{len(summary['errors'])} chats could not be read; they are read again in the next check.")
        else:
            state["alerted"] = False
    except (Offline, ConnectionError) as e:   # no network, or it dropped during the check
        went_offline(e)
    except NotReady:
        pass
    except Exception as e:
        state["last_error"] = f"{t.now_iso()} {e}"
        t.log(f"SWEEP FAILED: {e}\n{traceback.format_exc()}")
        t.jsave("last_run.json", {"at": t.now_iso(), "ok": False, "error": str(e)})
        await alert_once(f"The to-do check failed: {e}")
    finally:
        state["sweeping"] = False


async def alert_once(text):
    """One message to the owner's own Saved Messages per failure streak, never to anyone else."""
    if state["alerted"]:
        return
    state["alerted"] = True
    try:
        await asyncio.wait_for(state["client"].send_message("me", f"[to-do board] {text}"), 20)
    except Exception as e:
        t.log(f"alert failed: {e}")


async def limited_sweep():
    """Every check runs with a time limit; when it is hit the check stops and the next one runs as planned."""
    try:
        await asyncio.wait_for(sweep(), CHECK_LIMIT_S)
    except asyncio.TimeoutError:
        state["sweeping"] = False
        t.log(f"check stopped after {CHECK_LIMIT_S // 60} minutes; the next check runs as planned")
        t.jsave("last_run.json", {"at": t.now_iso(), "ok": False, "error": "the check took too long"})


async def post_sweep(_):
    asyncio.create_task(limited_sweep())
    return web.json_response({"started": True})


async def scheduler():
    """Check the chats every `sweep_every_min` minutes; a check missed while the Mac slept runs on wake."""
    every = dt.timedelta(minutes=t.CFG["sweep_every_min"])
    while True:
        last = t.jload("last_run.json", None)
        last_at = dt.datetime.fromisoformat(last["at"]) if last else None
        due = last_at is None or dt.datetime.now(dt.timezone.utc) - last_at >= every
        waiting_for_network = state["offline"] and dt.datetime.now(dt.timezone.utc) < state["retry_at"]
        if t.CFG.get("auto_sweep") and due and not state["sweeping"] and not waiting_for_network:
            await limited_sweep()
        await asyncio.sleep(60)


async def on_start(app):
    t.lock_down_logins()
    if t.CFG.get("setup_done"):
        state["client"] = t.make_client()
        try:   # the board also starts while the laptop is offline; it connects on the first check
            c = await ensure_connected()
            if not await asyncio.wait_for(c.is_user_authorized(), 30):
                t.log("Telegram login is gone; open the board to log in again")
                _save = json.load(open(t.SETTINGS)); _save["setup_done"] = False
                json.dump(_save, open(t.SETTINGS, "w"), indent=2); t.reload_settings()
        except Offline as e:
            went_offline(e)
    else:
        t.log("waiting for setup in the browser")
    app["scheduler"] = asyncio.create_task(scheduler())
    t.log("server started")


async def on_stop(app):
    app["scheduler"].cancel()
    if state["client"] is not None:
        await state["client"].disconnect()


def main():
    app = web.Application(middlewares=[guard])
    app.router.add_get("/", index)
    app.router.add_get("/api/items", get_items)
    app.router.add_patch("/api/items/{id}", patch_item)
    app.router.add_post("/api/items/{id}/send", send_item)
    app.router.add_post("/api/sweep", post_sweep)
    app.router.add_get("/api/settings", get_settings)
    app.router.add_patch("/api/settings", patch_settings)
    app.router.add_get("/api/folders", get_folders)
    app.router.add_post("/api/settings/test-ai", test_ai)
    onboarding.register(app, state, ensure_connected)
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    web.run_app(app, host="127.0.0.1", port=t.CFG["port"], print=lambda *_: None)


if __name__ == "__main__":
    main()
