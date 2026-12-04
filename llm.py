"""Free LLM access with a fallback chain.

Every provider here speaks the OpenAI chat-completions format, so one function
covers all of them. If the first provider is rate-limited or down, the next one
is tried. A daily call budget keeps you inside the free tiers.
"""
import datetime as dt
import json
import re

import httpx


class LLM:
    def __init__(self, cfg, store, env):
        self.store = store
        self.max_calls = int(cfg.get("max_calls_per_day", 150))
        self.providers = []
        for p in cfg.get("providers", []):
            key = env.get(p["api_key_env"])
            if key and p.get("model") and "COPY_" not in p["model"]:
                self.providers.append({**p, "key": key})
        self.client = httpx.Client(timeout=120)

    def _budget_key(self):
        return f"llm_calls:{dt.date.today().isoformat()}"

    def calls_today(self):
        return int(self.store.get(self._budget_key(), 0))

    def available(self):
        return bool(self.providers) and self.calls_today() < self.max_calls

    def chat(self, system, user, max_tokens=1500):
        """Return the model's text, or None if every provider failed."""
        if not self.available():
            return None
        for p in self.providers:
            try:
                resp = self.client.post(
                    p["base_url"].rstrip("/") + "/chat/completions",
                    headers={"Authorization": f"Bearer {p['key']}", **p.get("headers", {})},
                    json={
                        "model": p["model"],
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": user},
                        ],
                        "max_tokens": max_tokens,
                        "temperature": 0.3,
                        **p.get("extra_body", {}),  # provider-specific options, e.g. turning off "thinking"
                    },
                )
                if resp.status_code in (408, 429) or resp.status_code >= 500:
                    print(f"[llm] {p['name']} unavailable ({resp.status_code}), trying next")
                    continue
                resp.raise_for_status()
                text = resp.json()["choices"][0]["message"].get("content") or ""
                self.store.incr(self._budget_key())
                return strip_thinking(text)
            except Exception as exc:  # network errors, bad JSON, etc.
                print(f"[llm] {p['name']} error: {exc}")
                continue
        return None


def strip_thinking(text):
    """Reasoning models sometimes include <think>...</think>; drop it."""
    return re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()


def parse_json_list(text):
    """Pull the first JSON array out of a model reply."""
    if not text:
        return []
    text = re.sub(r"```(?:json)?", "", text)
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end <= start:
        return []
    try:
        data = json.loads(text[start:end + 1])
        return data if isinstance(data, list) else []
    except json.JSONDecodeError:
        return []
