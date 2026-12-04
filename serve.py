"""Scheduled-run mode for hosts that sleep when idle (e.g. Render's free web services).

Instead of running all the time, Radar waits for a request to /run, then:
  1. clones (or updates) your private vault repo, which holds Radar's output, state and config
  2. does one full pass: fetch every source, score new items, write ideas for your AI agents
  3. commits and pushes the results back to the vault repo
and the host can go back to sleep. Trigger /run from a scheduler every few hours.

Environment variables:
  RUN_KEY       secret that /run requires (?key=...), so strangers can't trigger runs
  VAULT_REPO    owner/name of the private GitHub repo used as the vault, e.g. you/radar-vault
  GITHUB_TOKEN  fine-grained token with Contents: read and write on VAULT_REPO
                (and Issues: read and write on any project repos you want issues on)
  NVIDIA_API_KEY / GEMINI_API_KEY / GROQ_API_KEY / OPENROUTER_API_KEY   at least one
  PORT          set by the host
Config is read from Radar/config.yaml inside the vault repo (created from the example on the
first run if missing), so you can edit your projects there.
"""
import hmac
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

from radar import Radar, load_env

ROOT = Path(__file__).resolve().parent
VAULT_DIR = Path(os.environ.get("VAULT_DIR", "/tmp/radar-vault"))
RUN_LOCK = threading.Lock()
LAST_RUN = {"status": "never run"}


def git(*args, cwd=None):
    return subprocess.run(["git", *args], cwd=cwd or VAULT_DIR, capture_output=True, text=True, timeout=300)


def prepare_vault(env):
    """Clone or update the vault repo. Returns the path."""
    repo, token = env.get("VAULT_REPO"), env.get("GITHUB_TOKEN")
    if (VAULT_DIR / ".git").exists():
        git("pull", "--rebase", "--autostash", "-q")
    else:
        if not (repo and token):
            raise RuntimeError("VAULT_REPO and GITHUB_TOKEN must be set")
        VAULT_DIR.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://x-access-token:{token}@github.com/{repo}.git"
        res = git("clone", "-q", url, str(VAULT_DIR), cwd=VAULT_DIR.parent)
        if res.returncode != 0:
            raise RuntimeError("could not clone the vault repo (check VAULT_REPO and GITHUB_TOKEN)")
    git("config", "user.name", "radar")
    owner = (repo or "radar").split("/")[0]       # commits show as the vault owner, not a stranger's account
    git("config", "user.email", f"{owner}@users.noreply.github.com")
    return VAULT_DIR


def load_config(vault_dir):
    """Config lives in the vault repo so it survives restarts and you can edit it there."""
    path = vault_dir / "Radar" / "config.yaml"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((ROOT / "config.example.yaml").read_text())
    cfg = yaml.safe_load(path.read_text())
    cfg["vault"] = {"path": str(vault_dir), "folder": "Radar", "git_sync": True, "git_sync_every_seconds": 0}
    state = vault_dir / "Radar" / ".state"
    state.mkdir(parents=True, exist_ok=True)
    cfg["database"] = str(state / "radar.db")   # kept in the repo, so nothing is lost when the host sleeps
    return cfg


def do_run():
    if not RUN_LOCK.acquire(blocking=False):
        return
    try:
        LAST_RUN.update(status="running", started=time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()))
        env = load_env(None)
        vault_dir = prepare_vault(env)
        cfg = load_config(vault_dir)
        radar = Radar(cfg, env)
        result = radar.run_once(max_seconds=int(env.get("MAX_RUN_SECONDS", 600)))
        radar.store.db.close()
        radar.vault.last_git = 0
        radar.vault.maybe_git_sync(time.time())   # commit + push output and state
        LAST_RUN.update(status="ok", **result)
    except Exception as exc:
        LAST_RUN.update(status=f"error: {str(exc)[:200]}")
    finally:
        LAST_RUN["finished"] = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
        RUN_LOCK.release()


def authorized(query, run_key):
    given = parse_qs(query).get("key", [""])[0]
    return bool(run_key) and hmac.compare_digest(given, run_key)


class Handler(BaseHTTPRequestHandler):
    def _reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/run":
            if not authorized(url.query, os.environ.get("RUN_KEY", "")):
                return self._reply(403, {"error": "wrong or missing key"})
            if RUN_LOCK.locked():
                return self._reply(202, {"status": "already running"})
            threading.Thread(target=do_run, daemon=True).start()
            return self._reply(202, {"status": "run started"})
        if url.path == "/status":
            return self._reply(200, LAST_RUN)
        return self._reply(200, {"service": "radar", "endpoints": ["/run?key=...", "/status"]})

    def log_message(self, fmt, *args):
        print("[http] " + (fmt % args).replace(self.path, urlparse(self.path).path))   # keep RUN_KEY out of logs


def main():
    port = int(os.environ.get("PORT", "10000"))
    print(f"[serve] listening on port {port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
