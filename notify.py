"""Phone alerts. Default: ntfy (free push app for iPhone and Android, no account needed).
Telegram is still supported as an alternative. Without either, alerts print to the console."""
import time

import httpx

MAX_LEN = 3500  # stays under ntfy's 4 KB and Telegram's 4096-character message limits


class Ntfy:
    """Sends push notifications to an ntfy topic and reads /commands you send to the same topic.

    Topics on the public ntfy.sh server are public: anyone who knows the name can read it,
    so setup.py generates a long random name that works like a password."""

    def __init__(self, topic, server="https://ntfy.sh"):
        self.topic = topic
        self.server = (server or "https://ntfy.sh").rstrip("/")
        self.client = httpx.Client(timeout=30)
        self.enabled = bool(topic)

    def send(self, text, title="Radar"):
        if not self.enabled:
            print("----- ALERT (no notifier configured) -----\n" + text + "\n")
            return
        for chunk in split_message(text):
            try:
                self.client.post(
                    f"{self.server}/{self.topic}",
                    content=chunk.encode("utf-8"),
                    headers={"Title": title, "Tags": "satellite"},
                ).raise_for_status()
            except Exception as exc:
                print(f"[ntfy] send failed: {exc}")

    def commands(self, offset):
        """Return (new_offset, [commands]). Commands are messages that start with '/'."""
        if not self.enabled:
            return offset, []
        since = offset or str(int(time.time()))  # first run: ignore anything older
        try:
            resp = self.client.get(f"{self.server}/{self.topic}/json",
                                   params={"poll": "1", "since": since})
            resp.raise_for_status()
        except Exception as exc:
            print(f"[ntfy] poll failed: {exc}")
            return offset, []
        cmds = []
        new_offset = since
        for line in resp.text.splitlines():
            msg = _json(line)
            if not msg or msg.get("event") != "message":
                continue
            new_offset = msg.get("id", new_offset)
            text = (msg.get("message") or "").strip()
            if text.startswith("/"):
                cmds.append(text)
        return new_offset, cmds


class Telegram:
    def __init__(self, token, chat_id):
        self.token = token
        self.chat_id = str(chat_id) if chat_id else None
        self.client = httpx.Client(timeout=30)
        self.enabled = bool(token and chat_id)

    def _api(self, method):
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def send(self, text, title="Radar"):
        if not self.enabled:
            print("----- ALERT (no notifier configured) -----\n" + text + "\n")
            return
        for chunk in split_message(text):
            try:
                self.client.post(
                    self._api("sendMessage"),
                    json={"chat_id": self.chat_id, "text": chunk, "disable_web_page_preview": True},
                ).raise_for_status()
            except Exception as exc:
                print(f"[telegram] send failed: {exc}")

    def commands(self, offset):
        """Return (new_offset, [command texts]) sent by YOU to the bot.
        Messages from any other chat are ignored."""
        if not self.enabled:
            return offset, []
        try:
            resp = self.client.get(self._api("getUpdates"), params={"offset": int(offset or 0), "timeout": 0})
            resp.raise_for_status()
        except Exception as exc:
            print(f"[telegram] getUpdates failed: {exc}")
            return offset, []
        cmds = []
        for upd in resp.json().get("result", []):
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            if str(msg.get("chat", {}).get("id")) == self.chat_id and msg.get("text", "").startswith("/"):
                cmds.append(msg["text"].strip())
        return str(offset), cmds


def make_notifier(env):
    """ntfy if NTFY_TOPIC is set, otherwise Telegram if configured, otherwise console output."""
    if env.get("NTFY_TOPIC"):
        return Ntfy(env["NTFY_TOPIC"], env.get("NTFY_SERVER"))
    if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"):
        return Telegram(env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"])
    return Ntfy(None)


def _json(line):
    import json
    try:
        return json.loads(line)
    except (ValueError, TypeError):
        return None


def split_message(text):
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > MAX_LEN:  # a single very long line
            chunks.append(line[:MAX_LEN])
            line = line[MAX_LEN:]
        if len(current) + len(line) + 1 > MAX_LEN:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current.strip():
        chunks.append(current)
    return chunks
