"""Offline end-to-end test: fake web, fake LLM, fake Telegram. Run: python -m pytest -q tests"""
import json
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import radar as R  # noqa: E402
import sources as S  # noqa: E402
from notify import split_message  # noqa: E402
from store import Store  # noqa: E402


class FakeTelegram:
    def __init__(self):
        self.sent, self.inbox = [], []

    def send(self, text):
        self.sent.append(text)

    def commands(self, offset):
        cmds, self.inbox = self.inbox, []
        return offset + len(cmds), cmds


class FakeLLM:
    def __init__(self, reply_for_scoring, available=True):
        self.reply = reply_for_scoring
        self._available = available
        self.calls = 0
        self.max_calls = 150
        self.providers = [{"name": "fake"}]

    def available(self):
        return self._available

    def calls_today(self):
        return self.calls

    def chat(self, system, user, max_tokens=1500):
        self.calls += 1
        if "triage" in system:
            return "<think>hmm</think>```json\n" + self.reply + "\n```"
        return "- Idea 1 based on item 1: add a WhatsApp follow-up template."


def make_radar(tmp_path, llm, items_by_round, prices_by_round, vault=None):
    cfg = yaml.safe_load((ROOT / "config.example.yaml").read_text())
    cfg["database"] = str(tmp_path / "t.db")
    cfg["vault"] = vault
    cfg["auto_sources"] = {"hn_every": 60}           # keep the test small
    cfg["projects"] = [                              # fixed test projects, independent of the example config
        {"name": "Invoice app", "about": "Invoice-chasing automation.",
         "keywords": ["invoice automation", "accounts receivable automation"]},
        {"name": "Game bot", "about": "Agent that builds Roblox games.",
         "keywords": ["Roblox Studio"]},
    ]
    cfg["sources"] = [{"type": "price", "provider": "coingecko", "ids": ["bitcoin"],
                       "every": 60, "alert_move_pct": 3, "window_minutes": 60}]
    store = Store(cfg["database"])
    tg = FakeTelegram()
    radar = R.Radar(cfg, {}, store=store, llm=llm, telegram=tg, client=object())
    state = {"round": 0}

    def fake_run_source(client, src, env):
        return items_by_round[min(state["round"], len(items_by_round) - 1)].get(src.key, [])

    def fake_prices(client, ids, vs="usd"):
        return prices_by_round[min(state["round"], len(prices_by_round) - 1)]

    S.run_source = fake_run_source
    S.fetch_coingecko = fake_prices
    R.S.run_source = fake_run_source
    R.S.fetch_coingecko = fake_prices
    for s in radar.sources:
        s.next_due = 0
    return radar, tg, state


def item(i, title):
    return {"id": f"id{i}", "source": "hn:x", "title": title, "url": f"https://ex.com/{i}",
            "summary": "summary text", "published": ""}


def test_full_cycle(tmp_path):
    old = {"hn:invoice automation": [item(0, "old story")]}
    new = {"hn:invoice automation": [
        item(0, "old story"),
        item(1, "Competitor launches WhatsApp invoice reminders"),
        item(2, "Roblox Studio adds AI assistant API"),
        item(3, "Celebrity gossip"),
    ]}
    scores = json.dumps([
        {"i": 0, "project": "Invoice app", "score": 9, "why": "direct competitor"},
        {"i": 1, "project": "Game bot", "score": 6, "why": "new API"},
        {"i": 2, "project": "none", "score": 0, "why": ""},
    ])
    llm = FakeLLM(scores)
    radar, tg, state = make_radar(tmp_path, llm, [old, new], [{"bitcoin/usd": 100.0}, {"bitcoin/usd": 104.0}])

    t0 = 1_800_000_000.0  # fixed timestamp
    radar.fetch_due(t0)                       # round 0: primes sources, nothing pending
    assert radar.store.count_pending() == 0
    assert radar.store.stats().get("skipped") == 1

    state["round"] = 1
    for s in radar.sources:
        s.next_due = 0
    radar.fetch_due(t0 + 3700)                # round 1: 3 new items, price +4% over 60 min
    assert radar.store.count_pending() == 3
    assert any(m.startswith("PRICE bitcoin/usd up +4.00%") for m in tg.sent), tg.sent

    radar.score_batch(t0 + 3700)
    alerts = [m for m in tg.sent if m.startswith("[Invoice app] 9/10")]
    assert len(alerts) == 1 and "https://ex.com/1" in alerts[0]
    assert not any("Roblox" in m and "/10" in m and m.startswith("[") for m in tg.sent)  # 6/10 is digest-only

    tg.sent.clear()
    radar.store.set("last_digest_ts", 0)  # items are stamped with real time, so look back to the start
    radar.run_digest(t0 + 4000)
    digest = tg.sent[-1]
    assert "== Invoice app ==" in digest and "== Game bot ==" in digest
    assert "Celebrity gossip" not in digest
    assert "Ideas:" in digest
    assert radar.store.get("last_digest_date") is not None
    assert not radar.digest_due(t0 + 4100)    # only once per day


