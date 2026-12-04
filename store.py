"""SQLite storage: seen items, scores, price history and small key/value state."""
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id         TEXT PRIMARY KEY,
    source     TEXT,
    title      TEXT,
    url        TEXT,
    summary    TEXT,
    published  TEXT,
    first_seen REAL,
    status     TEXT,      -- pending | scored | skipped
    project    TEXT,
    score      INTEGER,
    why        TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(status, first_seen);
CREATE TABLE IF NOT EXISTS prices (
    key   TEXT,
    ts    REAL,
    value REAL
);
CREATE INDEX IF NOT EXISTS idx_prices ON prices(key, ts);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS ideas (
    id        TEXT PRIMARY KEY,   -- hash of project + normalised title, used to skip duplicates
    project   TEXT,
    title     TEXT,
    created   REAL,
    issue_url TEXT
);
"""


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    # ---- key/value state -------------------------------------------------
    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key, value):
        self.db.execute(
            "INSERT INTO kv(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )
        self.db.commit()

    def incr(self, key):
        value = int(self.get(key, 0)) + 1
        self.set(key, value)
        return value

    # ---- items -----------------------------------------------------------
    def add_item(self, item, status="pending"):
        """Insert an item. Returns True only if it was new."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO items(id, source, title, url, summary, published, first_seen, status) "
            "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["id"], item.get("source", ""), item.get("title", ""), item.get("url", ""),
                item.get("summary", ""), item.get("published", ""), time.time(), status,
            ),
        )
        self.db.commit()
        return cur.rowcount == 1

    def pending(self, limit):
        return self.db.execute(
            "SELECT * FROM items WHERE status='pending' ORDER BY first_seen LIMIT ?", (limit,)
        ).fetchall()

    def count_pending(self):
        return self.db.execute("SELECT COUNT(*) AS n FROM items WHERE status='pending'").fetchone()["n"]

    def mark(self, item_id, status, project=None, score=None, why=None):
        self.db.execute(
            "UPDATE items SET status=?, project=?, score=?, why=? WHERE id=?",
            (status, project, score, why, item_id),
        )
        self.db.commit()

    def scored_since(self, since_ts, min_score):
        return self.db.execute(
            "SELECT * FROM items WHERE status='scored' AND first_seen>=? AND score>=? "
            "ORDER BY score DESC, first_seen DESC",
            (since_ts, min_score),
        ).fetchall()

    def stats(self):
        rows = self.db.execute("SELECT status, COUNT(*) AS n FROM items GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    def recent_scored(self, project, since_ts, min_score, limit=20):
        return self.db.execute(
            "SELECT * FROM items WHERE status='scored' AND project=? AND first_seen>=? AND score>=? "
            "ORDER BY score DESC, first_seen DESC LIMIT ?",
            (project, since_ts, min_score, limit),
        ).fetchall()

    # ---- ideas -----------------------------------------------------------
    def add_idea(self, idea_id, project, title):
        """Record an idea. Returns True only if it's new (not a duplicate of an earlier one)."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO ideas(id, project, title, created) VALUES(?, ?, ?, ?)",
            (idea_id, project, title, time.time()),
        )
        self.db.commit()
        return cur.rowcount == 1

    def recent_idea_titles(self, project, limit=40):
        rows = self.db.execute(
            "SELECT title FROM ideas WHERE project=? ORDER BY created DESC LIMIT ?", (project, limit)
        ).fetchall()
        return [r["title"] for r in rows]

    def set_issue(self, idea_id, url):
        self.db.execute("UPDATE ideas SET issue_url=? WHERE id=?", (url, idea_id))
        self.db.commit()

    # ---- prices ----------------------------------------------------------
    def add_price(self, key, ts, value):
        self.db.execute("INSERT INTO prices(key, ts, value) VALUES(?, ?, ?)", (key, ts, value))
        self.db.commit()

    def price_at_or_before(self, key, ts):
        row = self.db.execute(
            "SELECT value FROM prices WHERE key=? AND ts<=? ORDER BY ts DESC LIMIT 1", (key, ts)
        ).fetchone()
        return row["value"] if row else None

    # ---- housekeeping ----------------------------------------------------
    def prune(self, keep_days=30):
        cutoff = time.time() - keep_days * 86400
        self.db.execute("DELETE FROM items WHERE first_seen<?", (cutoff,))
        self.db.execute("DELETE FROM prices WHERE ts<?", (time.time() - 3 * 86400,))
        self.db.commit()
