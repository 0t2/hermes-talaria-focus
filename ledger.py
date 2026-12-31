"""What Focus remembers between passes and after a restart. One SQLite file for the whole machine."""
from contextlib import contextmanager
import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS items(
  key TEXT PRIMARY KEY, ref TEXT, kind TEXT, code TEXT, title TEXT, url TEXT, since REAL, seen REAL, state TEXT,
  detail TEXT, body TEXT, shown TEXT, chat TEXT, how TEXT, card TEXT, notice INTEGER, closed REAL, why TEXT, was TEXT);
CREATE INDEX IF NOT EXISTS items_ref ON items(ref, state);
CREATE TABLE IF NOT EXISTS notices(
  id INTEGER PRIMARY KEY, chat TEXT, card TEXT, old TEXT, about TEXT, text TEXT, made REAL, rung REAL, woken REAL, read REAL, state TEXT, again INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS restarts(key TEXT PRIMARY KEY, ref TEXT, at REAL, token TEXT, text TEXT, parent TEXT, comment TEXT, run TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS hands(card TEXT PRIMARY KEY, item TEXT, ref TEXT, at REAL, shown TEXT, said TEXT, state TEXT);
CREATE TABLE IF NOT EXISTS answers(
  submission TEXT PRIMARY KEY, item TEXT, words TEXT, at REAL, chat TEXT, parent TEXT, comment TEXT, run TEXT, state TEXT, note TEXT, seen REAL,
  failed REAL, told REAL, busy REAL, follows TEXT);
CREATE TABLE IF NOT EXISTS routes(card TEXT PRIMARY KEY, chat TEXT);
CREATE TABLE IF NOT EXISTS recent(id TEXT PRIMARY KEY, at REAL, detail TEXT);
"""
# new: held back until it has lasted. told: Hermes said it. listed: on the board only. sent: said in the chat. restarted: Focus let it go on.
# handed: the agent of the chat's profile has a card about it. Each such card is a row of hands: what it showed of a question, what the agent wrote at the end.
# hands.state: open, report (finished, and the chat has to hear of it), broke (the same for a card that failed after its matter was closed), done,
# back (the matter still stands, so the user gets it), over (it ended without the agent).
# items.shown is what the chat last saw of a question, {comment, preview, gist}. items.was is the state before it was closed.
# notices.card wakes the chat now, notices.old lists the cards that did so before, separated by spaces. notices.about lists the item keys, null for
# a message that is about no item. made: written down. rung: the event that wakes the chat was made. woken: its turn began. read: it stands in the chat.
# answers.state: writing, waiting (tried again by the worker), done, expired, refused, newer, replaced, lost.
# answers.parent is the question the user saw, as an id of a comment. answers.failed is the first try that failed although Multica could be read.
# answers.told is when the chat got the receipt. answers.busy is when one of the plugin's copies began to write, null when it is through.
# answers.follows is the answer to the same matter that was being written when this one came.
# meta own:<chat_id> lists what the plugin itself said in the chat's newest answer. meta numbers:<chat_id> is {number: item key} of the last
# numbered list that it showed there.
# meta boards lists the slugs of the boards that the worker reads.
# recent.detail is a row of recent.py, one for each issue. meta pages is {page: [card, mark of the words on it]} of the data cards for the apps.
OPEN = ("new", "told", "listed", "sent", "restarted", "handed")


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path), timeout=10, isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def get(self, key, default=None):
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        self.db.execute("INSERT INTO meta VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value)))

    def rows(self, sql, *args):
        out = []
        for row in self.db.execute(sql, args):
            row = dict(row)
            for name in ("detail", "chat", "shown", "about"):
                if name in row:
                    row[name] = json.loads(row[name]) if row[name] else None
            out.append(row)
        return out

    def one(self, sql, *args):
        return next(iter(self.rows(sql, *args)), None)

    def open_items(self, ref=None):
        marks = ",".join("?" * len(OPEN))
        where, args = ("AND ref=?", (ref,)) if ref else ("", ())
        return self.rows(f"SELECT * FROM items WHERE state IN ({marks}) {where} ORDER BY since", *OPEN, *args)

    def save(self, table, **row):
        """Insert, or update the given columns of the row with the same first column."""
        row = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for k, v in row.items()}
        names, first = list(row), next(iter(row))
        sets = ",".join(f"{n}=excluded.{n}" for n in names[1:])
        self.db.execute(f"INSERT INTO {table}({','.join(names)}) VALUES({','.join('?' * len(names))}) "
                        f"ON CONFLICT({first}) DO UPDATE SET {sets}", list(row.values()))
