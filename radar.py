"""Radar: a free, always-on research feed for your AI coding agents.

Loop (every `tick_seconds`):
  1. Fetch whichever sources are due (each has its own interval).
  2. New items are queued. Live prices are checked against thresholds.
  3. Every `batch_every_seconds`, one LLM call scores the queue against your projects.
     Relevant finds become notes in your Obsidian vault.
  4. Every `ideas_every_hours`, one LLM call per project turns new finds into concrete
     tasks (what, why, how, effort) that agents read from the vault, and optionally
     opens them as GitHub issues so cloud coding agents can pick them up.

Run:  python radar.py --config config.yaml
"""
import argparse
import datetime as dt
import hashlib
import os
import re
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import yaml

import sources as S
from llm import LLM, parse_json_list
from notify import make_notifier
from store import Store
from vault import Vault

SCORE_SYSTEM = (
    "You triage web items for a solo founder's software projects. For each item decide which ONE "
    "project it matters to most (or none) and score 0-10: 10 = changes what should be built now "
    "(competitor launch, new API or tool that replaces work, breaking change, clear user pain); "
    "5 = useful context for the people and AI agents building it; 0-2 = noise. Be strict: most "
    "items are noise. Reply with ONLY a JSON array like "
    '[{"i": 0, "project": "Name", "score": 7, "why": "one short sentence"}]. '
    'Use "project": "none" for irrelevant items.'
)

