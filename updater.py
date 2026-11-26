"""Update button: compare this copy with the GitHub repo it was installed from, and update it in one click.

Only the code changes. settings.json, rules.md, team.md, state/, logs/ and the logins are not part of the
repo, so an update never touches them. A copy with edited code files, or with local commits that are not
on GitHub (the developer's own folder), is never overwritten.
"""
import hashlib
import os
import shutil
import subprocess
import sys

import tracker as t

GIT = shutil.which("git") or "/usr/bin/git"


class Blocked(Exception):
    """An update that must not run; the message is shown to the person."""


def _env():
    return {"HOME": os.path.expanduser("~"), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8",
            "GIT_TERMINAL_PROMPT": "0"}


def _git(*args, timeout=30, check=True):
    p = subprocess.run([GIT, "-c", "credential.helper=", *args], cwd=t.ROOT, capture_output=True, text=True,
                       timeout=timeout, env=_env())
    if check and p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip()[-300:] or "git failed")
    return p


def _out(*args, **kw):
    return _git(*args, **kw).stdout.strip()


def _is_ancestor(a, b):
    return _git("merge-base", "--is-ancestor", a, b, check=False).returncode == 0


def _requirements_hash():
    path = os.path.join(t.ROOT, "requirements.txt")
    return hashlib.sha256(open(path, "rb").read()).hexdigest() if os.path.exists(path) else ""


def status(fetch=True):
    """state: current | behind (new code on GitHub) | diverged (GitHub's history was rewritten) | ahead (local
    commits not on GitHub) | offline | unavailable."""
    if not os.path.isdir(os.path.join(t.ROOT, ".git")):
        return {"state": "unavailable", "message": "This copy wasn't installed with git, so it can't update itself."}
    try:
        branch = _out("rev-parse", "--abbrev-ref", "HEAD")
        if fetch:
            _git("fetch", "--quiet", "origin", branch, timeout=45)
        head, remote = _out("rev-parse", "HEAD"), _out("rev-parse", f"origin/{branch}")
    except (RuntimeError, subprocess.TimeoutExpired):
        return {"state": "offline", "message": "Couldn't reach GitHub. Try again when you're online."}
    if head == remote:
        state = "current"
    elif _is_ancestor(head, remote):
        state = "behind"
    elif _is_ancestor(remote, head):
        state = "ahead"
    else:
        state = "diverged"
    changes = []
    if state in ("behind", "diverged"):
        changes = [c for c in _out("log", "--format=%s", "-n", "6", f"HEAD..origin/{branch}").splitlines() if c]
    return {"state": state, "branch": branch, "changes": changes,
            "installed_at": _out("log", "-1", "--format=%cI", "HEAD"),
            "latest_at": _out("log", "-1", "--format=%cI", f"origin/{branch}"),
            "edited": bool(_out("status", "--porcelain", "--untracked-files=no"))}


def apply(replace=False):
    """Bring the code up to GitHub's version. Returns the new status; raises Blocked when it must not run."""
    st = status(fetch=True)
    if st["state"] in ("offline", "unavailable"):
        raise Blocked(st["message"])
    if st["state"] == "current":
        return st
    if st["edited"]:
        raise Blocked("Some code files in this copy were edited, so the update would overwrite them. Update in Terminal instead.")
    if st["state"] == "ahead":
        raise Blocked("This copy has changes that aren't on GitHub yet, so there's nothing to update.")
    if st["state"] == "diverged" and not replace:
        raise Blocked("confirm")
    before = _requirements_hash()
    if st["state"] == "behind":
        _git("merge", "--ff-only", f"origin/{st['branch']}")
    else:   # GitHub's history was rewritten: take GitHub's version (code only; personal files are untracked)
        _git("reset", "--hard", f"origin/{st['branch']}")
    if _requirements_hash() != before:
        p = subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r",
                            os.path.join(t.ROOT, "requirements.txt")], capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            raise RuntimeError("The new code needs packages that couldn't be installed: " + (p.stderr or "")[-300:])
    t.log(f"updated the code to GitHub's version ({st['state']})")
    return status(fetch=False)
