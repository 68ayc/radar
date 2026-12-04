"""Writes Radar's output into an Obsidian vault, in a format AI coding agents can work from.

Layout (inside your vault):
    Radar/AGENTS.md                              how agents should use everything below
    Radar/Radar Dashboard.md                     overview: top finds and newest ideas per project
    Radar/Projects/<P>/<P> briefing.md           what changed recently for project P (context to read first)
    Radar/Projects/<P>/<P> ideas.md              task list of ideas; agents tick them off when done
    Radar/Projects/<P>/<P> ideas.jsonl           the same ideas, one JSON object per line (machine-readable)
    Radar/Finds/<date>/<title>.md                one note per relevant find, with its source link
    Radar/Prices/Prices <date>.md                live price moves (if price sources are configured)

Radar only writes inside the Radar/ folder. It appends to ideas files and never rewrites
existing lines, so ticks and notes added by agents are kept.
"""
import datetime as dt
import json
import re
import subprocess
from pathlib import Path

BAD_CHARS = r'[*"\\/<>:|?#^\[\]\n\r\t]'

AGENTS_GUIDE = """# Radar: instructions for AI coding agents

Radar watches the web for the projects below and turns what it finds into tasks.
It writes only inside this `Radar/` folder.

## Before you start work on a project
1. Read `Projects/<Project>/<Project> briefing.md` - what changed recently (competitors,
   new tools, APIs, libraries, problems people report). Use it as context.
2. Open `Projects/<Project>/<Project> ideas.md` - a task list of improvements, each with
   why (linked to its sources), how (suggested steps) and effort (S/M/L).

## Working the ideas list
- Pick an unchecked idea (`- [ ]`) that fits the current goal. Prefer S/M effort unless told otherwise.
- When it's implemented, change `- [ ]` to `- [x]` and add ` - done <YYYY-MM-DD>: <one-line note>`
  to the end of that line.
- If an idea is wrong or not worth doing, change it to `- [-]` and add a one-line reason.
- Never delete ideas or rewrite other lines; Radar appends new ideas at the bottom.
- Each idea's sources are linked notes in `Finds/`; open them to check the details before building.

## Machine-readable feed
`Projects/<Project>/<Project> ideas.jsonl` has one JSON object per idea:
`{"id", "project", "title", "why", "how", "effort", "sources", "created"}`.

## Projects
"""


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
        for sub in ("Projects", "Finds", "Prices"):
            (self.base / sub).mkdir(parents=True, exist_ok=True)
        for name in self.projects:
            self.project_dir(name).mkdir(parents=True, exist_ok=True)
        self.write_agents_guide()

    # ---- helpers -------------------------------------------------------------
    def local(self, ts):
        return dt.datetime.fromtimestamp(ts, self.tz)

    def note_name(self, row):
        return f"{safe_name(row['title'])} {row['id'][:6]}"

    def project_dir(self, project):
        return self.base / "Projects" / safe_name(project)

    def briefing_name(self, project):
        return f"{safe_name(project)} briefing"

    def ideas_name(self, project):
        return f"{safe_name(project)} ideas"

    def write_agents_guide(self):
        lines = [AGENTS_GUIDE]
        for name, p in self.projects.items():
            lines.append(f"- **{name}**: {p.get('about', '')} "
                         f"([[{self.briefing_name(name)}]], [[{self.ideas_name(name)}]])")
        (self.base / "AGENTS.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---- finds -------------------------------------------------------------------
    def write_find(self, row, project, score, why, instant_score):
        if not self.enabled or not project:
            return
        day = self.local(row["first_seen"]).date().isoformat()
        folder = self.base / "Finds" / day
        folder.mkdir(parents=True, exist_ok=True)
        tags = ["radar", "radar/" + safe_name(project).replace(" ", "-").lower()]
        if score >= instant_score:
            tags.append("radar/high")
        body = (
            "---\n"
            f"project: {yaml_str(project)}\n"
            f"score: {score}\n"
            f"source: {yaml_str(row['source'])}\n"
            f"url: {yaml_str(row['url'])}\n"
            f"found: {self.local(row['first_seen']).strftime('%Y-%m-%dT%H:%M')}\n"
            f"tags: [{', '.join(tags)}]\n"
            "---\n"
            f"# {row['title']}\n\n"
            f"Project: [[{self.briefing_name(project)}|{project}]] · **{score}/10**\n\n"
            f"> {why or 'Keyword match'}\n\n"
            f"{row['summary']}\n\n[Open source]({row['url']})\n"
        )
        (folder / f"{self.note_name(row)}.md").write_text(body, encoding="utf-8")

    # ---- briefing (context for agents) ---------------------------------------------
    def write_briefing(self, project, rows, now):
        if not self.enabled:
            return
        p = self.projects.get(project, {})
        out = [
            "---", "tags: [radar, radar/briefing]", f"project: {yaml_str(project)}",
            f"updated: {self.local(now).strftime('%Y-%m-%dT%H:%M')}", "---",
            f"# {project}: briefing", "",
            f"{p.get('about', '')}", "",
            f"What changed on the web in the last 7 days that matters to this project, highest first. "
            f"Task list: [[{self.ideas_name(project)}]].", "",
        ]
        if rows:
            for r in rows:
                out.append(f"- **{r['score']}/10** [[{self.note_name(r)}|{r['title']}]]: {r['why'] or 'keyword match'}")
        else:
            out.append("- Nothing relevant found yet.")
        path = self.project_dir(project) / f"{self.briefing_name(project)}.md"
        path.write_text("\n".join(out) + "\n", encoding="utf-8")

    # ---- ideas (task list for agents) --------------------------------------------------
    def add_ideas(self, project, ideas, now):
        """ideas: list of dicts with id, title, why, how, effort, sources (note names). Appends only."""
        if not self.enabled or not ideas:
            return
        folder = self.project_dir(project)
        md = folder / f"{self.ideas_name(project)}.md"
        if not md.exists():
            md.write_text(
                f"---\ntags: [radar, radar/ideas]\nproject: {yaml_str(project)}\n---\n"
                f"# {project}: ideas\n\n"
                f"Improvement ideas from Radar, newest at the bottom. Context: [[{self.briefing_name(project)}]]. "
                f"Agents: follow [[AGENTS]] - tick `- [x]` when done, `- [-]` if rejected, never delete lines.\n\n",
                encoding="utf-8",
            )
        day = self.local(now).date().isoformat()
        with md.open("a", encoding="utf-8") as f:
            for idea in ideas:
                srcs = ", ".join(f"[[{s}]]" for s in idea.get("sources", [])) or "-"
                f.write(f"- [ ] **{idea['title']}** ({idea.get('effort', '?')}) · added {day} · id `{idea['id']}`\n")
                f.write(f"    - why: {idea.get('why', '')}\n")
                for step in idea.get("how", []):
                    f.write(f"    - how: {step}\n")
                f.write(f"    - sources: {srcs}\n")
                if idea.get("issue_url"):
                    f.write(f"    - issue: {idea['issue_url']}\n")
        with (folder / f"{self.ideas_name(project)}.jsonl").open("a", encoding="utf-8") as f:
            for idea in ideas:
                f.write(json.dumps({**idea, "project": project, "created": day}, ensure_ascii=False) + "\n")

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

    # ---- dashboard -------------------------------------------------------------------
    def update_dashboard(self, store, digest_score, now):
        if not self.enabled:
            return
        lines = ["---", "tags: [radar]", "---", "# Radar Dashboard", "",
                 f"Updated {self.local(now):%a %d %b %H:%M}. Instructions for agents: [[AGENTS]]."]
        for name in self.projects:
            rows = store.recent_scored(name, now - 86400, digest_score, limit=5)
            titles = store.recent_idea_titles(name, limit=3)
            lines += ["", f"## {name}",
                      f"[[{self.briefing_name(name)}|Briefing]] · [[{self.ideas_name(name)}|Ideas]]", ""]
            lines += [f"- {r['score']}/10 [[{self.note_name(r)}|{r['title']}]]" for r in rows] or ["- No new finds in 24 h"]
            if titles:
                lines += ["", "Newest ideas:"] + [f"- {t}" for t in titles]
        (self.base / "Radar Dashboard.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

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
