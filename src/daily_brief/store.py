import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS mailbox_state (
    account TEXT PRIMARY KEY,
    uidvalidity INTEGER NOT NULL,
    last_uid INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    key TEXT UNIQUE NOT NULL,
    account TEXT NOT NULL,
    uidvalidity INTEGER NOT NULL,
    uid INTEGER NOT NULL,
    sender TEXT NOT NULL,
    subject TEXT NOT NULL,
    category TEXT,
    importance INTEGER,
    summary TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    grp TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS digest_items (
    grp TEXT NOT NULL,
    item_id INTEGER NOT NULL,
    PRIMARY KEY (grp, item_id)
);
CREATE TABLE IF NOT EXISTS usage (
    grp TEXT PRIMARY KEY,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    mails INTEGER NOT NULL,
    calls INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    seconds REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS digests (
    grp TEXT PRIMARY KEY,
    header TEXT NOT NULL,
    show_low INTEGER NOT NULL DEFAULT 0,
    footer TEXT NOT NULL DEFAULT ''
);
"""


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(digests)")}
        if "show_low" not in columns:
            self.db.execute("ALTER TABLE digests ADD COLUMN show_low INTEGER NOT NULL DEFAULT 0")
        if "footer" not in columns:
            self.db.execute("ALTER TABLE digests ADD COLUMN footer TEXT NOT NULL DEFAULT ''")
        # A mail can be in several digests (/digest N shows old ones again); items.grp held only one.
        self.db.execute("INSERT OR IGNORE INTO digest_items SELECT grp, id FROM items WHERE grp IS NOT NULL")
        self.db.commit()

    def mailbox_state(self, account: str) -> tuple[int | None, int | None]:
        row = self.db.execute("SELECT uidvalidity, last_uid FROM mailbox_state WHERE account = ?",
                              (account,)).fetchone()
        return (row["uidvalidity"], row["last_uid"]) if row else (None, None)

    def set_mailbox_state(self, account: str, uidvalidity: int, last_uid: int) -> None:
        self.db.execute(
            "INSERT INTO mailbox_state (account, uidvalidity, last_uid) VALUES (?, ?, ?) "
            "ON CONFLICT(account) DO UPDATE SET uidvalidity = excluded.uidvalidity, last_uid = excluded.last_uid",
            (account, uidvalidity, last_uid))
        self.db.commit()

    def known(self, key: str) -> bool:
        return self.item_by_key(key) is not None

    def item_by_key(self, key: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM items WHERE key = ?", (key,)).fetchone()

    def add_item(self, mail, summary) -> int:
        cur = self.db.execute(
            "INSERT INTO items (key, account, uidvalidity, uid, sender, subject, category, importance, summary) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (mail.key, mail.account, mail.uidvalidity, mail.uid, mail.sender, mail.subject,
             summary.category if summary else None, summary.importance if summary else None,
             summary.text if summary else None))
        self.db.commit()
        return cur.lastrowid

    def item(self, item_id: int) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()

    def set_status(self, item_id: int, status: str) -> None:
        self.db.execute("UPDATE items SET status = ? WHERE id = ?", (status, item_id))
        self.db.commit()

    def set_group(self, item_ids: list[int], group: str) -> None:
        self.db.executemany("INSERT OR IGNORE INTO digest_items (grp, item_id) VALUES (?, ?)",
                            [(group, i) for i in item_ids])
        self.db.commit()

    def group_items(self, group: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT items.* FROM items JOIN digest_items ON digest_items.item_id = items.id "
            "WHERE digest_items.grp = ? ORDER BY items.id", (group,)).fetchall()

    def add_digest(self, group: str, header: str, footer: str = "") -> None:
        self.db.execute("INSERT INTO digests (grp, header, footer) VALUES (?, ?, ?)", (group, header, footer))
        self.db.commit()

    def add_usage(self, group: str, mails: int, u) -> None:
        self.db.execute(
            "INSERT INTO usage (grp, mails, calls, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_tokens, cost_usd, seconds) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (group, mails, u.calls, u.input_tokens, u.output_tokens, u.cache_read_tokens,
             u.cache_write_tokens, u.cost_usd, u.seconds))
        self.db.commit()

    def stats(self) -> sqlite3.Row:
        return self.db.execute("SELECT count(*) AS items, coalesce(sum(status = 'deleted'), 0) AS deleted "
                               "FROM items").fetchone()

    def usage_total(self, since: str | None = None) -> sqlite3.Row:
        """Digests, mails and cost since a UTC 'YYYY-MM-DD HH:MM:SS' (all time without one)."""
        return self.db.execute(
            "SELECT count(*) AS digests, coalesce(sum(mails), 0) AS mails, coalesce(sum(cost_usd), 0) AS cost_usd "
            "FROM usage WHERE created_at >= ?", (since or "",)).fetchone()

    def digest(self, group: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM digests WHERE grp = ?", (group,)).fetchone()

    def toggle_show_low(self, group: str) -> None:
        self.db.execute("UPDATE digests SET show_low = 1 - show_low WHERE grp = ?", (group,))
        self.db.commit()
