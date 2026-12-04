"""Offline end-to-end tests: fake web, fake LLM, fake notifier, fake GitHub. Run: python -m pytest -q tests"""
import json
import sys
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import radar as R  # noqa: E402
import sources as S  # noqa: E402
from notify import Ntfy, make_notifier, split_message  # noqa: E402
from store import Store  # noqa: E402

IDEAS_REPLY = json.dumps([
    {"title": "Add WhatsApp template fallback", "why": "Finding 1 shows a competitor doing it",
     "how": ["Add a template table", "Send template when the 24h window has closed"], "effort": "M",
     "sources": [1]},
    {"title": "Show payment links in reminders", "why": "Finding 1", "how": "Add a Stripe link",
     "effort": "s", "sources": [1, 99]},
])


class FakeNotifier:
    def __init__(self, enabled=False):
        self.enabled = enabled
        self.sent, self.inbox = [], []

    def send(self, text, title="Radar"):
        self.sent.append(text)

    def commands(self, offset):
        cmds, self.inbox = self.inbox, []
        return offset, cmds


class FakeLLM:
    def __init__(self, scoring_reply, ideas_reply=IDEAS_REPLY, available=True):
        self.scoring_reply, self.ideas_reply = scoring_reply, ideas_reply
        self._available = available
        self.calls = 0
        self.max_calls = 150
        self.providers = [{"name": "fake"}]
        self.last_user = ""

    def available(self):
        return self._available

    def calls_today(self):
        return self.calls

    def chat(self, system, user, max_tokens=1500):
        self.calls += 1
        self.last_user = user
        if "triage" in system:
            return "<think>hmm</think>```json\n" + self.scoring_reply + "\n```"
        return self.ideas_reply


class FakeResponse:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self._data


class FakeGitHub:
    def __init__(self):
        self.posts = []

    def post(self, url, headers=None, json=None):
        self.posts.append((url, json))
        return FakeResponse({"html_url": f"https://github.com/x/y/issues/{len(self.posts)}"})


def make_radar(tmp_path, llm, items_by_round, prices_by_round, vault=None, notifier=None,
               github=None, env=None, repo=None):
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
    if repo:
        cfg["projects"][0]["github_repo"] = repo
    cfg["sources"] = [{"type": "price", "provider": "coingecko", "ids": ["bitcoin"],
                       "every": 60, "alert_move_pct": 3, "window_minutes": 60}]
    store = Store(cfg["database"])
    notifier = notifier or FakeNotifier()
    radar = R.Radar(cfg, env or {}, store=store, llm=llm, notifier=notifier, client=object(),
                    github=github or FakeGitHub())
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
    return radar, notifier, state


def item(i, title):
    return {"id": f"id{i}", "source": "hn:x", "title": title, "url": f"https://ex.com/{i}",
            "summary": "summary text", "published": ""}


SCORES = json.dumps([
    {"i": 0, "project": "Invoice app", "score": 9, "why": "direct competitor"},
    {"i": 1, "project": "Game bot", "score": 6, "why": "new API"},
    {"i": 2, "project": "none", "score": 0, "why": ""},
])


def test_fetch_score_and_ideas_cycle(tmp_path):
    old = {"hn:invoice automation": [item(0, "old story")]}
    new = {"hn:invoice automation": [
        item(0, "old story"),
        item(1, "Competitor launches WhatsApp invoice reminders"),
        item(2, "Roblox Studio adds AI assistant API"),
        item(3, "Celebrity gossip"),
    ]}
    llm = FakeLLM(SCORES)
    radar, notifier, state = make_radar(tmp_path, llm, [old, new], [{"bitcoin/usd": 100.0}, {"bitcoin/usd": 104.0}])

    t0 = 1_800_000_000.0
    radar.fetch_due(t0)                       # round 0 primes sources: nothing pending
    assert radar.store.count_pending() == 0 and radar.store.stats().get("skipped") == 1

    state["round"] = 1
    for s in radar.sources:
        s.next_due = 0
    radar.fetch_due(t0 + 3700)                # round 1: 3 new items
    assert radar.store.count_pending() == 3
    radar.score_batch(t0 + 3700)
    assert radar.store.count_pending() == 0
    assert notifier.sent == []                # no phone notifier configured -> nothing sent

    radar.store.set("last_ideas_ts", 0)       # items carry real timestamps; look back to the start
    assert radar.run_ideas(time.time()) == 4  # 2 ideas for each project that had findings
    radar.store.set("last_ideas_ts", 0)
    assert radar.run_ideas(time.time()) == 0  # the same ideas again are skipped as duplicates
    assert "EXISTING IDEAS (do not repeat)" in llm.last_user   # the model is shown earlier ideas
    assert not radar.ideas_due(time.time())


