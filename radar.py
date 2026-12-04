"""Radar: a free, always-on agent that watches the web for your projects.

Loop (every `tick_seconds`):
  1. Fetch whichever sources are due (each has its own interval).
  2. New items are queued. Live prices are checked against alert thresholds.
  3. Every `batch_every_seconds`, one LLM call scores the queue against your
     projects. High scores -> instant phone alert. Medium -> saved for the digest.
  4. Once a day, one LLM call per project turns the day's finds into ideas.

Run:  python radar.py --config config.yaml
"""
import argparse
import datetime as dt
import os
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

import sources as S
from llm import LLM, parse_json_list
from notify import Telegram
from store import Store
from vault import Vault

SCORE_SYSTEM = (
    "You triage web items for a solo founder. For each item decide which ONE project it "
    "matters to most (or none) and score 0-10: 10 = act on this today (competitor launch, "
    "major news, a tool that changes how the project is built); 5 = worth reading this week; "
    "0-2 = noise. Be strict: most items are noise. Reply with ONLY a JSON array like "
    '[{"i": 0, "project": "Name", "score": 7, "why": "one short sentence"}]. '
    'Use "project": "none" for irrelevant items.'
)

IDEAS_SYSTEM = (
    "You are a sharp product advisor. Given a project and today's relevant finds from the web, "
    "give up to 3 specific, actionable ideas to improve the project. Each idea must name the "
    "item number(s) it comes from. No generic advice. If nothing is genuinely useful, reply "
    "exactly: Nothing worth acting on today. Plain text, short bullets, no markdown headers."
)


def load_env(path):
    env = dict(os.environ)
    if path and Path(path).exists():
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return env


