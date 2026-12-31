"""The Hermes boards through their public doors: the kanban tools for reading, the `hermes kanban` command for the rest."""
from contextlib import contextmanager, suppress
import hashlib
import json
import os
import re
import subprocess
import sys
import time

from . import text

BOARD, NAME = "talaria-focus", "Focus 等你處理"
HAND, HAND_NAME = "talaria-focus-hand", "Focus 交給代理"        # the cards that agents work on. The first board is not for them
OPEN = ("triage", "todo", "scheduled", "ready", "running", "review", "blocked")
OWNER = "你"        # no profile has this name, so the dispatcher never works on these cards
WORKING = ("running", "ready", "review", "todo")                # these go on without the user
AGAIN = 600         # boards, subscriptions and finished cards are read again this often
GONE = re.compile(r"not found|does not exist|is archived")         # how the kanban tools say that a card or a board is no longer there


def ours(slug):
    """A board that Focus made for itself. Nothing on it is news from the user's own work."""
    return slug == BOARD or slug.startswith(BOARD + "-")


class Refused(Exception):
    """Hermes did not do it. The text is its own first line."""


@contextmanager
def noted(faults):
    """What cannot be read is kept for the end, so that the rest is read all the same."""
    try:
        yield
    except (Refused, ValueError) as e:
        faults.append(e)


def hermes(*args, profile="default", timeout=60):
    """One `hermes` command of this same installation, the way Hermes starts itself."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("HERMES_KANBAN_", "HERMES_SESSION_", "HERMES_DELEGATED"))}
    try:
        p = subprocess.run([sys.executable, "-m", "hermes_cli.main", "-p", profile, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise Refused("hermes " + " ".join(args[:4]) + " took too long") from None
    if p.returncode:
        raise Refused((p.stderr.strip() or p.stdout.strip() or "exit %d" % p.returncode).splitlines()[-1][:200])
    return p.stdout


def kanban(*args, board=BOARD):
    return hermes("kanban", "--board", board, *args)


def rows(text):
    """The JSON part of a command's output."""
    start = min((n for n in (text.find("["), text.find("{")) if n >= 0), default=None)
    return json.loads(text[start:]) if start is not None else []


def enabled(profile):
    """This profile has the plugin, and it is switched on there."""
    return any(p["name"] == "talaria-focus" and p["status"] == "enabled" for p in rows(hermes("plugins", "list", "--user", "--json", profile=profile)))