def test_keyword_fallback_when_no_llm(tmp_path):
    llm = FakeLLM("[]", available=False)
    radar, _, _ = make_radar(tmp_path, llm, [{}], [{}])
    radar.store.add_item(item(10, "New accounts receivable automation startup"), "pending")
    radar.store.add_item(item(11, "Weather today"), "pending")
    radar.score_batch(1.0)
    rows = {r["id"]: r for r in radar.store.db.execute("SELECT * FROM items").fetchall()}
    assert rows["id10"]["project"] == "Invoice app" and rows["id10"]["score"] == 5
    assert rows["id11"]["project"] is None
    assert llm.calls == 0


def test_vault_output_for_agents(tmp_path):
    vault_dir = tmp_path / "vault"
    vault_dir.mkdir()
    new = {"hn:invoice automation": [
        item(1, "Competitor launches WhatsApp invoice reminders: big news?"),
        item(2, "Roblox Studio adds AI assistant API"),
    ]}
    scores = json.dumps([
        {"i": 0, "project": "Invoice app", "score": 9, "why": "direct competitor"},
        {"i": 1, "project": "Game bot", "score": 6, "why": "new API"},
    ])
    radar, _, _ = make_radar(tmp_path, FakeLLM(scores), [new], [{}],
                             vault={"path": str(vault_dir), "folder": "Radar"})
    for it in new["hn:invoice automation"]:
        radar.store.add_item(it, "pending")
    radar.score_batch(1.0)
    radar.store.set("last_ideas_ts", 0)
    radar.run_ideas(time.time())

    base = vault_dir / "Radar"
    guide = (base / "AGENTS.md").read_text()
    assert "instructions for AI coding agents" in guide and "[[Invoice app ideas]]" in guide

    finds = list((base / "Finds").rglob("*.md"))
    assert len(finds) == 2
    find_note = next(f for f in finds if "Competitor" in f.name)
    assert ":" not in find_note.name and "?" not in find_note.name   # safe file name
    assert "radar/high" in find_note.read_text()

    proj = base / "Projects" / "Invoice app"
    briefing = (proj / "Invoice app briefing.md").read_text()
    assert "9/10" in briefing and "Competitor launches" in briefing

    ideas_md = proj / "Invoice app ideas.md"
    text = ideas_md.read_text()
    assert "- [ ] **Add WhatsApp template fallback** (M)" in text
    assert "how: Send template when the 24h window has closed" in text
    assert f"[[{find_note.stem}]]" in text                            # idea links to its source note
    assert "(S)" in text                                               # effort normalised to upper case

    # an agent ticks the first idea; the next run must keep that tick and only append
    ideas_md.write_text(text.replace("- [ ] **Add WhatsApp", "- [x] **Add WhatsApp", 1))
    radar.llm.ideas_reply = json.dumps([{"title": "Add dunning schedule presets", "why": "Finding 1",
                                         "how": ["Add presets"], "effort": "S", "sources": [1]}])
    radar.store.set("last_ideas_ts", 0)
    radar.run_ideas(time.time())
    text2 = ideas_md.read_text()
    assert "- [x] **Add WhatsApp template fallback**" in text2 and "Add dunning schedule presets" in text2

    feed = [json.loads(line) for line in (proj / "Invoice app ideas.jsonl").read_text().splitlines()]
    assert len(feed) == 3 and feed[0]["project"] == "Invoice app" and feed[0]["how"]

    dash = (base / "Radar Dashboard.md").read_text()
    assert "[[AGENTS]]" in dash and "Add dunning schedule presets" in dash


def test_github_issues_optional_and_capped(tmp_path):
    gh = FakeGitHub()
    new = {"hn:invoice automation": [item(1, "Competitor launches WhatsApp invoice reminders")]}
    scores = json.dumps([{"i": 0, "project": "Invoice app", "score": 9, "why": "direct competitor"}])
    radar, _, _ = make_radar(tmp_path, FakeLLM(scores), [new], [{}], github=gh,
                             env={"GITHUB_TOKEN": "t"}, repo="me/invoice-app")
    radar.cfg["max_issues_per_day"] = 1
    radar.store.add_item(new["hn:invoice automation"][0], "pending")
    radar.score_batch(1.0)
    radar.store.set("last_ideas_ts", 0)
    radar.run_ideas(time.time())
    assert len(gh.posts) == 1                                   # capped at 1 per day
    url, payload = gh.posts[0]
    assert url.endswith("/repos/me/invoice-app/issues") and payload["labels"] == ["radar"]
    assert "https://ex.com/1" in payload["body"]

    # no token -> no issues
    gh2 = FakeGitHub()
    (tmp_path / "b").mkdir()
    radar2, _, _ = make_radar(tmp_path / "b", FakeLLM(scores), [new], [{}], github=gh2, repo="me/x")
    radar2.store.add_item(new["hn:invoice automation"][0], "pending")
    radar2.score_batch(1.0)
    radar2.store.set("last_ideas_ts", 0)
    radar2.run_ideas(time.time())
    assert gh2.posts == []