def test_keyword_fallback_when_no_llm(tmp_path):
    llm = FakeLLM("[]", available=False)
    radar, tg, state = make_radar(tmp_path, llm, [{}], [{}])
    radar.store.add_item(item(10, "New accounts receivable automation startup"), "pending")
    radar.store.add_item(item(11, "Weather today"), "pending")
    radar.score_batch(1.0)
    rows = {r["id"]: r for r in radar.store.db.execute("SELECT * FROM items").fetchall()}
    assert rows["id10"]["project"] == "Invoice app" and rows["id10"]["score"] == 5
    assert rows["id11"]["project"] is None
    assert llm.calls == 0


def test_status_command_and_split(tmp_path):
    llm = FakeLLM("[]")
    radar, tg, state = make_radar(tmp_path, llm, [{}], [{}])
    tg.inbox = ["/status"]
    radar.handle_commands(1.0)
    assert tg.sent and tg.sent[-1].startswith("Radar running")
    chunks = split_message("x" * 9000)
    assert len(chunks) == 3 and all(len(c) <= 4001 for c in chunks)


def test_obsidian_vault_output(tmp_path):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    (vault_dir / "Invoice app.md").write_text("# My own Invoice app note\n")   # you already have your own note with this name
    new = {"hn:invoice automation": [
        item(1, "Competitor launches WhatsApp invoice reminders: big news?"),
        item(2, "Roblox Studio adds AI assistant API"),
    ]}
    scores = json.dumps([
        {"i": 0, "project": "Invoice app", "score": 9, "why": "direct competitor"},
        {"i": 1, "project": "Game bot", "score": 6, "why": "new API"},
    ])
    radar, tg, state = make_radar(tmp_path, FakeLLM(scores), [new], [{"bitcoin/usd": 100.0}],
                                  vault={"path": str(vault_dir), "folder": "Radar"})
    for it in new["hn:invoice automation"]:
        radar.store.add_item(it, "pending")
    radar.score_batch(1.0)
    radar.vault.log_price("bitcoin/usd up +4.00% in 60 min: 104", 1.0)
    radar.store.set("last_digest_ts", 0)
    radar.run_digest(1.0 * 0 + __import__("time").time())

    base = vault_dir / "Radar"
    # your own note is untouched and not duplicated; a hub is created for the other project
    assert (vault_dir / "Invoice app.md").read_text() == "# My own Invoice app note\n"
    assert not (base / "Projects" / "Invoice app.md").exists()
    hub = (base / "Projects" / "Game bot.md").read_text()
    assert "Roblox Studio adds AI assistant API" in hub and "<!-- radar:start -->" in hub
    finds = list((base / "Finds").rglob("*.md"))
    assert len(finds) == 2
    find_note = next(f for f in finds if "Competitor" in f.name)
    assert ":" not in find_note.name and "?" not in find_note.name   # safe file name
    text = find_note.read_text()
    assert 'project: "[[Invoice app]]"' in text and "radar/alert" in text and "score: 9" in text
    dash = (base / "Radar Dashboard.md").read_text()
    assert "## Alerts" in dash and "Competitor launches" in dash
    daily = list((base / "Daily").glob("*.md"))
    assert daily and "### Ideas" in daily[0].read_text() and "[[" in daily[0].read_text()
    assert list((base / "Prices").glob("*.md"))
    assert "In Obsidian: Radar/Daily/" in tg.sent[-1]


def test_setup_picks_sensible_models():
    import setup
    assert setup.pick_model("openrouter", ["a/b", "meta/llama-x:free", "nvidia/nemotron-3-ultra:free"]) == "nvidia/nemotron-3-ultra:free"
    assert setup.pick_model("openrouter", ["a/b"]) is None
    assert setup.pick_model("gemini", ["gemini-x-flash", "gemini-x-flash-lite", "text-embedding"]) == "gemini-x-flash-lite"
    assert setup.pick_model("nvidia", ["meta/llama", "nvidia/nemotron-3-ultra-550b-a55b"]) == "nvidia/nemotron-3-ultra-550b-a55b"