class Radar:
    def __init__(self, cfg, env, store=None, llm=None, telegram=None, client=None):
        self.cfg = cfg
        self.env = env
        self.tz = ZoneInfo(cfg.get("timezone", "UTC"))
        self.store = store or Store(cfg.get("database", "radar.db"))
        self.llm = llm or LLM(cfg.get("llm", {}), self.store, env)
        self.tg = telegram or Telegram(env.get("TELEGRAM_BOT_TOKEN"), env.get("TELEGRAM_CHAT_ID"))
        self.client = client or S.make_client()
        self.sources = S.build_sources(cfg)
        self.projects = {p["name"]: p for p in cfg.get("projects", [])}
        self.alerts_cfg = cfg.get("alerts", {})
        self.instant_score = int(self.alerts_cfg.get("instant_score", 8))
        self.digest_score = int(self.alerts_cfg.get("digest_score", 5))
        self.vault = Vault(cfg.get("vault"), self.projects, self.tz)
        self.last_batch = 0.0
        self.paused = False

    # ---- 1. fetching -------------------------------------------------------
    def fetch_due(self, now):
        for src in self.sources:
            if not src.due(now):
                continue
            if src.kind == "price":
                ok = self.check_prices(src, now)
                src.done(now, ok)
                continue
            try:
                items = S.run_source(self.client, src, self.env)
                primed = self.store.get(f"primed:{src.key}") == "1"
                # First fetch of a source: remember what's already there, don't alert on old news.
                status = "pending" if primed else "skipped"
                new = sum(self.store.add_item(it, status) for it in items)
                if not primed:
                    self.store.set(f"primed:{src.key}", "1")
                if new and primed:
                    print(f"[fetch] {src.key}: {new} new")
                src.done(now, True)
            except Exception as exc:
                print(f"[fetch] {src.key} failed: {exc}")
                src.done(now, False)

    def check_prices(self, src, now):
        p = src.params
        try:
            if p.get("provider", "coingecko") == "coingecko":
                prices = S.fetch_coingecko(self.client, p["ids"], p.get("vs", "usd"))
            else:
                token = self.env.get(p.get("api_key_env", "FINNHUB_API_KEY"))
                if not token:
                    return True
                prices = S.fetch_finnhub(self.client, p["symbols"], token)
        except Exception as exc:
            print(f"[price] {src.key} failed: {exc}")
            return False
        window = float(p.get("window_minutes", 60)) * 60
        threshold = float(p.get("alert_move_pct", 3))
        for key, value in prices.items():
            self.store.add_price(key, now, value)
            past = self.store.price_at_or_before(key, now - window)
            if not past:
                continue
            move = (value - past) / past * 100
            last_alert = float(self.store.get(f"price_alert:{key}", 0))
            if abs(move) >= threshold and now - last_alert >= window:
                arrow = "up" if move > 0 else "down"
                text = f"{key} {arrow} {move:+.2f}% in {int(window/60)} min: {value:,.4g}"
                self.tg.send("PRICE " + text)
                self.vault.log_price(text, now)
                self.store.set(f"price_alert:{key}", now)
        return True

    # ---- 2. scoring ----------------------------------------------------------
    def score_batch(self, now):
        batch_size = int(self.cfg.get("llm", {}).get("batch_size", 25))
        rows = self.store.pending(batch_size)
        if not rows:
            return
        if not self.llm.available():
            self.keyword_fallback(rows)
            return
        projects_txt = "\n".join(f"- {n}: {p.get('about', '')}" for n, p in self.projects.items())
        items_txt = "\n".join(
            f"{i}. {r['title']} | {r['summary'][:250]} | {r['url']}" for i, r in enumerate(rows)
        )
        reply = self.llm.chat(SCORE_SYSTEM, f"PROJECTS:\n{projects_txt}\n\nITEMS:\n{items_txt}")
        results = {}
        for entry in parse_json_list(reply):
            try:
                results[int(entry["i"])] = entry
            except (KeyError, ValueError, TypeError):
                continue
        if reply is None:  # every provider failed this round; keep the queue for next time
            return
        for i, row in enumerate(rows):
            r = results.get(i, {})
            project = r.get("project") if r.get("project") in self.projects else None
            score = int(r.get("score", 0) or 0) if project else 0
            why = (r.get("why") or "")[:300]
            self.store.mark(row["id"], "scored", project, score, why)
            if project and score >= self.digest_score:
                self.vault.write_find(row, project, score, why, self.instant_score)
            if project and score >= self.instant_score:
                self.instant_alert(now, project, score, row, why)
        self.vault.update_dashboard(self.store, self.instant_score, self.digest_score, now)

    def keyword_fallback(self, rows):
        """No LLM budget left: match on keywords, save matches for the digest only."""
        for row in rows:
            text = f"{row['title']} {row['summary']}".lower()
            match = next(
                (n for n, p in self.projects.items()
                 if any(k.lower() in text for k in p.get("keywords", []))),
                None,
            )
            self.store.mark(row["id"], "scored", match, self.digest_score if match else 0, "keyword match")
            if match:
                self.vault.write_find(row, match, self.digest_score, "Keyword match", self.instant_score)
        self.vault.update_dashboard(self.store, self.instant_score, self.digest_score, time.time())

    def instant_alert(self, now, project, score, row, why):
        hour_key = f"instant:{int(now // 3600)}"
        if int(self.store.get(hour_key, 0)) >= int(self.alerts_cfg.get("max_instant_per_hour", 6)):
            return  # anti-spam: the item still lands in the digest
        self.store.incr(hour_key)
        self.tg.send(f"[{project}] {score}/10  {row['title']}\n{why}\n{row['url']}")

    # ---- 3. daily ideas digest ---------------------------------------------
    def digest_due(self, now):
        local = dt.datetime.fromtimestamp(now, self.tz)
        hh, mm = map(int, str(self.cfg.get("digest_time", "08:00")).split(":"))
        today = local.date().isoformat()
        return (local.hour, local.minute) >= (hh, mm) and self.store.get("last_digest_date") != today

    def run_digest(self, now):
        local = dt.datetime.fromtimestamp(now, self.tz)
        since = float(self.store.get("last_digest_ts", now - 86400))
        min_score = int(self.alerts_cfg.get("digest_score", 5))
        rows = self.store.scored_since(since, min_score)
        by_project = {}
        for r in rows:
            by_project.setdefault(r["project"], []).append(r)

        parts = [f"RADAR DAILY  {local:%a %d %b}  ({len(rows)} relevant finds)"]
        sections = []
        for name, project in self.projects.items():
            found = by_project.get(name, [])[:12]
            if not found:
                continue
            listing = "\n".join(f"{i+1}. {r['title']} ({r['score']}/10) {r['url']}" for i, r in enumerate(found))
            notes = self.project_notes(project)
            ideas = self.llm.chat(
                IDEAS_SYSTEM,
                f"PROJECT: {name}\nABOUT: {project.get('about', '')}\n"
                + (f"CURRENT NOTES:\n{notes}\n" if notes else "")
                + f"\nTODAY'S FINDS:\n" + "\n".join(
                    f"{i+1}. {r['title']} | {r['why']} | {r['summary'][:200]}" for i, r in enumerate(found)
                ),
                max_tokens=900,
            )
            block = f"\n== {name} ==\n{listing}"
            if ideas:
                block += f"\n\nIdeas:\n{ideas}"
            parts.append(block)
            sections.append((name, found, ideas))
        if len(parts) == 1:
            parts.append("\nNothing relevant in the last 24 hours.")
        note = self.vault.write_daily(now, len(rows), sections)
        if note:
            parts.append(f"\nIn Obsidian: Radar/Daily/{note}")
        stats = self.store.stats()
        parts.append(f"\n(LLM calls today: {self.llm.calls_today()} | queue: {stats.get('pending', 0)})")
        self.tg.send("\n".join(parts))
        self.store.set("last_digest_date", local.date().isoformat())
        self.store.set("last_digest_ts", now)

    def project_notes(self, project):
        """Optional: read a project's notes file (e.g. from your Obsidian vault)."""
        path = project.get("notes_file")
        if path and Path(path).expanduser().exists():
            return Path(path).expanduser().read_text(errors="ignore")[:3000]
        return ""

    # ---- 4. phone commands ---------------------------------------------------
    def handle_commands(self, now):
        offset = int(self.store.get("tg_offset", 0))
        offset, cmds = self.tg.commands(offset)
        self.store.set("tg_offset", offset)
        for cmd in cmds:
            name = cmd.split()[0].split("@")[0].lower()
            if name == "/digest":
                self.run_digest(now)
            elif name == "/status":
                st = self.store.stats()
                due_soon = sum(1 for s in self.sources if s.failures)
                self.tg.send(
                    f"Radar running{' (PAUSED)' if self.paused else ''}\n"
                    f"Sources: {len(self.sources)} ({due_soon} backing off after errors)\n"
                    f"Items: {st}\nLLM calls today: {self.llm.calls_today()}"
                    f"/{self.llm.max_calls} via {[p['name'] for p in self.llm.providers] or 'none'}"
                )
            elif name == "/pause":
                self.paused = True
                self.tg.send("Paused. Send /resume to start again.")
            elif name == "/resume":
                self.paused = False
                self.tg.send("Resumed.")
            else:
                self.tg.send("Commands: /digest /status /pause /resume")

    # ---- main loop -----------------------------------------------------------
    def tick(self, now=None):
        now = now or time.time()
        self.handle_commands(now)
        if self.paused:
            return
        self.fetch_due(now)
        batch_every = float(self.cfg.get("llm", {}).get("batch_every_seconds", 600))
        if now - self.last_batch >= batch_every and self.store.count_pending():
            self.score_batch(now)
            self.last_batch = now
        if self.digest_due(now):
            self.run_digest(now)
        self.vault.maybe_git_sync(now)
        if int(now) % 86400 < int(self.cfg.get("tick_seconds", 15)):
            self.store.prune()

    def run_forever(self):
        tick = int(self.cfg.get("tick_seconds", 15))
        print(f"[radar] {len(self.sources)} sources, LLM providers: "
              f"{[p['name'] for p in self.llm.providers] or 'none (keyword mode)'}")
        self.tg.send(f"Radar started: watching {len(self.sources)} sources. Send /status anytime.")
        while True:
            start = time.time()
            try:
                self.tick(start)
            except Exception as exc:
                print(f"[radar] tick error: {exc}")
            time.sleep(max(1.0, tick - (time.time() - start)))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--digest-now", action="store_true", help="send a digest immediately and exit")
    args = ap.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text())
    radar = Radar(cfg, load_env(args.env))
    if args.digest_now:
        radar.run_digest(time.time())
        return
    radar.run_forever()


if __name__ == "__main__":
    main()