def test_notifier_is_optional(tmp_path):
    assert make_notifier({}).enabled is False                       # default: no phone pushes
    assert isinstance(make_notifier({"NTFY_TOPIC": "abc"}), Ntfy)
    notifier = FakeNotifier(enabled=True)
    radar, _, _ = make_radar(tmp_path, FakeLLM("[]"), [{}], [{}], notifier=notifier)
    notifier.inbox = ["/status"]
    radar.handle_commands(1.0)
    assert notifier.sent and notifier.sent[-1].startswith("Radar running")
    chunks = split_message("x" * 9000)
    assert all(len(c) <= 3501 for c in chunks) and "".join(c.strip() for c in chunks) == "x" * 9000


def test_ntfy_command_parsing():
    n = Ntfy("topic")

    class Resp:
        text = "\n".join([
            json.dumps({"event": "open"}),
            json.dumps({"event": "message", "id": "a1", "message": "[Invoice app] 9/10 alert"}),
            json.dumps({"event": "message", "id": "a2", "message": "/status"}),
        ])

        def raise_for_status(self):
            pass

    n.client.get = lambda url, params=None: Resp()
    offset, cmds = n.commands("")
    assert cmds == ["/status"] and offset == "a2"


def test_setup_picks_sensible_models():
    import setup
    assert setup.pick_model("openrouter", ["a/b", "meta/llama-x:free", "nvidia/nemotron-3-ultra:free"]) == "nvidia/nemotron-3-ultra:free"
    assert setup.pick_model("openrouter", ["a/b"]) is None
    assert setup.pick_model("gemini", ["gemini-x-flash", "gemini-x-flash-lite", "text-embedding"]) == "gemini-x-flash-lite"
    assert setup.pick_model("nvidia", ["meta/llama", "nvidia/nemotron-3-ultra-550b-a55b"]) == "nvidia/nemotron-3-ultra-550b-a55b"


def test_render_mode_run_pushes_to_vault_repo(tmp_path, monkeypatch):
    """serve.py: one full pass, then output, config and state are pushed to the vault repo."""
    import subprocess
    import serve

    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    vault = tmp_path / "vault"
    subprocess.run(["git", "clone", "-q", str(remote), str(vault)], check=True)
    subprocess.run(["git", "-C", str(vault), "-c", "user.name=t", "-c", "user.email=t@t",
                    "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(vault), "push", "-q", "origin", "HEAD:main"], check=True)
    monkeypatch.setattr(serve, "VAULT_DIR", vault)

    new = {"hn:accounts receivable automation": [item(1, "Competitor launches WhatsApp invoice reminders")]}

    def fake_radar(cfg, env):
        cfg["projects"] = cfg["projects"][:1]
        cfg["sources"] = []
        cfg["auto_sources"] = {"hn_every": 60}
        r = R.Radar(cfg, env, llm=FakeLLM(json.dumps([{"i": 0, "project": "My SaaS", "score": 9, "why": "x"}])),
                    notifier=FakeNotifier(), client=object(), github=FakeGitHub())
        r.store.set("primed:hn:accounts receivable automation", "1")   # pretend an earlier run primed it
        r.store.set("last_ideas_ts", 0)
        return r

    monkeypatch.setattr(serve, "Radar", fake_radar)
    S.run_source = lambda client, src, env: new.get(src.key, [])
    serve.do_run()
    assert serve.LAST_RUN["status"] == "ok", serve.LAST_RUN
    assert serve.LAST_RUN["new_ideas"] == 2

    files = subprocess.run(["git", "--git-dir", str(remote), "ls-tree", "-r", "--name-only", "main"],
                           capture_output=True, text=True).stdout
    assert "Radar/AGENTS.md" in files and "Radar/config.yaml" in files and "Radar/.state/radar.db" in files
    assert "Radar/Projects/My SaaS/My SaaS ideas.md" in files

    assert serve.authorized("key=abc", "abc") and not serve.authorized("key=abd", "abc")
    assert not serve.authorized("", "")                          # no RUN_KEY set -> never runs


def test_llm_sends_provider_extra_body(tmp_path):
    from llm import LLM

    sent = {}

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {"content": "<think>x</think>[1]"}}]}

    cfg = yaml.safe_load((ROOT / "config.example.yaml").read_text())["llm"]
    llm = LLM(cfg, Store(str(tmp_path / "l.db")), {"NVIDIA_API_KEY": "k"})
    llm.client.post = lambda url, headers=None, json=None: (sent.update(json), Resp())[1]
    assert llm.chat("s", "u") == "[1]"
    assert sent["model"] == "nvidia/nemotron-3-ultra-550b-a55b"
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}
