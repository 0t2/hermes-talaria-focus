"""One Focus per loaded plugin copy: where its files are, what it may use, and the steps both the worker and a chat turn need."""
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import re
import time

from . import answers, board, chats, engine, ledger, rules, text
from .multica import Multica

log = logging.getLogger("talaria-focus")
MENTION = re.compile(r"mention://agent/([0-9a-fA-F-]{36})")
CODE = re.compile(r"(?s)```.*?```|~~~.*?~~~|`[^`\n]*`")          # Multica does not read mentions in there


def installed():
    """Since when this copy is there, or 0 when it was removed while it still runs."""
    try:
        return (Path(__file__).parent / "plugin.yaml").stat().st_ctime
    except FileNotFoundError:
        return 0


class Focus:
    def __init__(self, ctx):
        self.ctx, self.worker, self.source, self.born = ctx, None, None, time.time()
        # Every profile loads its own copy. The default one works for all, or the one whose gateway runs the board.
        self.main = (ctx.profile_name or "default") == "default"

    @property
    def folder(self):
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root()) / "plugin-data" / self.ctx.state.data_dir.name       # one place for every profile

    def stopped(self):
        """Being removed, or already removed. A mark that is older than this copy was left behind by one before it."""
        mark = self.folder / "stopping"
        return not installed() or mark.exists() and mark.stat().st_mtime >= installed()

    @contextmanager
    def ledger(self):
        if not installed():
            raise RuntimeError("Focus was removed")                 # a turn that began before must not leave a new ledger behind
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        led = ledger.Ledger(self.folder / "focus.db")
        try:
            yield led
        finally:
            led.close()

    def setting(self, name, default):
        """The default profile decides for all. Its worker leaves the values where the other copies can read them."""
        with self.ledger() as led:
            return (led.get("settings") or {}).get(name, default)

    @property
    def on(self):
        """The user's own switch. Off: nothing is told, written back or continued."""
        return bool(self.ctx.get_config("active", True) if self.main else self.setting("active", True))

    def stewards(self):
        """{profile: whether its chat hears what became of it} for the profiles whose agent gets a matter before the user does."""
        said = self.ctx.get_config("stewards", "") if self.main else self.setting("stewards", "")
        parts = [one.partition(":") for one in str(said or "").replace("，", ",").replace("：", ":").split(",")]
        return {name.strip(): how.strip().lower() != "quiet" for name, _, how in parts if name.strip()}

    def engine(self, led):
        me = self.multica().me() if self.multica().ready() else dict(id="", name="")
        return engine.Engine(led, me, self.setting("auto_restart", True))

    def boards(self, led):
        return board.Boards(self.ctx.dispatch_tool, led, chats.find)

    def multica(self):
        want = (self.setting("multica_path", ""), self.setting("multica_profile", ""))
        if not self.source or self.source[0] != want:
            self.source = (want, Multica(path=want[0], profile=want[1]))
        return self.source[1]

    def tick(self, **_):
        self.main = True
        self.start()

    def start(self):
        """Called from hooks. Only the gateway keeps a worker, and only one on this machine."""
        from .worker import Worker, claim
        if not self.main or self.worker and self.worker.is_alive() or self.stopped():
            return
        from gateway.status import get_running_pid
        if get_running_pid(cleanup_stale=False) != os.getpid():
            return
        lock = claim(self.folder)
        if lock is not None:
            (self.folder / "stopping").unlink(missing_ok=True)      # left by a removal before this copy. The other profiles may have older copies
            self.worker = Worker(self, lock)
            self.worker.start()

    def unload(self):
        if self.worker:
            self.worker.halt.set()
            self.worker.join(timeout=5)

    # Steps shared by the worker and the turns

    def native(self, led, card, asked, chat):
        """A question on a Hermes card, told in the turn Hermes itself opened for it."""
        work = engine.Engine(led, dict(id="", name=""))
        work.follow(card["id"], card, asked, time.time())
        item = next(i for i in led.open_items(card["id"]))
        said = self.saying(led, chat, [dict(item, detail=asked, body=self.words(card, asked))])
        return led.one("SELECT * FROM items WHERE key=?", item["key"]), said

    def saying(self, led, chat, items):
        """The words for matters that a turn of Hermes' own tells. They are noted like a notice that has just woken the chat,
        so that the worker says them once more when Hermes dies before the answer is stored."""
        now, said = time.time(), text.notice([(i, i["body"]) for i in items])
        with led.write() as db:
            one = db.execute("INSERT INTO notices(text,made,rung,woken,state) VALUES(?,?,?,?,'sent')", (said, now, now, now)).lastrowid
            led.save("notices", id=one, chat=answers.chat_key(chat), about=[i["key"] for i in items])
            for item in items:
                led.save("items", key=item["key"], state="told", notice=one, chat=answers.chat_key(chat), how="card", body=item["body"], shown=text.seen(item["detail"]))
        return said

    def words(self, record, found):
        """The original words behind a finding, with where to look."""
        return self.card_words(record, found) if "card" in found else self.issue_words(record, found)

    def card_words(self, card, asked):
        return text.section(dict(kind=asked["kind"], detail=asked, code=card["id"], title=card["title"]), time.time(), rules.card_says(card, asked))

    def issue_words(self, issue, found):
        rows = {c["id"]: c for c in issue["comments"]}
        said = rows.get(found.get("comment") or "")
        if not said and found["kind"] in ("done", "parked"):
            said = next((c for c in reversed(issue["comments"]) if c["who"] == "agent" and c["text"].strip()), None)
        body = said["text"] if said else ""
        if found["kind"] in ("done", "stopped", "parked"):
            body = rules.opening(body) if body else ""
        if found["kind"] == "stopped" and found["cause"] not in rules.LIMITS:        # what started that run is not why it failed
            body = ""
        link = issue["url"] + ("#comment-" + said["id"] if said and issue["url"] else "")
        return text.section(dict(kind=found["kind"], detail=found, code=issue["code"], title=issue["title"]), time.time(), body, link, found.get("why", ""))

    def heir(self, issue, found, asked=False):
        """Who should go on: ([agent ids], "") or ([], why nobody can). When the user asked for it, a used-up quota is simply tried again."""
        source = self.multica()
        people, machines = source.agents(fresh=True), source.machines(fresh=True)
        if found["cause"] in rules.LIMITS:
            said = next((c for c in issue["comments"] if c["id"] == found["comment"]), None)
            passed = {h["to"] for h in issue["handoffs"] if h["comment"] == found["comment"] and h["kind"] == "member"}
            passed |= {r["agent"] for r in issue["runs"] if found["comment"] in r["trigger"]}                     # started all the same
            leader = found["hand"]["to"]
            want = [a for a in dict.fromkeys(MENTION.findall(CODE.sub("", said["text"]))) if a not in passed | {said["by"], leader}] if said else []
            want = want or [leader]
        else:
            want = [found["run"]["agent"]]
        for one in want:
            who = people.get(one)
            if not who or who["archived"]:
                return [], "gone"
            if not asked and source.spent(who["runtime"]):
                return [], "quota"
            if not machines.get(who["runtime"], {}).get("online"):
                return [], "offline"
        return want, ""

    def carry_on(self, led, item, issue, found, key, asked=False):
        """Ask the stopped agent to go on, once. {"ok", "said", "comment", "run"}"""
        source = self.multica()
        want, why = self.heir(issue, found, asked)
        if why:
            return dict(ok=False, why=why, said=text.stuck(item, why))
        people = source.agents()
        said = " ".join(f"[@{re.sub('[][]', '', people[a]['name'])}](mention://agent/{a})" for a in want) + " " + rules.GO_ON
        led.save("restarts", key=item["key"], ref=item["ref"], at=time.time(), text=said, parent=found["comment"], comment=None, run=None, state="posting", token=key)
        sent = source.comment(item["ref"], said, found["comment"] or None, key)
        led.save("restarts", key=item["key"], comment=sent["id"], state="posted")
        run = answers.started(source, item["ref"], sent["id"])
        if run:
            led.save("restarts", key=item["key"], run=run["run"], state="done")
        who = "、".join(people[a]["name"] for a in want)
        return dict(ok=True, comment=sent["id"], run=run and run["run"], said=text.resumed(item, who, run))
