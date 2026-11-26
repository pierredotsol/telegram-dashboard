"""First-run setup in the browser: Telegram app keys, Telegram login, AI login. Mounted by server.py.

Nothing here is logged: no phone numbers, codes, passwords or tokens. Secrets go only to the owner's
secrets file (chmod 600), the Telegram login only to the owner's session file.
"""
import asyncio
import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import termios
import threading

from aiohttp import web

import tracker as t

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
CURSOR_RIGHT = re.compile(r"\x1b\[(\d*)C")   # terminal UIs draw spaces as "move right"
TOKEN = re.compile(r"sk-ant-[A-Za-z0-9_\-]{80,}")


def _settings():
    return json.load(open(t.SETTINGS)) if os.path.exists(t.SETTINGS) else {}


def _save_settings(**changes):
    mine = _settings()
    mine.update(changes)
    tmp = t.SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(mine, f, indent=2)
        f.write("\n")
    os.replace(tmp, t.SETTINGS)
    t.reload_settings()


class AiLogin:
    """Runs `claude setup-token` (in a pseudo-terminal, it expects one) or `codex login` and watches its output."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.ai, self.pid, self.fd, self.proc = None, None, None, None
        self.out, self.url, self.needs_code, self.done, self.error = "", None, False, False, None

    def status(self):
        return {"ai": self.ai, "running": self.running(), "url": self.url, "needs_code": self.needs_code,
                "done": self.done, "error": self.error}

    def running(self):
        if self.pid:
            try:
                return os.waitpid(self.pid, os.WNOHANG) == (0, 0)
            except ChildProcessError:
                return False
        return bool(self.proc and self.proc.poll() is None)

    def stop(self):
        try:
            if self.pid and self.running():
                os.kill(self.pid, signal.SIGTERM)
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
        except OSError:
            pass

    def start(self, ai):
        self.stop()
        self.reset()
        self.ai = ai
        env = t.claude_env()
        if ai == "claude":
            cli = t.find_cli("claude")
            env["PATH"] = os.path.dirname(cli) + ":" + env["PATH"]
            env["TERM"] = "xterm-256color"
            self.pid, self.fd = pty.fork()
            if self.pid == 0:   # child: becomes `claude setup-token`; never falls back into the server code
                try:
                    os.execve(cli, [cli, "setup-token"], env)
                finally:
                    os._exit(127)
            # a wide terminal, so the token and the login link stay on one line
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 500, 0, 0))
            threading.Thread(target=self._read_pty, daemon=True).start()
        else:
            cli = t.find_cli("codex")
            env["PATH"] = os.path.dirname(cli) + ":" + env["PATH"]
            self.proc = subprocess.Popen([cli, "login"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                         stdin=subprocess.DEVNULL, env=env, text=True)
            threading.Thread(target=self._read_codex, daemon=True).start()

    def _seen(self, chunk):
        chunk = CURSOR_RIGHT.sub(lambda m: " " * int(m.group(1) or 1), chunk)
        self.out = (self.out + ANSI.sub("", chunk))[-20000:]
        if not self.url:
            m = re.search(r"https://\S+", self.out)
            if m:
                self.url = m.group(0)
        if re.search(r"paste (the )?code", self.out, re.I):
            self.needs_code = True

    def _read_pty(self):
        quiet = 0
        while True:
            try:
                ready, _, _ = select.select([self.fd], [], [], 1)
                if not ready:
                    quiet = quiet + 1 if not self.running() else 0
                    if quiet >= 3:   # the CLI has exited and nothing more is coming
                        break
                    continue
                data = os.read(self.fd, 4096)
            except OSError:   # the CLI closed the terminal; everything it printed was read
                break
            if not data:
                break
            self._seen(data.decode("utf-8", "ignore"))
            if self._save_token(final=False):
                break
        if not self.done and not self._save_token(final=True):
            self.error = "The Claude login ended without a token. Try again, or paste a token below."
            t.log("setup: Claude login ended without a token")

    def _save_token(self, final):
        """The token counts once a non-token character follows it (or the CLI has finished printing)."""
        found = [m for m in TOKEN.finditer(self.out) if final or m.end() < len(self.out)]
        if not found:
            return False
        t.save_secret("CLAUDE_CODE_OAUTH_TOKEN", found[-1].group(0))
        self.done = True
        t.log("setup: Claude login saved")
        self.stop()
        return True

    def _read_codex(self):
        for line in self.proc.stdout:
            self._seen(line)
        code = self.proc.wait()
        self.done = code == 0
        if not self.done:
            self.error = "The Codex login didn't finish. Try again."

    def send_code(self, code):
        if not (self.fd and self.running()):
            raise web.HTTPConflict(text="The login isn't waiting for a code. Start it again.")
        os.write(self.fd, (code.strip() + "\r").encode())


def register(app, state, ensure_connected):
    login = {"phone": None, "hash": None}
    ai_login = AiLogin()

    async def client():
        if state["client"] is None:
            if not t.has_telegram_keys():
                raise web.HTTPConflict(text="Add your Telegram app keys first.")
            state["client"] = t.make_client()
        c = state["client"]
        if not c.is_connected():
            try:
                await asyncio.wait_for(c.connect(), 30)
            except (OSError, asyncio.TimeoutError):
                raise web.HTTPServiceUnavailable(text="You're offline. Connect to the internet and try again.")
        return c

    async def me_or_none():
        if state["client"] is None and not t.has_telegram_keys():
            return None
        try:
            c = await client()
            if await asyncio.wait_for(c.is_user_authorized(), 20):
                me = await asyncio.wait_for(c.get_me(), 20)
                return {"first_name": me.first_name or "", "username": me.username or ""}
        except (web.HTTPException, asyncio.TimeoutError):
            return None
        return None

    async def status(_):
        me = await me_or_none()
        loop = asyncio.get_running_loop()
        works = lambda name: bool(t.find_cli(name)) and subprocess.run(
            [t.find_cli(name), "--version"], capture_output=True, timeout=15, env=t.claude_env()).returncode == 0
        claude_ok, codex_ok = await asyncio.gather(loop.run_in_executor(None, works, "claude"),
                                                   loop.run_in_executor(None, works, "codex"))
        c = t.CFG
        return web.json_response({
            "done": bool(c.get("setup_done")), "keys": t.has_telegram_keys(), "me": me,
            "name": c.get("name", ""), "handle": c.get("handle", ""), "role": c.get("role", ""),
            "ai": c.get("ai") or "claude", "installed": {"claude": claude_ok, "codex": codex_ok},
            "ai_login": ai_login.status()})

    def not_after_setup():
        """Once set up, the Telegram account can't be swapped through the board (only the AI login can be renewed)."""
        if t.CFG.get("setup_done"):
            raise web.HTTPConflict(text="Setup is already finished.")

    async def keys(request):
        not_after_setup()
        body = await request.json()
        api_id, api_hash = str(body.get("api_id", "")).strip(), str(body.get("api_hash", "")).strip().lower()
        if not api_id.isdigit() or not re.fullmatch(r"[0-9a-f]{32}", api_hash):
            raise web.HTTPBadRequest(text="That doesn't look right: api_id is a number, api_hash is 32 letters and digits.")
        t.save_secret("TELEGRAM_API_ID", api_id)
        t.save_secret("TELEGRAM_API_HASH", api_hash)
        if state["client"] is not None:
            await state["client"].disconnect()
            state["client"] = None
        if not t.CFG.get("telegram_session") or not t.CFG.get("secrets_file"):
            _save_settings(telegram_session=t.session_path(), secrets_file=t.secrets_path())
        return web.json_response({"ok": True})

    async def code(request):
        not_after_setup()
        from telethon import errors
        phone = re.sub(r"[^\d+]", "", str((await request.json()).get("phone", "")))
        if len(phone) < 7:
            raise web.HTTPBadRequest(text="Enter your phone number with the country code, like +44 7700 900123.")
        c = await client()
        try:
            sent = await asyncio.wait_for(c.send_code_request(phone), 30)
        except errors.PhoneNumberInvalidError:
            raise web.HTTPBadRequest(text="Telegram doesn't know this number. Check the country code.")
        except errors.ApiIdInvalidError:
            raise web.HTTPBadRequest(text="Telegram rejected the app keys. Check api_id and api_hash.")
        except errors.FloodWaitError as e:
            raise web.HTTPTooManyRequests(text=f"Too many tries. Telegram asks you to wait {e.seconds // 60 + 1} minutes.")
        login.update(phone=phone, hash=sent.phone_code_hash)
        return web.json_response({"ok": True})

    async def sign_in(request):
        not_after_setup()
        from telethon import errors
        body = await request.json()
        c = await client()
        try:
            if body.get("password"):
                await asyncio.wait_for(c.sign_in(password=str(body["password"])), 30)
            else:
                if not login["hash"]:
                    raise web.HTTPConflict(text="Ask for a code first.")
                await asyncio.wait_for(c.sign_in(phone=login["phone"], code=re.sub(r"\D", "", str(body.get("code", ""))),
                                                 phone_code_hash=login["hash"]), 30)
        except errors.SessionPasswordNeededError:
            return web.json_response({"ok": False, "need_password": True})
        except (errors.PhoneCodeInvalidError, errors.PhoneCodeEmptyError):
            raise web.HTTPBadRequest(text="That code isn't right. Check the newest message from Telegram.")
        except errors.PhoneCodeExpiredError:
            raise web.HTTPBadRequest(text="That code expired. Ask for a new one.")
        except errors.PasswordHashInvalidError:
            raise web.HTTPBadRequest(text="That password isn't right.")
        except errors.FloodWaitError as e:
            raise web.HTTPTooManyRequests(text=f"Too many tries. Telegram asks you to wait {e.seconds // 60 + 1} minutes.")
        login.update(phone=None, hash=None)
        try:
            os.chmod(t.session_path() + ".session", 0o600)
        except OSError:
            pass
        me = await asyncio.wait_for(c.get_me(), 20)
        defaults = {}
        if not t.CFG.get("name") and me.first_name:
            defaults["name"] = me.first_name
        if not t.CFG.get("handle") and me.username:
            defaults["handle"] = "@" + me.username
        if defaults:
            _save_settings(**defaults)
        return web.json_response({"ok": True, "me": {"first_name": me.first_name or "", "username": me.username or ""}})

    async def ai_start(request):
        ai = (await request.json()).get("ai")
        if ai not in ("claude", "codex") or not t.find_cli(ai):
            raise web.HTTPBadRequest(text="That AI isn't installed on this Mac.")
        _save_settings(ai=ai, **{f"{ai}_path": t.find_cli(ai)})
        await asyncio.get_running_loop().run_in_executor(None, ai_login.start, ai)
        await asyncio.sleep(2)   # give the CLI a moment to print its login link
        return web.json_response(ai_login.status())

    async def ai_status(_):
        return web.json_response(ai_login.status())

    async def ai_code(request):
        ai_login.send_code(str((await request.json()).get("code", "")))
        return web.json_response({"ok": True})

    async def ai_token(request):
        token = re.sub(r"\s", "", str((await request.json()).get("token", "")))
        if not re.fullmatch(r"sk-ant-[A-Za-z0-9_\-]{80,300}", token):
            raise web.HTTPBadRequest(text="That isn't a Claude token. It starts with sk-ant-.")
        t.save_secret("CLAUDE_CODE_OAUTH_TOKEN", token)
        ai_login.stop()
        ai_login.done = True
        return web.json_response(ai_login.status())

    async def finish(_):
        if not (await me_or_none()):
            raise web.HTTPConflict(text="Log in to Telegram first.")
        _save_settings(setup_done=True)
        t.log("setup finished in the browser")
        return web.json_response({"ok": True})

    r = app.router
    r.add_get("/api/setup", status)
    r.add_post("/api/setup/keys", keys)
    r.add_post("/api/setup/code", code)
    r.add_post("/api/setup/login", sign_in)
    r.add_post("/api/setup/ai", ai_start)
    r.add_get("/api/setup/ai", ai_status)
    r.add_post("/api/setup/ai/code", ai_code)
    r.add_post("/api/setup/ai/token", ai_token)
    r.add_post("/api/setup/finish", finish)
