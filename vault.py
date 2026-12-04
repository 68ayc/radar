"""Writes Radar's output into an Obsidian vault so Obsidian becomes the UI.

Layout (inside your vault):
    Radar/Radar Dashboard.md          home page: alerts, top finds per project, price moves
    Radar/Projects/<Project>.md       hub note per project (only created if you don't have one)
    Radar/Finds/<date>/<title>.md     one note per relevant find, linked to its project
    Radar/Daily/Radar daily <date>.md the daily digest with ideas
    Radar/Prices/Prices <date>.md     live price moves

Radar only writes inside the Radar/ folder. Your own notes are never edited.
"""
import datetime as dt
import json
import re
import subprocess
import time
from pathlib import Path

START, END = "<!-- radar:start -->", "<!-- radar:end -->"
BAD_CHARS = r'[*"\\/<>:|?#^\[\]\n\r\t]'


def safe_name(text, limit=70):
    text = re.sub(BAD_CHARS, " ", text or "untitled")
    text = re.sub(r"\s+", " ", text).strip().rstrip(".")
    return text[:limit].strip() or "untitled"


def yaml_str(value):
    return json.dumps(str(value), ensure_ascii=False)  # JSON strings are valid YAML


class Vault:
    def __init__(self, cfg, projects, tz):
        self.enabled = bool(cfg and cfg.get("path"))
        self.projects = projects
        self.tz = tz
        if not self.enabled:
            return
        self.root = Path(cfg["path"]).expanduser()
        self.base = self.root / cfg.get("folder", "Radar")
        self.git = bool(cfg.get("git_sync"))
        self.git_every = int(cfg.get("git_sync_every_seconds", 300))
        self.last_git = 0.0
        for sub in ("Projects", "Finds", "Daily", "Prices"):
            (self.base / sub).mkdir(parents=True, exist_ok=True)
        self.ensure_project_hubs()

    # ---- helpers -------------------------------------------------------------
    def local(self, ts):
        return dt.datetime.fromtimestamp(ts, self.tz)

    def note_name(self, row):
        return f"{safe_name(row['title'])} {row['id'][:6]}"

    def project_link(self, project):
        return f"[[{project}]]" if project else ""

    def _existing_note(self, name):
        """True if the vault already has a note called `name` outside Radar/."""
        for p in self.root.rglob(f"{name}.md"):
            if self.base not in p.parents:
                return True
        return False

    # ---- project hubs ----------------------------------------------------------
    def ensure_project_hubs(self):
        for name, p in self.projects.items():
            hub = self.base / "Projects" / f"{safe_name(name)}.md"
            if hub.exists() or self._existing_note(name):
                continue  # your own note wins; links to [[name]] will point at it
            kws = ", ".join(p.get("keywords", []))
            hub.write_text(
                f"---\ntags: [radar-project]\n---\n# {name}\n\n{p.get('about', '')}\n\n"
                f"Watching: {kws}\n\n{START}\n{END}\n",
                encoding="utf-8",
            )

    def update_hubs(self, store):
        since = time.time() - 7 * 86400
        for name in self.projects:
            hub = self.base / "Projects" / f"{safe_name(name)}.md"
            if not hub.exists():
                continue
            text = hub.read_text(encoding="utf-8")
            if START not in text or END not in text:
                continue
            rows = store.db.execute(
                "SELECT * FROM items WHERE status='scored' AND project=? AND first_seen>=? "
                "ORDER BY score DESC, first_seen DESC LIMIT 15",
                (name, since),
            ).fetchall()
            lines = ["## Latest finds (7 days)"] + [
                f"- [[{self.note_name(r)}|{r['title']}]] · {r['score']}/10" for r in rows
            ] if rows else ["## Latest finds (7 days)", "- Nothing yet."]
            new = text.split(START)[0] + START + "\n" + "\n".join(lines) + "\n" + END + text.split(END, 1)[1]
            if new != text:
                hub.write_text(new, encoding="utf-8")

    # ---- finds -------------------------------------------------------------------
    def write_find(self, row, project, score, why, instant_score):
        if not self.enabled or not project:
            return
        day = self.local(row["first_seen"]).date().isoformat()
        folder = self.base / "Finds" / day
        folder.mkdir(parents=True, exist_ok=True)
        tags = ["radar", "radar/" + safe_name(project).replace(" ", "-").lower()]
        if score >= instant_score:
            tags.append("radar/alert")
        body = (
            "---\n"
            f"project: {yaml_str(self.project_link(project))}\n"
            f"score: {score}\n"
            f"source: {yaml_str(row['source'])}\n"
            f"url: {yaml_str(row['url'])}\n"
            f"found: {self.local(row['first_seen']).strftime('%Y-%m-%dT%H:%M')}\n"
            f"tags: [{', '.join(tags)}]\n"
            "---\n"
            f"# {row['title']}\n\n"
            f"Project: {self.project_link(project)} · **{score}/10**\n\n"
            f"> {why or 'Keyword match'}\n\n"
            f"{row['summary']}\n\n[Open source]({row['url']})\n"
        )
        (folder / f"{self.note_name(row)}.md").write_text(body, encoding="utf-8")

    # ---- prices ------------------------------------------------------------------
    def log_price(self, text, now):
        if not self.enabled:
            return
        day = self.local(now).date().isoformat()
        path = self.base / "Prices" / f"Prices {day}.md"
        if not path.exists():
            path.write_text(f"---\ntags: [radar, radar/prices]\n---\n# Price moves {day}\n\n", encoding="utf-8")
        with path.open("a", encoding="utf-8") as f:
            f.write(f"- {self.local(now):%H:%M} {text}\n")

    # ---- daily digest --------------------------------------------------------------
    def write_daily(self, now, total, sections):
        """sections: list of (project, rows, ideas_text_or_None)"""
        if not self.enabled:
            return None
        day = self.local(now).date().isoformat()
        out = [f"---\ntags: [radar, radar/daily]\ndate: {day}\n---\n",
               f"# Radar daily {day}\n", f"{total} relevant finds. Prices: [[Prices {day}]]\n"]
        for project, rows, ideas in sections:
            out.append(f"\n## {self.project_link(project)}\n")
            out += [f"{i+1}. [[{self.note_name(r)}|{r['title']}]] · {r['score']}/10" for i, r in enumerate(rows)]
            if ideas:
                out.append("\n### Ideas\n" + ideas.strip())
        if not sections:
            out.append("\nNothing relevant in the last 24 hours.")
        name = f"Radar daily {day}"
        (self.base / "Daily" / f"{name}.md").write_text("\n".join(out) + "\n", encoding="utf-8")
        return name

    # ---- dashboard -------------------------------------------------------------------
    def update_dashboard(self, store, instant_score, digest_score, now):
        if not self.enabled:
            return
        day = self.local(now).date().isoformat()
        alerts = store.db.execute(
            "SELECT * FROM items WHERE status='scored' AND score>=? AND first_seen>=? "
            "ORDER BY first_seen DESC LIMIT 15", (instant_score, now - 2 * 86400)).fetchall()
        lines = ["---", "tags: [radar]", "---", "# Radar Dashboard", "",
                 f"Updated {self.local(now):%a %d %b %H:%M} · Latest digest: [[Radar daily {day}]] · "
                 f"Prices: [[Prices {day}]]", "", "## Alerts (last 48 h)"]
        lines += [f"- [[{self.note_name(r)}|{r['title']}]] · {self.project_link(r['project'])} · {r['score']}/10"
                  for r in alerts] or ["- None"]
        for name in self.projects:
            rows = store.db.execute(
                "SELECT * FROM items WHERE status='scored' AND project=? AND score>=? AND first_seen>=? "
                "ORDER BY score DESC, first_seen DESC LIMIT 5",
                (name, digest_score, now - 86400)).fetchall()
            lines += ["", f"## {self.project_link(name)}"]
            lines += [f"- [[{self.note_name(r)}|{r['title']}]] · {r['score']}/10" for r in rows] or ["- Nothing in 24 h"]
        (self.base / "Radar Dashboard.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.update_hubs(store)

    # ---- sync to your devices --------------------------------------------------------
    def maybe_git_sync(self, now):
        """Commit Radar/ and push to the vault's git remote (private GitHub repo)."""
        if not (self.enabled and self.git) or now - self.last_git < self.git_every:
            return
        self.last_git = now

        def git(*args):
            return subprocess.run(["git", "-C", str(self.root), *args],
                                  capture_output=True, text=True, timeout=120)
        try:
            git("pull", "--rebase", "--autostash", "-q")
            git("add", "-A", str(self.base.relative_to(self.root)))
            if git("diff", "--cached", "--quiet").returncode != 0:
                git("commit", "-q", "-m", f"radar: update {self.local(now):%Y-%m-%d %H:%M}")
                res = git("push", "-q")
                if res.returncode != 0:
                    print(f"[vault] git push failed: {res.stderr.strip()[:200]}")
        except Exception as exc:
            print(f"[vault] git sync error: {exc}")
