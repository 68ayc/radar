"""Phone alerts through a Telegram bot (free, push notifications on iPhone and Android)."""
import httpx

MAX_LEN = 4000  # Telegram's limit is 4096 characters per message


class Telegram:
    def __init__(self, token, chat_id):
        self.token = token
        self.chat_id = str(chat_id) if chat_id else None
        self.client = httpx.Client(timeout=30)
        self.enabled = bool(token and chat_id)

    def _api(self, method):
        return f"https://api.telegram.org/bot{self.token}/{method}"

    def send(self, text):
        if not self.enabled:
            print("----- ALERT (Telegram not configured) -----\n" + text + "\n")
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
            resp = self.client.get(self._api("getUpdates"), params={"offset": offset, "timeout": 0})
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
        return offset, cmds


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