class Boards:
    def __init__(self, tool, ledger, chat_of):
        self.tool, self.ledger, self.chat_of = tool, ledger, chat_of        # ctx.dispatch_tool; session id -> chat or None
        self.cards, self.lists, self.sessions, self.who = {}, [], {}, {}    # who: card -> the profile it is assigned to
        self.full = self.there = 0

    def ask(self, name, **args):
        out = json.loads(self.tool(name, args))
        if out.get("error"):
            raise Refused(str(out["error"])[:200])
        return out

    # Reading

    def read(self, now):
        """Bring `cards` up to date. What cannot be read raises after all the rest was read."""
        seen, left, faults = set(), [], []

        def look():
            for board in self.lists:
                with noted(left):
                    ids = [row["id"] for status in OPEN for row in self.ask("kanban_list", board=board, status=status, limit=200)["tasks"]]
                    seen.update(ids)
                    for one in ids:
                        with noted(left):
                            self.show(board, one)
        if not self.lists or now - self.full > AGAIN:
            with noted(faults):
                self.everything(now)
        look()
        if left:                                                    # a board may have been removed or archived in between
            left.clear()
            with noted(faults):
                self.everything(now)
            look()
        for card in list(self.cards.values()):                      # what left the open columns since the last pass
            if card["id"] not in seen and card["status"] in OPEN:
                with noted(faults):
                    self.show(card["board"], card["id"])
        if any(one not in self.sessions for one in self.cards):
            with noted(faults):
                self.everything(now)
        if left or faults:
            raise (left or faults)[0]

    def everything(self, now):
        """The slower part: which boards there are, who ordered each card, and finished or archived cards nobody has read yet."""
        self.lists = [b["slug"] for b in rows(hermes("kanban", "boards", "list", "--json")) if not b.get("archived") and b["slug"] != BOARD]
        self.ledger.set("boards", self.lists)                       # for the chat turns, which start no command
        faults = []
        for board in self.lists:
            with noted(faults):
                for row in rows(kanban("list", "--json", "--sort", "created-desc", "--archived", board=board)):
                    self.sessions[row["id"]], self.who[row["id"]] = row.get("session_id") or "", row.get("assignee")
                    if row["id"] not in self.cards:
                        with noted(faults):
                            self.show(board, row["id"])
                        time.sleep(0.005)
                chats = {}
                for sub in rows(kanban("notify-list", "--json", board=board)):
                    if sub["platform"] == "local" and "wake" in (sub["delivery_mode"] or ""):
                        chats.setdefault(sub["task_id"], []).append(dict(profile=sub["notifier_profile"] or "default", chat_id=sub["chat_id"], user_id=sub["user_id"]))
                for one, those in chats.items():
                    self.remember(one, those)
        for card in self.cards.values():
            self.sessions.setdefault(card["id"], "")
            card["chat"] = card["chat"] or self.route(card["id"])
        self.full = now
        if faults:
            raise faults[0]

    def show(self, board, one):
        try:
            got = self.ask("kanban_show", board=board, task_id=one)
        except Refused as e:
            if not GONE.search(str(e)):
                raise
            self.cards.pop(one, None)                                # deleted in between
            return None
        task, events = got["task"], []
        for n, e in enumerate(got["events"]):
            events.append(dict(id=f"{e['created_at']}.{e['kind']}", at=e["created_at"], kind=e["kind"], data=e["payload"] or {}))
        until = next((e["data"].get("scheduled_until") for e in reversed(events) if e["kind"] == "scheduled"), None)
        before = self.cards.get(one) or {}
        self.cards[one] = dict(
            id=one, board=board, hand=board == HAND, title=task["title"], body=task["body"] or "", status=task["status"], created=task["created_at"], result=task["result"] or "",
            chat=before.get("chat"), until=until if task["status"] == "scheduled" else None, events=events,
            runs=[dict(started=r["started_at"] or 0, ended=r["ended_at"], summary=r["summary"] or "") for r in got["runs"]],
            comments=[dict(at=c["created_at"], by=c["author"], text=c["body"]) for c in got["comments"]])
        return self.cards[one]

    def remember(self, one, chats):
        """The first chat known for a card stays: Hermes drops subscriptions of old cards. A card behind one of another
        chat has the subscription of that chat too, and often first. The chat that opened the card is the right one."""
        if not self.ledger.one("SELECT card FROM routes WHERE card=?", one):
            own = self.chat_of(self.sessions[one]) if len(chats) > 1 and self.sessions.get(one) else None
            same = [c for c in chats if own and (c["profile"], c["chat_id"]) == (own["profile"], own["chat_id"])]
            self.ledger.save("routes", card=one, chat=(same or chats)[0])

    def route(self, one):
        row = self.ledger.one("SELECT chat FROM routes WHERE card=?", one)
        if not row and self.sessions.get(one):
            chat = self.chat_of(self.sessions[one])
            if chat:
                self.remember(one, [chat])
                return chat
        return row and row["chat"]

    def others(self, card, chat, opened=None):
        """This chat has another card at work. A turn waits for this, so it goes by the tools and by what the worker has noted, and gives up after two seconds.
        `opened`: since when the chat has opened cards itself in this turn. The worker does not know those yet."""
        until = time.monotonic() + 2
        for slug in dict.fromkeys([card["board"], *(self.ledger.get("boards") or ())]):
            with suppress(Refused, ValueError):                     # one that cannot be read, or is gone since
                for status in () if ours(slug) else WORKING:
                    if time.monotonic() > until:
                        return False
                    for row in self.ask("kanban_list", board=slug, status=status, limit=200)["tasks"]:
                        known = self.ledger.one("SELECT chat FROM routes WHERE card=?", row["id"])
                        mine = (known["chat"]["profile"], known["chat"]["chat_id"]) == (chat["profile"], chat["chat_id"]) if known else opened and row["created_at"] >= int(opened)
                        if mine and row["id"] != card["id"]:
                            return True
        return False

    # Writing to the own board

    def ensure(self):
        if time.time() - self.there > AGAIN:
            if not any(b["slug"] == BOARD and not b.get("archived") for b in rows(hermes("kanban", "boards", "list", "--json"))):
                self.forget()
                hermes("kanban", "boards", "create", BOARD, "--name", NAME, "--description", "Talaria Focus")
            self.there = time.time()

    def forget(self):
        """The own board was taken away, and every card with it."""
        self.there = 0
        with self.ledger.write() as db:
            db.execute("UPDATE items SET card=NULL")
            db.execute("UPDATE notices SET old=TRIM(IFNULL(old,'')||' '||card), card=NULL WHERE card IS NOT NULL")
            self.ledger.set("sign", None)
            self.ledger.set("pages", None)

    def add(self, key, title, body):
        """A waiting card that wakes nobody. The same key gives the same card."""
        self.ensure()
        out = rows(kanban("create", title[:200], f"--body={body}", "--assignee", OWNER, "--initial-status", "blocked",
                          "--idempotency-key", key, "--created-by", BOARD, "--json"))
        return out["id"]

    def hand(self, key, title, body, chat):
        """A card that the agent of this chat's profile works on. No chat is subscribed to it, so its end wakes nobody. The same key gives the same card."""
        if HAND not in self.lists:
            hermes("kanban", "boards", "create", HAND, "--name", HAND_NAME, "--description", "Talaria Focus")
            self.lists.append(HAND)
        one = rows(kanban("create", title[:200], f"--body={body}", "--assignee", chat["profile"], "--idempotency-key", key, "--created-by", BOARD,
                          "--max-runtime", "30m", "--max-retries", "1", "--json", board=HAND))["id"]
        self.remember(one, [chat])
        return one

    def wake(self, one, chat, reason="", finished=""):
        """Exactly one wake of that chat: subscribe first, then the one event."""
        who = ["--user-id", chat["user_id"]] if chat.get("user_id") else []
        kanban("notify-subscribe", "--platform", "local", "--chat-id", chat["chat_id"], "--chat-type", "dm", "--notifier-profile", chat["profile"],
               "--delivery-mode", "notify+wake", *who, one)
        if finished:
            kanban("complete", one, f"--summary={finished[:500]}")
        else:
            kanban("block", one, reason[:500], "--kind", "needs_input")

    def open(self, chat):
        """After a restart Hermes delivers nothing to a profile until one of its chats is used. This command opens the chat,
        looks for lost turns and leaves. Without --yes it changes nothing."""
        try:
            hermes("sessions", "discard", chat["chat_id"], profile=chat["profile"], timeout=15)
        except Refused as e:
            return "confirmation" in str(e)                          # opened, and it holds a lost turn that only the user may drop
        return True

    def own(self, one, board=BOARD):
        """A card on the own board as Hermes shows it, or None when it is archived or gone."""
        try:
            got = self.ask("kanban_show", board=board, task_id=one)
        except Refused as e:
            if GONE.search(str(e)):
                return None
            raise
        return got if got["task"]["status"] != "archived" else None

    def rang(self, one):
        """The event that wakes the chat was already made. None when there is no such card."""
        got = self.own(one)
        return got and (got["task"]["status"] == "done" or any(e["kind"] == "blocked" and (e["payload"] or {}).get("kind") for e in got["events"]))

    def finish(self, one, summary):
        """Hermes refuses to finish or archive a card twice. That is no fault: a crash or the user may have come in between."""
        try:
            kanban("complete", one, f"--summary={summary[:500]}")
        except Refused:
            got = self.own(one)
            if got and got["task"]["status"] != "done":
                raise

    def rewrite(self, one, title, body):
        """Other words on a card. That rings nowhere."""
        kanban("edit", one, f"--title={title[:200]}", f"--body={body}")

    def publish(self, bodies):
        """The data cards that only the apps read. One that shows the same already costs no command, and one that was taken away is made anew."""
        shown, faults = set(), []
        if self.ledger.get("pages"):
            try:
                shown = {row["id"] for row in self.ask("kanban_list", board=BOARD, status="blocked", limit=200)["tasks"]}
            except Refused as e:
                if not GONE.search(str(e)):
                    raise
                self.there = 0
                self.ensure()
        for n, body in enumerate(bodies):
            with noted(faults):
                self.page(n, len(bodies), body, shown)
        if faults:
            raise faults[0]

    def page(self, n, count, body, shown):
        known, title = self.ledger.get("pages") or {}, text.data(n + 1, count)
        mark = hashlib.sha256((title + body).encode()).hexdigest()[:16]
        one, old = known.get(str(n)) or (None, "")
        if one and one not in shown:                                # archived, deleted or moved, or the list was too long
            got = self.own(one)
            if not got or got["task"]["status"] != "blocked":
                if got:
                    self.drop(one)
                one = None
        if one and old == mark:
            return
        if one:
            self.rewrite(one, title, body)
        else:
            one = self.add(f"focus:recent:{n}", title, body)
            got = self.own(one)
            if got and got["task"]["body"] != body:                 # the same key gave a card from before, and it shows older words
                self.rewrite(one, title, body)
        self.ledger.set("pages", (self.ledger.get("pages") or {}) | {str(n): [one, mark]})

    def mute(self, one, chat):
        """No more wakes from this card."""
        try:
            kanban("notify-unsubscribe", "--platform", "local", "--chat-id", chat["chat_id"], one)
        except Refused as e:
            if "took too long" in str(e):
                raise
            # It was never subscribed, or Hermes has cleaned up.

    def drop(self, one, chat=None, board=BOARD):
        """Take a card away without a sound."""
        if chat:
            self.mute(one, chat)
        try:
            kanban("archive", one, board=board)
        except Refused:
            if self.own(one, board):
                raise

    def own_cards(self):
        """id -> status and words of every card on the own board that is still visible. When the board itself is gone, so are they all."""
        try:
            return {row["id"]: row for row in rows(kanban("list", "--json"))}
        except Refused:
            if any(b["slug"] == BOARD and not b.get("archived") for b in rows(hermes("kanban", "boards", "list", "--json"))):
                raise
            self.forget()
            return {}
