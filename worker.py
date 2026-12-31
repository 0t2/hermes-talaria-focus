"""The one loop. Reads Multica and the boards once a minute and carries out what the engine decided."""
from contextlib import suppress
import fcntl
import json
import logging
import os
import threading
import time

from . import answers, board, chats, engine, links, recent, rules, text
from .multica import Down, Missing
from .turns import anew, told

log = logging.getLogger("talaria-focus")
PASS = 60
KEEP = 86400        # a finished piece of work stays on the board for a day
GIVE_UP = 3600      # a write that Multica keeps refusing while it can be read
PATIENT = 600       # a chat that is never quiet, or a profile that cannot be read, is waited for this long
LATE = 180          # by then a run should have started
BEGIN = 600         # by then an agent should be at work on its card
HANDS = 5           # an agent gets the same issue this often in 24 hours
FAILED = ("gave_up", "crashed", "timed_out")


def claim(folder):
    """The right to be the only worker on this machine, or None. The system gives it back when the process dies."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(folder / "worker.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fd
    except BlockingIOError:
        os.close(fd)
        return None


def on_card(item):
    return item["code"].startswith("t_")


def past(note):
    """Every card that ever woke the chat for this message."""
    return " ".join(c for c in (note["old"], note["card"]) if c)


class Worker(threading.Thread):
    def __init__(self, focus, lock):
        super().__init__(name="talaria-focus", daemon=True)
        self.focus, self.lock, self.halt, self.fault = focus, lock, threading.Event(), None
        self.todo, self.fresh = set(), True             # issues that moved and were not looked at yet; nothing was read by this worker yet
        self.ways, self.helped = {}, set()              # profile -> when to try again to reach its chats; notices that were helped along
        self.facts, self.held, self.ran = {}, {}, {}    # what is known of profiles; chat -> since when a message waits for it, when a turn last ran
        self.asked, self.next = set(), 0                # chats that a message waits for in this pass, and when the first of them is quiet
        self.boot = self.back = self.swept = 0          # start of this worker; since when Multica can be read; the last look for what is gone
        self.linked = 0                                 # the reading of the boards that the origins of the issues were last looked up in
        self.source = self.engine = None
        self.reachable = False

    def run(self):
        try:
            with self.focus.ledger() as led:
                self.led, self.boot = led, time.time()
                led.set("begun", self.boot)
                if led.get("since") is None:
                    led.set("since", self.boot)         # what already waited then is listed, not announced
                self.boards = self.focus.boards(led)
                wait = 1
                while not self.rest(wait):
                    began, self.fault = time.time(), None
                    self.alone("pass", self.step, began)
                    if not self.fault:
                        self.alone("pass", led.set, "error", None)
                    wait = self.alone("pause", self.pause, began) or PASS
        finally:
            os.close(self.lock)

    def alone(self, what, do, *args):
        """Do one thing. When it fails that is noted, and nothing else is held up."""
        try:
            return do(*args)
        except Down as e:
            log.warning("talaria-focus: %s waits: %s", what, e)
        except Exception as e:
            log.exception("talaria-focus: %s failed", what)
            self.fault = dict(at=time.time(), what=f"{what}: {type(e).__name__}: {e}"[:200])
            with suppress(Exception):
                self.led.set("error", self.fault)

    def rest(self, wait):
        """Sleep, but notice a removal or the user's switch within seconds. True when it is time to go."""
        until = time.monotonic() + wait
        while not self.halt.wait(min(3, max(0, until - time.monotonic()))) and not self.focus.stopped():
            if time.monotonic() >= until or self.flipped():
                return False
        return True

    def flipped(self):
        try:
            return self.focus.on == bool(self.led.get("off"))
        except Exception:                               # the next pass says what is wrong
            return False

    def switch(self, now):
        """The user's own switch. What happens while it is off is only listed when it is on again."""
        led, card, off = self.led, self.led.get("sign"), self.led.get("off")
        if self.focus.on:
            if off:
                if card:
                    self.boards.drop(card)
                    led.set("sign", None)
                led.set("since", now)
                led.set("off", None)
            return True
        self.reachable = False
        if not off:
            led.set("off", now)
        if not card and any(i["state"] in engine.KNOWN for i in led.open_items()):
            led.set("sign", self.boards.add(f"focus:off:{int(off or now)}", text.off(off or now, now), text.SWITCH))
        return False

    def pause(self, began):
        """Until the next minute, or until something has lasted long enough or a chat is quiet."""
        if self.led.get("off"):
            return PASS
        now, fresh = time.time(), [i["since"] if i["state"] == "new" else i["detail"]["at"] for i in self.led.open_items()
                                   if i["state"] == "new" or i["state"] in engine.KNOWN and self.work().unseen(i)]
        then = min([began + PASS, self.next, *(at + wait for at in fresh for wait in (rules.HOLD, rules.PATIENCE) if at + wait > now)])
        return min(PASS, max(1, then - now))

    def step(self, now):
        ctx, led = self.focus.ctx, self.led
        led.set("settings", {k: ctx.get_config(k, d) for k, d in dict(active=True, auto_restart=True, stewards="", multica_path="", multica_profile="").items()})
        if not self.switch(now):
            return led.set("pass", time.time())
        self.source, before, self.reachable = self.focus.multica(), self.reachable, False
        self.asked, self.next = set(), now + PASS
        self.alone("boards", self.boards.read, now)
        cards = sorted(self.boards.cards.values(), key=lambda c: -c["created"])
        for card in cards:
            self.alone(card["id"], self.follow, card["id"], card, now)
        self.alone("chats", self.reach, [c["chat"] for c in cards if c["chat"]], now)
        if self.source.ready():
            self.alone("Multica", self.read, now)
            self.back = self.back if before else now
        if self.boards.full != self.swept and (self.reachable or not self.source.ready()):
            self.swept = self.boards.full
            for item in led.open_items():                   # what is gone altogether was not among what was read
                known = self.boards.cards if on_card(item) else self.source.issues if self.reachable else item["ref"]
                if item["ref"] not in known and not self.alone(item["code"], self.waits, item):
                    self.alone(item["code"], self.renew, item, now)
        if self.boards.full:
            self.alone("cards for agents", self.handed, now)
        self.alone("matters", self.act, now)
        self.alone("messages", self.settle, time.time())
        self.alone("own board", self.tidy, time.time())
        self.alone("sign", self.sign, time.time())
        if self.reachable and self.boards.full:         # without the cards nobody knows who ordered what
            self.alone("recent", self.recent, now)
        self.held = {k: at for k, at in self.held.items() if k in self.asked}
        led.set("pass", time.time())

    def read(self, now):
        self.engine = self.focus.engine(self.led)
        self.todo |= self.source.read(now, self.led.get("read"))
        issues = self.source.issues
        if self.fresh:                      # the last worker may have died before it looked at them. A closed one without a mover was only listed.
            self.todo |= {i for i, r in issues.items() if r["status"] not in rules.CLOSED or r["mover"]}
            self.fresh = False
        # Silence changes nothing on an issue, so no reading ever brings it up. Every order from a chat is looked at in each pass.
        self.todo |= {i for i, r in issues.items() if r.get("home") and r["status"] not in rules.CLOSED}
        for one in list(self.todo):
            self.alone(one, self.look, one, now)
        for one in self.source.gone:
            self.alone(one, self.follow, one, None, now)
        self.led.set("read", now)
        self.reachable = True

    def look(self, one, now):
        if one in self.source.issues:
            self.follow(one, self.source.issues[one], now)
        self.todo.discard(one)

    def reach(self, wanted, now=float("inf")):
        """Once per start: make sure Hermes can wake the chats of these profiles. A chat may be gone, so two are tried."""
        for name in {c["profile"] for c in wanted}:
            if self.ways.get(name, 0) is not None and now >= self.ways.get(name, 0):
                tried = list({c["chat_id"]: c for c in wanted if c["profile"] == name}.values())[:2]
                self.ways[name] = None if any(self.boards.open(c) for c in tried) else time.time() + 600

    def work(self):
        return self.engine or engine.Engine(self.led, dict(id="", name=""), False)

    def renew(self, item, now):
        """Read the matter once more."""
        record = self.boards.show(item["detail"]["board"], item["ref"]) if on_card(item) else self.source.reread(item["ref"], now)
        self.follow(item["ref"], record, now)
        return record

    def follow(self, ref, record, now):
        work = self.work()
        found = record and (rules.judge_card(record, now) if "board" in record else rules.judge(record, now, self.source.me()) or rules.silent(record, self.source.issues, now, self.source.me()))
        work.follow(ref, record, found, now)
        for item in self.led.open_items(ref) if found else ():
            words = self.words(record, item)
            if item["state"] in ("new", "listed") and item["body"] != words:
                self.mark(item, body=words)

    def mark(self, item, **changes):
        """Unless the user's answer has closed it in the meantime."""
        with self.led.write():
            if self.led.one("SELECT key FROM items WHERE key=? AND state<>'closed'", item["key"]):
                self.led.save("items", key=item["key"], **changes)

    def listed(self):
        """Every issue that Multica shows, also one whose history cannot be read just now."""
        return self.source.unread | self.source.issues

    def waits(self, item):
        """Finished, while others of its batch are not. They are noted, because closed issues are only listed for a day."""
        others = [] if on_card(item) else self.work().waits(item, self.listed())
        if others and "batch" not in item["detail"]:
            self.mark(item, detail=dict(item["detail"], batch=others))
        return bool(others)

    def words(self, record, item):
        alike = item["kind"] == "done" and self.work().alike(item, self.listed() | {record["id"]: record})
        return (text.BATCH + "\n\n" if alike else "") + self.focus.words(record, item["detail"])

    # Acting on what has lasted

    def act(self, now):
        if not self.boards.full:                        # without the cards nobody knows which chat a matter belongs to
            return
        due, groups = [i for i in self.work().due(now) if (self.reachable or on_card(i)) and not self.alone(i["code"], self.waits, i)], {}
        if due:
            self.alone("boards", self.boards.everything, now)       # links depend on cards that opened and closed meanwhile
        issues = self.source.issues if self.reachable else {}
        due += [i for i in self.work().unlinked(now) if on_card(i) or i["ref"] in issues and (self.alone(i["code"], self.weigh, i, issues[i["ref"]], now) or (0, None))[1]]
        ready = [i["key"] for i in due if self.alone(i["code"], self.choose, i, now) == "say"]
        for item in self.led.open_items():
            if item["key"] in ready:
                groups.setdefault(links.key(item["chat"]), []).append(item)
        for items in groups.values():
            self.alone(text.names(items), self.say, items)

    def weigh(self, item, issue, now):
        return self.work().decide(item, issue, self.listed(), list(self.boards.cards.values()), now)

    def choose(self, item, now):
        """Read the matter once more, then settle it here, give it to an agent or return "say"."""
        led, card = self.led, on_card(item)
        record = self.renew(item, now)
        item = led.one("SELECT * FROM items WHERE key=? AND state IN ('new','listed','sent','told')", item["key"])
        if not item or now < item["detail"].get("wait", 0):
            return ""
        newer = self.work().unseen(item)                # a newer question behind one that is known is a matter of its own
        again = item["state"] in ("sent", "told") or item["state"] == "listed" and newer
        if again and (not newer or now < item["detail"]["at"] + rules.HOLD):
            return ""
        if led.one("SELECT key FROM restarts WHERE key=? AND state IN ('posting','posted')", item["key"]):
            self.mark(item, state="restarted")                              # check_restart brings it to an end
            return ""
        item = dict(item, since=item["detail"]["at"], kind=item["detail"]["kind"]) if again else item
        if card:
            open_codes = [i["code"] for i in self.source.issues.values() if i["status"] not in rules.CLOSED or now - i["since"] < 1800]
            what, chat, how = self.work().decide_card(item, record, open_codes, now)
        else:
            what, chat, how = self.weigh(item, record, now)
        if again and not chat and item["chat"]:
            what, chat = "say", item["chat"]
        if what == "wait":
            return ""
        done = item["kind"] == "done"
        hears = self.listens(chat) if what in ("say", "told", "restart") and chat else True
        if not hears:
            chat, what, how = None, "restart" if what == "restart" else "list", "unsure" if hears is None else how
        if what == "told" and item["detail"].get("needs", "") in ("", "needs_input") or item["kind"] == "look" and not chat:
            place = self.told(item, chat, record, now)
            if place:
                what, chat = "drop" if done else "told", place
            elif item["since"] < led.get("since", 0):
                what = "told" if card else "drop" if done else "list"
            elif place is None:
                what = "say" if chat else "list"
            else:
                return ""
        if what == "say" and told(chat, item, self.words(record, item), anew(item) or item["detail"].get("at") or item["since"]):
            what = "drop" if done else "told"                               # the assistant has said it in there, so nobody has to be called
        if what == "restart":
            what, item = self.restart(item, record, chat), led.one("SELECT * FROM items WHERE key=?", item["key"])       # by now with the reason
        if what == "say" and not card:
            what = self.first(item, chat, now)
        if what == "hand":
            self.hand(item, self.words(record, item), chat, how)
            return what
        if what == "wait":
            if not again:
                self.mark(item, state="new", chat=answers.chat_key(chat), how=how)
            return ""
        if what == "drop":
            self.work().close(item, now, "not news")
            return what
        more = dict(chat=chat and answers.chat_key(chat), how=how)          # in one step with the state, or a crash in between would hide it
        if again:
            more.update(kind=item["kind"], body=self.words(record, item))
        if not again or what != "say":
            more.update(state=dict(say="new", list="listed").get(what, what))
            if again or what in ("told", "list"):
                more.update(shown=text.seen(item["detail"]))
        self.mark(item, **more)
        return what

    # Agents that get a matter before the user does

    def first(self, item, chat, now):
        """Who gets what is to be said: the user ("say") or first the agent of this profile ("hand"). It waits while the agent has a card about the same issue."""
        reports = self.focus.stewards().get(chat["profile"])
        if reports is None:
            return "say"
        if self.led.one("SELECT card FROM hands WHERE ref=? AND state='open'", item["ref"]):
            return "wait"
        if reports and item["kind"] == "done":                              # the end is what the user wants to hear, and nothing is left to settle
            return "say"
        often = self.led.one("SELECT COUNT(*) AS n FROM hands WHERE ref=? AND at>?", item["ref"], now - engine.DAY)["n"]
        return "say" if item["detail"].get("back") or often >= HANDS else "hand"

    def hand(self, item, words, chat, how):
        """Open the agent's card, and note it in one step with the state of the matter. After a crash in between, the same key gives the same card."""
        led, chat = self.led, answers.chat_key(chat)
        before = led.one("SELECT COUNT(*) AS n FROM hands WHERE item=?", item["key"])["n"]
        one = self.boards.hand(f"focus:hand:{item['key']}" + (f":{before}" if before else ""), *text.handover(item, words), chat)
        with led.write():
            led.save("hands", card=one, item=item["key"], ref=item["ref"], at=time.time(), shown=text.seen(item["detail"]), state="open")
            if led.one("SELECT key FROM items WHERE key=? AND state<>'closed'", item["key"]):
                led.save("items", key=item["key"], state="handed", kind=item["kind"], body=words, chat=chat, how=how, notice=None)

    def handed(self, now):
        """What became of the matters that agents got."""
        led = self.led
        for row in led.rows("SELECT * FROM hands WHERE state='open'"):
            self.alone("card " + row["card"], self.check_hand, row, now)
        for item in led.open_items():
            if item["state"] == "handed" and not led.one("SELECT card FROM hands WHERE item=? AND state='open'", item["key"]) \
                    and not led.one("SELECT item FROM answers WHERE item=? AND state IN ('waiting','writing')", item["key"]):
                self.mark(item, state="new", since=now)                     # it was over, and so is its card. Now it is true again

    def check_hand(self, row, now):
        """Whether the agent's card has ended, and what that means for the matter and for the user."""
        led, one, card = self.led, row["card"], self.boards.show(board.HAND, row["card"])
        state, asks = card["status"] if card else "archived", card and rules.judge_card(card, now)
        state = "done" if state == "archived" and card and any(e["kind"] == "completed" for e in card["events"]) else state      # tidied away since
        idle = state in ("todo", "ready", "review") and not any(r["started"] and not r["ended"] for r in card["runs"])
        stopped = state in ("blocked", "triage")
        # Hermes would soon rewrite a card that asks for the second time, and start the agent on it again and again.
        second = rules.asked_again(card) if card else None
        if second is None and stopped and asks and led.one(                 # Hermes shows only the newest events, so the first question may not be among them
                "SELECT a.item FROM answers a JOIN items i ON i.key=a.item WHERE i.ref=? AND i.key<>? AND a.comment IS NOT NULL", one, f"ask:{one}:{asks['source']}"):
            second = asks["reason"]
        again = second is not None
        failed = state == "archived" or state != "done" and (again or any(e["kind"] in FAILED for e in card["events"])) \
            or idle and self.waited(row, card, now) > BEGIN or stopped and (not asks or asks.get("needs") not in ("", "needs_input"))
        if again and state not in ("done", "archived"):
            self.boards.drop(one, board=board.HAND)                         # at once, also when nobody can be told yet
        item, resumed = led.one("SELECT * FROM items WHERE key=?", row["item"]), False
        returned = state == "done" and item["kind"] in ("look", "stopped")
        if returned or item["state"] == "handed" and (state == "done" or failed):
            if not self.reachable:
                return
            issue = self.renew(item, now)                                   # the agent may have moved the issue since this pass has read it
            item = led.one("SELECT * FROM items WHERE key=?", row["item"])
            # Sent back to work, it is no news. Work that still stands still was not sent anywhere.
            resumed = returned and item["state"] != "handed" and bool(issue) and issue["status"] not in rules.CLOSED + rules.HELD
        held, end, more, then, words = item["state"] == "handed", "", {}, {}, ""
        if stopped and not failed and led.one("SELECT key FROM items WHERE key=? AND state='closed' AND why='taken off the board'", f"ask:{one}:{asks['source']}"):
            end = "over"                                                    # the user is through with it
            then = dict(state="closed", was="handed", closed=now, why="taken off the board", shown=row["shown"])
        elif state == "done":
            end, more = "report" if self.tells(one, card, resumed) else "done", dict(said=rules.outcome(card))
            if item["kind"] not in engine.WAITING:
                then = dict(state="closed", was="handed", closed=now, why="steward")
            elif self.work().unseen(dict(item, shown=row["shown"])):        # the card was not about what is asked by now
                then = dict(state="new", kind=item["detail"]["kind"], since=item["detail"]["at"])
            elif held and (words := self.passed(item, row)):                # the user has answered, only not on the issue
                end, then = "done", dict(detail=dict(item["detail"], back=now, left=more["said"]))
            elif held:                                                      # nobody has answered, whatever the agent wrote on its card
                end, then = "back", dict(state="new", detail=dict(item["detail"], back=now, left=more["said"]))
        elif failed and held:
            asked = dict(second=second) if again else {}
            end, then = "back", dict(state="new", detail=dict(item["detail"], back=now, **asked))
        elif failed and card and card["runs"] and (state != "archived" or again):      # it had begun, so the issue may be left half done
            end, more = "broke", dict(said=second or rules.last_words(card))
        elif failed or not held and idle and not card["runs"]:
            end = "over"
        if not end:
            return
        away = [one] if state not in ("done", "archived") else []
        for card in away if end != "broke" else ():                         # first, as a card that cannot be taken away is tried again
            self.boards.drop(card, board=board.HAND)
        with led.write():
            led.save("hands", card=one, state=end, **more)
            if then and led.one("SELECT key FROM items WHERE key=? AND state='handed'", item["key"]):
                led.save("items", key=item["key"], **then)
                if words:                                                   # from here on it is an answer like any other, and the next step writes it
                    led.save("answers", submission="hand:" + one, item=item["key"], words=words, at=now, chat=item["chat"], parent=row["shown"]["comment"], state="waiting")
        for card in away if end == "broke" else ():                         # last, as nobody could tell by an archived card what happened
            self.boards.drop(card, board=board.HAND)

    def passed(self, item, row):
        """What the user told the agent on its card, for the issue, with the question behind it. "" when there is nothing."""
        said = self.led.one("SELECT a.words, i.detail FROM answers a JOIN items i ON i.key=a.item WHERE i.ref=? AND a.state='done' AND a.comment IS NOT NULL "
                            "ORDER BY a.rowid DESC", row["card"])
        return text.passed(said["words"], said["detail"].get("reason") or "") if said and (row["shown"] or {}).get("comment") else ""

    def waited(self, row, card, now):
        """For how long the agent could have begun on this card. It may work on one card at a time, so the time with another one does not count."""
        who = self.boards.route(row["card"])["profile"]
        others = [c for c in self.boards.cards.values() if c["id"] != row["card"] and self.boards.who.get(c["id"]) == who]
        if any(c["status"] == "running" for c in others):
            return 0
        return now - max(row["at"], self.boot, *(e["at"] for e in card["events"] if e["kind"] in rules.MOVED), *(r["ended"] or 0 for c in others for r in c["runs"]))

    def tells(self, one, card, resumed):
        """The chat hears of this finished card: its profile reports and the work was not only `resumed`, or the user has answered a question on it.
        What ended while Focus was off is not reported."""
        ended = max((e["at"] for e in card["events"] if e["kind"] == "completed"), default=card["events"][-1]["at"])
        asked = any(e["kind"] == "unblocked" for e in card["events"]) or self.led.one(
            "SELECT a.item FROM answers a JOIN items i ON i.key=a.item WHERE i.ref=? AND a.comment IS NOT NULL", one)
        return ended >= self.led.get("since", 0) and bool(asked or not resumed and self.focus.stewards().get(self.boards.route(one)["profile"], True))

    def reports(self):
        """What agents have finished, or have broken off, told in the chats that ordered the work. Until a chat is quiet it is collected."""
        groups = {}
        for row in self.led.rows("SELECT * FROM hands WHERE state IN ('report','broke') ORDER BY at"):
            chat = self.boards.route(row["card"])
            groups.setdefault(links.key(chat), (chat, []))[1].append(row)
        for chat, rows in groups.values():
            self.alone("report", self.report, chat, rows)

    def report(self, chat, rows):
        led, hears = self.led, self.listens(chat)

        def through():
            for row in rows:
                led.save("hands", card=row["card"], state="done")
        if hears and self.quiet(chat):
            parts = [(chat["profile"], led.one("SELECT * FROM items WHERE key=?", row["item"]), row["said"], row["state"] == "report") for row in rows]
            self.post(self.send(chat, text.news(text.handled(parts)), then=through))
        elif hears is False:
            through()

    def told(self, item, chat, record, now):
        """The chat in which an answer has already told the user this. None: there is none. "": Hermes' own message may still be on its way."""
        done, own, cards = item["kind"] == "done", links.key(chat), self.boards.cards.values()
        places = {own: 0} if own and not done else {}
        if done or item["kind"] == "look":
            places |= links.spoken(cards, item["code"], item["since"] - 60, item["since"] + rules.HOLD, now)
        body, early, coming = self.words(record, item), now - item["since"] < rules.PATIENCE, False
        for key, at in places.items():
            place = dict(profile=key[0], chat_id=key[1])
            if done and self.busy(place) and (early or key == own):
                coming = True                           # the report about the card is not there yet
                continue
            with suppress(Exception):                   # a chat that cannot be read told nobody
                if links.reports(chats.answers(place, at), item["code"]) if done else told(place, item, body, anew(item) or item["since"] - 60):
                    return place
        return "" if coming or chat and (self.busy(chat) or early and links.speaking(cards, item["code"], now)) else None

    def fact(self, key, ask, keep=0):
        """Something about a profile or a chat. Until it can be found out the matter waits, and after ten minutes the answer is None."""
        now, (at, known, bad) = time.time(), self.facts.get(key, (0, None, None))
        if now - at > (50 if bad else keep):
            try:
                known, bad = ask(), None
            except Exception as e:
                known, bad = f"{type(e).__name__}: {e}", bad if bad and now - at < 3 * PASS else now      # an old fault has nothing to do with it
            self.facts[key] = now, known, bad
        if bad and now - bad < PATIENT:
            raise board.Refused(f"nothing known about {key}: {known}")
        return None if bad else known

    def listens(self, chat):
        """The chat still exists and its profile has this plugin; without it a wake would reach an agent instead of the user. None: nobody knows."""
        return (chat["profile"] in chats.profiles() and self.fact(chat["profile"], lambda: board.enabled(chat["profile"]), 600)
                and self.fact(links.key(chat), lambda: chats.rows(chat, 1) is not None))

    def restart(self, item, issue, chat):
        """Let the stopped agent go on. What cannot go on is told, with the reason."""
        try:
            done = self.focus.carry_on(self.led, item, issue, item["detail"], "focus-continue:" + item["detail"]["source"])
        except Exception as e:
            if not self.led.one("SELECT key FROM restarts WHERE key=?", item["key"]):
                raise
            log.warning("talaria-focus: restart of %s is not written yet: %s", item["code"], e)
            return "restarted"
        if done["ok"]:
            return "restarted"
        self.unable(item, issue, done["why"])
        return "say" if chat else "list"

    def unable(self, item, issue, why):
        found = dict(item["detail"], why=text.WHY[why])
        self.mark(item, state="new", detail=found, body=self.focus.words(issue, found))

    # Saying it. The phone app drops a second message in one chat within a minute.

    def busy(self, chat):
        """A turn runs there. None survives a restart of the gateway."""
        at, now = self.led.get("turn:" + chat["chat_id"]) or 0, time.time()
        if at > self.focus.born and now - at < engine.DAY:
            self.ran[links.key(chat)] = now
            return True
        return False

    def quiet(self, chat):
        """This chat may be woken now. A chat that is always busy is waited for only so long: Hermes keeps the wake until the turn ends."""
        now, key, one = time.time(), links.key(chat), self.led.one
        self.asked.add(key)
        ours, held = one("SELECT MAX(rung) AS at FROM notices WHERE chat=? AND rung<=?", self.where(chat), now)["at"] or 0, self.held.setdefault(key, now)
        if not self.busy(chat):                         # what waited in there comes first
            free = max(ours, chats.last(chat, now), self.ran.get(key, 0)) + engine.GAP
        elif one("SELECT id FROM notices WHERE chat=? AND rung>? AND woken IS NULL AND state='sent'", self.where(chat), self.boot):
            free = now + PASS                           # one wake waits behind that turn already, and a second would come in the same moment
        else:
            free = max(ours + engine.GAP, held + PATIENT)
        if free <= now:
            del self.held[key]
            return True
        self.next = min(self.next, free)
        return False

    def where(self, chat):
        return json.dumps(answers.chat_key(chat), ensure_ascii=False)

    def say(self, items):
        """One message for these matters. One that still waits behind a running turn takes them along."""
        led, chat, keys = self.led, items[0]["chat"], [i["key"] for i in items]
        note = self.busy(chat) and led.one(
            "SELECT * FROM notices WHERE chat=? AND about IS NOT NULL AND state='sent' AND woken IS NULL ORDER BY id DESC", self.where(chat))
        if not note and not self.quiet(chat):
            return
        items = [self.anew(i, note) for i in self.left(note) if i["key"] not in keys] + [self.freed(i, note) for i in items] if note else items
        one = self.send(chat, text.notice([(i, i["body"]) for i in items]), items, note=note)
        for item in items:
            if item["card"] and not (note and item["card"] == note["card"]):    # it shows older words, so there will be a new one
                self.boards.drop(item["card"], item["chat"])
        if not note:
            self.post(one)

    def anew(self, item, note):
        """A matter in a message that nobody has heard yet, with what is asked there by now."""
        record = (self.boards.cards if on_card(item) else self.source.issues).get(item["ref"])
        return dict(self.freed(item, note), body=self.words(record, item)) if record and self.work().unseen(item) else item

    def freed(self, item, note):
        """Its card may be the one of that message, which the user has taken off the board by now. What is asked since then gets another."""
        got = self.boards.own(item["card"]) if item["card"] and item["card"] == note["card"] else dict(task=dict(status=""))
        if got and got["task"]["status"] in ("", "done" if item["kind"] == "done" else "blocked"):
            return item
        if got:
            self.boards.drop(item["card"], item["chat"])
        return dict(item, card=None)

    def send(self, chat, words, items=(), then=lambda: None, note=None):
        """Write a message down, and in the same step whatever must not be forgotten about it. It rings later."""
        led, about = self.led, json.dumps([i["key"] for i in items]) if items else None
        with led.write() as db:
            if note:
                one = note["id"]
                led.save("notices", id=one, text=words, about=about)
                db.execute("UPDATE items SET notice=NULL WHERE notice=? AND state='closed'", (one,))       # it will not tell these
            else:
                one = db.execute("INSERT INTO notices(chat,about,text,made,state) VALUES(?,?,?,?,'sending')", (self.where(chat), about, words, time.time())).lastrowid
            for item in items:
                led.save("items", key=item["key"], notice=one, state="sent", body=item["body"], shown=text.seen(item["detail"]),
                         card=item["card"] if note and item["card"] == note["card"] else None)
            then()
        return one

    def tell(self, chat, words, then=lambda: None):
        """A follow-up that is no matter of its own. `then` is noted together with it."""
        hears = bool(chat) and self.listens(chat)
        if hears:
            self.send(chat, words, then=then)
        elif hears is False:
            then()

    def left(self, note):
        """The matters of a message that are still open."""
        return self.led.rows("SELECT * FROM items WHERE notice=? AND state<>'closed' ORDER BY kind='done', since", note["id"])

    def post(self, one):
        """Cards first, then the one event that wakes the chat, then finished work. Run again after a crash it goes on where it stopped."""
        led = self.led
        self.boards.ensure()
        note = led.one("SELECT * FROM notices WHERE id=?", one)
        items, title = self.left(note), note["text"].splitlines()[0].removeprefix(text.NEWS).strip("*")
        for item in items:
            self.alone("card of " + item["code"], self.card, item)          # tidy() makes one that is missing
        lead, rang = note["card"], bool(note["rung"])
        if not rang:
            rang = lead and self.boards.rang(lead)
            if rang is None:                            # none yet, or lost
                mark = "#2" if note["again"] else ""
                own = [i["card"] for i in items if i["card"] and not mark and self.boards.rang(i["card"]) is False]
                lead = own[0] if own else self.boards.add(f"focus:notice:{one}{mark}", title, note["text"])
                led.save("notices", id=one, card=lead)
            if not rang:
                self.reach([note["chat"]])
                self.boards.wake(lead, note["chat"], reason=title, finished=title if all(i["kind"] == "done" for i in items) else "")
            led.save("notices", id=one, rung=time.time())
        for item in items:
            if item["kind"] == "done" and item["card"] not in (None, lead):
                self.boards.finish(item["card"], text.head(item))
        led.save("notices", id=one, state="sent")

    def card(self, item):
        if not item["card"]:
            item["card"] = self.boards.add("focus:" + item["key"], text.head(item), item["body"] or "")
            self.led.save("items", key=item["key"], card=item["card"])

    # Checking that it arrived and that work went on

    def settle(self, now):
        led, back = self.led, self.reachable
        for row in led.rows("SELECT * FROM restarts WHERE state IN ('posting','posted')") if back else ():
            self.alone("restart", self.check_restart, row, now)
        for row in led.rows("SELECT rowid AS n, * FROM answers WHERE state='waiting' OR state='writing' AND at<?", now - 300):      # writing: cut off
            self.alone("answer", self.retry, row, now)
        for row in led.rows("SELECT * FROM answers WHERE state='done' AND run IS NULL AND seen IS NULL AND comment IS NOT NULL AND told<?", now - LATE) if back and now - self.back > LATE else ():
            self.alone("answer", self.check_answer, row, now)
        self.receipts(now)
        self.reports()
        if led.get("test"):
            self.alone("test", self.tell, led.get("recent"), text.news(text.TEST), lambda: led.set("test", None))
        for note in led.rows("SELECT * FROM notices WHERE state IN ('sending','sent')"):
            self.alone("notice %d" % note["id"], self.arrive, note, now)

    def arrive(self, note, now):
        """Did it reach the chat? Nothing is lost there while a turn runs."""
        led, chat, one, rung = self.led, note["chat"], note["id"], note["rung"] or note["made"]
        if note["about"] and not self.left(note):                           # settled before anybody heard of it
            waits = note["card"] and not note["woken"]
            if waits and note["rung"] and self.busy(chat):
                return                                                      # its wake comes after that turn. What happens until then goes along
            if waits:
                self.boards.mute(note["card"], chat)
            led.save("notices", id=one, state="read", read=now)
            return
        hears, there, fault = self.listens(chat), False, None
        try:
            there = note["state"] == "sent" and any(note["text"].strip() in t for t in chats.answers(chat, note["made"] - 5))
        except Exception as e:                                              # also when the profile was deleted with all its chats
            fault = e
        if there:
            led.save("notices", id=one, state="read", read=now)
        elif hears is False or note["state"] == "sent" and now - max(rung, self.boot) > engine.DAY:
            led.save("notices", id=one, state="lost")
        elif fault:
            raise fault
        elif not hears:
            return                                                          # nobody knows. It is tried again as soon as somebody does
        elif note["state"] == "sending":
            if note["rung"] or self.quiet(chat):
                self.post(one)
        elif not self.busy(chat):
            if not note["woken"] and now - rung > 45 and one not in self.helped:
                self.helped.add(one)
                self.boards.open(chat)
            gone = now - note["woken"] > 120 if note["woken"] else now - rung > 600 or rung <= self.boot and now - self.boot > 90
            if gone and self.quiet(chat):
                self.resend(note)

    def resend(self, note):
        led, one, card = self.led, note["id"], note["card"]
        if note["again"]:
            led.save("notices", id=one, state="lost")                       # said twice without arriving: the board has it
            log.warning("talaria-focus: notice %s did not arrive", one)
            return
        if card:
            (self.boards.mute if led.one("SELECT key FROM items WHERE card=?", card) else self.boards.drop)(card, note["chat"])
        led.save("notices", id=one, again=1, old=past(note), card=None, rung=None, woken=None, state="sending")
        self.post(one)

    def check_restart(self, row, now):
        """A restart counts only when a run shows it."""
        led, run, waited = self.led, dict(count=0), now - max(row["at"], self.back)
        late, item, why = waited > LATE, led.one("SELECT * FROM items WHERE key=?", row["key"]), "unsent" if row["state"] == "posting" else "late"
        try:
            if row["state"] == "posting":
                if item and item["state"] == "closed":                      # somebody else went on
                    raise Missing("not needed any more")
                sent = self.source.comment(row["ref"], row["text"], row["parent"] or None, row["token"])
                led.save("restarts", key=row["key"], comment=sent["id"], at=now, state="posted")
                return
            run = self.source.started(row["ref"], row["comment"])
        except Missing:                                                     # the matter, or the comment it was meant to go under
            late, why = True, "unsent"
        except Down as e:
            log.warning("talaria-focus: restart not written or not seen yet: %s", e)
            late = late and row["state"] == "posting" or waited > GIVE_UP
        if run["count"]:
            led.save("restarts", key=row["key"], run=run["run"], state="done")
        elif late:
            if item and item["state"] == "restarted":                       # first, as nothing looks at it any more once the row is closed
                issue = self.source.issues.get(row["ref"])
                if not issue:
                    return
                self.unable(item, issue, why)
            led.save("restarts", key=row["key"], state="stuck" if why == "late" else "gone")

    def retry(self, row, now):
        """The user's words that are not written yet. Only the newest ones for a matter count."""
        led, item = self.led, self.led.one("SELECT * FROM items WHERE key=?", row["item"])
        def end(state, note=None):                              # unless a turn has settled it meanwhile
            led.db.execute("UPDATE answers SET state=?, note=?, told=NULL WHERE submission=? AND state IN ('writing','waiting')", (state, note, row["submission"]))
        if led.one("SELECT item FROM answers WHERE item=? AND rowid>? AND state<>'replaced'", row["item"], row["n"]):
            end("replaced")
        elif self.reachable or on_card(item):
            answers.push(self.focus, led, row, item)
            row = led.one("SELECT * FROM answers WHERE submission=?", row["submission"])
            if row["state"] == "waiting" and row["failed"] and now - row["failed"] > GIVE_UP:
                end("lost", text.lost(item, row["words"], bool(row["comment"])))

    def check_answer(self, row, now):
        item, run = self.led.one("SELECT * FROM items WHERE key=?", row["item"]), dict(count=1, run="")
        def seen():
            self.led.save("answers", submission=row["submission"], seen=now, run=run["run"] or None)
        if not on_card(item):                               # Hermes starts its own cards
            with suppress(Missing):
                run = self.source.started(item["ref"], row["comment"])
        if run["count"]:
            seen()
        else:
            self.tell(row["chat"], text.news(text.idle(item)), seen)

    def receipts(self, now):
        """What became of an answer, when no turn has shown it."""
        led, late = self.led, {}
        for row in led.rows("SELECT * FROM answers WHERE told IS NULL AND state IN ('done','expired','refused','newer','lost') AND at<? ORDER BY at", now - 120):
            if not self.busy(row["chat"]):
                late.setdefault(links.key(row["chat"]), []).append(row)
        for rows in late.values():
            words, tell = "\n\n".join(r["note"] for r in rows if r["note"]), [r["submission"] for r in rows]
            if any(r["state"] in ("refused", "newer", "lost") for r in rows):       # the user has to do something about these
                words = text.news(words)
            self.alone("receipt", self.tell, rows[0]["chat"] if words else None, words,
                       lambda tell=tell: [led.save("answers", submission=one, told=now) for one in tell])

    # Keeping the board true

    def tidy(self, now):
        led = self.led
        for item in led.open_items():
            note = led.one("SELECT * FROM notices WHERE id=?", item["notice"]) or dict(state="", rung=0)
            if item["kind"] == "done" and item["state"] != "new" and note["state"] not in ("sending", "sent") and now - max(item["since"], note["rung"] or 0) > KEEP:
                self.work().close(item, now, "old")
        shown = self.boards.own_cards() if led.one("SELECT card FROM items WHERE card IS NOT NULL UNION SELECT card FROM notices WHERE card IS NOT NULL") else {}
        waking = {n["card"] for n in led.rows("SELECT card FROM notices WHERE state IN ('sending','sent')")}
        for item in led.rows("SELECT * FROM items WHERE card IS NOT NULL OR state IN ('listed','told','sent')"):
            self.alone("card of " + item["code"], self.neat, item, shown, waking, now)
        for note in led.rows("SELECT * FROM notices WHERE state IN ('read','lost') AND card IS NOT NULL"):
            self.alone("notice %d" % note["id"], self.leave, note, shown)

    def leave(self, note, shown):
        """This message is through with its card. What the user does with the card of a matter from now on is no news to them."""
        if self.led.one("SELECT key FROM items WHERE card=?", note["card"]):
            self.boards.mute(note["card"], note["chat"])
        elif note["card"] in shown:                                         # it only carried the message
            self.boards.drop(note["card"], note["chat"])
        self.led.save("notices", id=note["id"], old=past(note), card=None)

    def neat(self, item, shown, waking, now):
        """One matter's card on the own board. `waking`: cards that still have to wake a chat, perhaps for another matter."""
        one, end = item["card"], item["kind"] == "done"
        if not one:
            self.card(item)
            if end:
                self.boards.finish(item["card"], text.head(item))
        elif item["state"] in ("closed", "handed"):
            if one not in waking:
                if shown.pop(one, None):
                    self.boards.drop(one, item["notice"] and item["chat"])
                self.led.save("items", key=item["key"], card=None)
        elif item["state"] != "new":
            card, title = shown.get(one) or {}, text.head(item)
            if card.get("status") != ("done" if end else "blocked"):
                if self.work().unseen(item):                                # the user took it off the board, and has not heard what is asked by now
                    if card:
                        self.boards.drop(one, item["chat"])
                    self.led.save("items", key=item["key"], state="new", kind=item["detail"]["kind"], since=item["detail"]["at"], card=None, notice=None)
                elif not end or not card:
                    self.work().close(item, now, "taken off the board")
                elif one not in waking:                                     # a crash came before it was finished
                    self.boards.finish(one, text.head(item))
            elif (card["title"].strip(), (card["body"] or "").strip()) != (title[:200].strip(), (item["body"] or "").strip()):      # something else is asked by now
                self.boards.rewrite(one, title, item["body"] or "")

    def sign(self, now):
        """One card that says the list may be old, for as long as Multica cannot be read."""
        led, card = self.led, self.led.get("sign")
        old = self.source.ready() and not self.reachable and now - (led.get("read") or self.boot) > 150
        if old and not card:
            since = led.get("read") or self.boot
            led.set("sign", self.boards.add(f"focus:unread:{int(since)}", text.unread(since, now), text.UNSIGNED))
        elif card and self.reachable:
            self.boards.drop(card)
            led.set("sign", None)

    def recent(self, now):
        """What happened lately on Multica, on data cards for the Talaria apps. Everything comes from what this pass has read anyway."""
        led, source, held = self.led, self.source, {}
        for item in led.open_items():
            held.setdefault(item["ref"], []).append(item)
        before = {r["id"]: r["detail"] for r in led.rows("SELECT * FROM recent")}
        names = {one: who["name"] for one, who in source.agents().items()}
        rows = recent.renew(before, source.issues, source.unread, source.gone, held, names, source.me(), now)
        cards, news = list(self.boards.cards.values()), self.boards.full != self.linked
        for one in recent.groups(rows):
            issue, row = source.issues.get(one), rows[one]
            open_ = row["state"] != "done" and not (row["card"] and row["chat"])        # a look through every card takes a while
            if issue and (one not in before or news and open_ or now - issue["created"] < engine.LATE):
                rows[one] = row | links.origin(issue, cards, now, held.get(one, ()))
        self.linked = self.boards.full
        with led.write() as db:
            for one in before.keys() - rows.keys():
                db.execute("DELETE FROM recent WHERE id=?", (one,))
            for one, row in rows.items():
                if row != before.get(one):
                    led.save("recent", id=one, at=row["at"], detail=row)
        self.boards.publish(recent.pages(rows, now))