IDEAS_SYSTEM = (
    "You turn web findings into concrete engineering tasks for AI coding agents working on one "
    "project. Reply with ONLY a JSON array of at most 3 ideas, each: "
    '{"title": "short imperative task title", "why": "one sentence naming the finding numbers it '
    'comes from", "how": ["2-4 concrete implementation steps"], "effort": "S" or "M" or "L", '
    '"sources": [finding numbers]}. Ideas must be specific to this project, grounded in the '
    "findings, and not repeat the existing ideas listed. Reply [] if nothing is worth doing."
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


def idea_id(project, title):
    norm = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()
    return hashlib.sha1(f"{project}|{norm}".encode()).hexdigest()[:10]


class Radar:
    def __init__(self, cfg, env, store=None, llm=None, notifier=None, client=None, github=None):
        self.cfg = cfg
        self.env = env
        self.tz = ZoneInfo(cfg.get("timezone", "UTC"))
        self.store = store or Store(cfg.get("database", "radar.db"))
        self.llm = llm or LLM(cfg.get("llm", {}), self.store, env)
        self.notify = notifier or make_notifier(env)
        self.client = client or S.make_client()
        self.github = github or httpx.Client(timeout=30)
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
                # First fetch of a source: remember what's already there, don't treat old news as new.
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
                self.vault.log_price(text, now)
                if self.notify.enabled:
                    self.notify.send("PRICE " + text)
                self.store.set(f"price_alert:{key}", now)
        return True

    # ---- 2. scoring ----------------------------------------------------------
    def score_batch(self, now):
        batch_size = int(self.cfg.get("llm", {}).get("batch_size", 25))
        rows = self.store.pending(batch_size)
        if not rows:
            return
        if not self.llm.available():
            self.keyword_fallback(rows, now)
            return
        projects_txt = "\n".join(f"- {n}: {p.get('about', '')}" for n, p in self.projects.items())
        items_txt = "\n".join(
            f"{i}. {r['title']} | {r['summary'][:250]} | {r['url']}" for i, r in enumerate(rows)
        )
        reply = self.llm.chat(SCORE_SYSTEM, f"PROJECTS:\n{projects_txt}\n\nITEMS:\n{items_txt}")
        if reply is None:  # every provider failed this round; keep the queue for next time
            return
        results = {}
        for entry in parse_json_list(reply):
            try:
                results[int(entry["i"])] = entry
            except (KeyError, ValueError, TypeError):
                continue
        for i, row in enumerate(rows):
            r = results.get(i, {})
            project = r.get("project") if r.get("project") in self.projects else None
            score = int(r.get("score", 0) or 0) if project else 0
            why = (r.get("why") or "")[:300]
            self.store.mark(row["id"], "scored", project, score, why)
            if project and score >= self.digest_score:
                self.vault.write_find(row, project, score, why, self.instant_score)
            if project and score >= self.instant_score and self.notify.enabled:
                self.instant_alert(now, project, score, row, why)
        self.vault.update_dashboard(self.store, self.digest_score, now)

    def keyword_fallback(self, rows, now):
        """No LLM budget left: match on keywords and keep matches as medium-priority finds."""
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
        self.vault.update_dashboard(self.store, self.digest_score, now)

    def instant_alert(self, now, project, score, row, why):
        """Optional phone notification for top finds (only if ntfy or Telegram is configured)."""
        hour_key = f"instant:{int(now // 3600)}"
        if int(self.store.get(hour_key, 0)) >= int(self.alerts_cfg.get("max_instant_per_hour", 6)):
            return
        self.store.incr(hour_key)
        self.notify.send(f"[{project}] {score}/10  {row['title']}\n{why}\n{row['url']}")

    # ---- 3. ideas for AI agents ------------------------------------------------
    def ideas_due(self, now):
        every = float(self.cfg.get("ideas_every_hours", 6)) * 3600
        return now - float(self.store.get("last_ideas_ts", 0)) >= every

    def run_ideas(self, now):
        """Turn finds since the last run into concrete tasks per project, for agents to pick up."""
        since = float(self.store.get("last_ideas_ts", now - 86400))
        total_new = 0
        for name, project in self.projects.items():
            fresh = self.store.recent_scored(name, since, self.digest_score, limit=12)
            week = self.store.recent_scored(name, now - 7 * 86400, self.digest_score, limit=20)
            self.vault.write_briefing(name, week, now)
            if not fresh or not self.llm.available():
                continue
            existing = self.store.recent_idea_titles(name)
            notes = self.project_notes(project)
            reply = self.llm.chat(
                IDEAS_SYSTEM,
                f"PROJECT: {name}\nABOUT: {project.get('about', '')}\n"
                + (f"CURRENT NOTES:\n{notes}\n" if notes else "")
                + ("EXISTING IDEAS (do not repeat):\n" + "\n".join(f"- {t}" for t in existing) + "\n" if existing else "")
                + "\nFINDINGS:\n" + "\n".join(
                    f"{i+1}. {r['title']} | {r['why']} | {r['summary'][:200]}" for i, r in enumerate(fresh)
                ),
                max_tokens=1200,
            )
            new_ideas = []
            for raw in parse_json_list(reply)[:3]:
                title = str(raw.get("title", "")).strip()
                if not title:
                    continue
                iid = idea_id(name, title)
                if not self.store.add_idea(iid, name, title):
                    continue  # duplicate of an earlier idea
                nums = [n for n in raw.get("sources", []) if isinstance(n, int) and 1 <= n <= len(fresh)]
                how = raw.get("how", [])
                idea = {
                    "id": iid,
                    "title": title[:120],
                    "why": str(raw.get("why", ""))[:400],
                    "how": [str(s)[:300] for s in (how if isinstance(how, list) else [how])][:4],
                    "effort": str(raw.get("effort", "M"))[:1].upper(),
                    "sources": [self.vault.note_name(fresh[n - 1]) for n in nums] if self.vault.enabled else [],
                    "source_urls": [fresh[n - 1]["url"] for n in nums],
                }
                url = self.open_issue(project, idea)
                if url:
                    idea["issue_url"] = url
                    self.store.set_issue(iid, url)
                new_ideas.append(idea)
            self.vault.add_ideas(name, new_ideas, now)
            total_new += len(new_ideas)
        self.store.set("last_ideas_ts", now)
        self.vault.update_dashboard(self.store, self.digest_score, now)
        print(f"[ideas] {total_new} new ideas")
        return total_new

    def open_issue(self, project, idea):
        """Optional: open the idea as a GitHub issue so cloud coding agents can pick it up."""
        repo, token = project.get("github_repo"), self.env.get("GITHUB_TOKEN")
        if not (repo and token):
            return None
        day_key = f"issues:{repo}:{dt.date.today().isoformat()}"
        if int(self.store.get(day_key, 0)) >= int(self.cfg.get("max_issues_per_day", 3)):
            return None
        body = (
            f"**Why:** {idea['why']}\n\n**How:**\n" + "\n".join(f"- {s}" for s in idea["how"])
            + f"\n\n**Effort:** {idea['effort']}\n\n**Sources:**\n"
            + "\n".join(f"- {u}" for u in idea["source_urls"])
            + f"\n\n_Opened by Radar (idea `{idea['id']}`)._"
        )
        try:
            resp = self.github.post(
                f"https://api.github.com/repos/{repo}/issues",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                json={"title": idea["title"], "body": body, "labels": ["radar"]},
            )
            resp.raise_for_status()
            self.store.incr(day_key)
            return resp.json().get("html_url")
        except Exception as exc:
            print(f"[github] could not open issue on {repo}: {exc}")
            return None

    def project_notes(self, project):
        """Optional: read a project's own notes file (e.g. from your Obsidian vault)."""
        path = project.get("notes_file")
        if path and Path(path).expanduser().exists():
            return Path(path).expanduser().read_text(errors="ignore")[:3000]
        return ""

    # ---- one full pass (for scheduled hosts such as Render's free tier) ----------
    def run_once(self, now=None, max_seconds=600):
        """Fetch every source once, score what's new (within a time limit), then write ideas."""
        now = now or time.time()
        start = time.time()
        for src in self.sources:
            src.next_due = 0
        self.fetch_due(now)
        while self.store.count_pending() and time.time() - start < max_seconds:
            before = self.store.count_pending()
            self.score_batch(now)
            if self.store.count_pending() >= before:
                break  # AI unavailable this round; the rest waits for the next run
        new_ideas = self.run_ideas(now)
        return {"pending": self.store.count_pending(), "new_ideas": new_ideas,
                "seconds": round(time.time() - start)}

    # ---- 4. optional phone commands --------------------------------------------
    def handle_commands(self, now):
        if not self.notify.enabled:
            return
        offset, cmds = self.notify.commands(self.store.get("notify_offset", ""))
        self.store.set("notify_offset", offset)
        for cmd in cmds:
            name = cmd.split()[0].split("@")[0].lower()
            if name == "/ideas":
                n = self.run_ideas(now)
                self.notify.send(f"Ideas run done: {n} new ideas written to the vault.")
            elif name == "/status":
                st = self.store.stats()
                failing = sum(1 for s in self.sources if s.failures)
                self.notify.send(
                    f"Radar running{' (PAUSED)' if self.paused else ''}\n"
                    f"Sources: {len(self.sources)} ({failing} backing off after errors)\n"
                    f"Items: {st}\nLLM calls today: {self.llm.calls_today()}"
                    f"/{self.llm.max_calls} via {[p['name'] for p in self.llm.providers] or 'none'}"
                )
            elif name == "/pause":
                self.paused = True
                self.notify.send("Paused. Send /resume to start again.")
            elif name == "/resume":
                self.paused = False
                self.notify.send("Resumed.")
            else:
                self.notify.send("Commands: /ideas /status /pause /resume")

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
        if self.ideas_due(now):
            self.run_ideas(now)
        self.vault.maybe_git_sync(now)
        if int(now) % 86400 < int(self.cfg.get("tick_seconds", 15)):
            self.store.prune()

    def run_forever(self):
        tick = int(self.cfg.get("tick_seconds", 15))
        print(f"[radar] {len(self.sources)} sources, {len(self.projects)} projects, LLM providers: "
              f"{[p['name'] for p in self.llm.providers] or 'none (keyword mode)'}, "
              f"vault: {'on' if self.vault.enabled else 'off'}")
        if self.notify.enabled:
            self.notify.send(f"Radar started: watching {len(self.sources)} sources.")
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
    ap.add_argument("--ideas-now", action="store_true", help="run the ideas step immediately and exit")
    args = ap.parse_args()
    cfg = yaml.safe_load(Path(args.config).read_text())
    radar = Radar(cfg, load_env(args.env))
    if args.ideas_now:
        radar.run_ideas(time.time())
        return
    radar.run_forever()


if __name__ == "__main__":
    main()
