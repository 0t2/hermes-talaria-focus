import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests
import json
import sqlite3
import tempfile
import unittest
import zlib

from talaria_focus import board, ledger, links, recent, rules, text
from talaria_focus.board import BOARD
from tests import test_plugin_board, test_plugin_worker
from tests.test_plugin_rules import CHAT, ME, MIN, HOUR, OTHER, SITE, T, card, comment, handoff, issue, run, wakeup
from tests.test_plugin_worker import ANN, ASK, BOB

DAY = 24 * HOUR
NAMES = {"a-1": "Ann", "a-2": "Bob"}


def held(one, now):
    """What Focus holds about an issue that it sees for the first time."""
    return [dict(kind=f["kind"], state="new", since=f["since"], detail=f, chat=None, how=None) for f in rules.parts(rules.judge(one, now, ME)) if f["kind"] != "done"]


def renew(now, *issues, rows=(), unread=(), gone=(), items=None):
    known = {i["id"]: i for i in issues}
    return recent.renew(dict(rows), known, {i["id"]: i for i in unread}, set(gone), {i: held(r, now) for i, r in known.items()} if items is None else items, NAMES, ME, now)


def show(rows, now=T + DAY):
    """{code: the issue as the apps read it}"""
    return {i["code"]: i for body in recent.pages(rows, now) for i in json.loads(body)["items"]}


def state(one, now, **more):
    return (show(renew(now, one, **more)).get(one["code"]) or {}).get("state")


def course(one, now=T + DAY):
    """[(minutes since it was opened, kind, by, text)]"""
    return [((s["at"] - T) // MIN, s["kind"], s["by"], s["text"]) for s in show(renew(now, one))[one["code"]]["steps"]]


class StateTest(unittest.TestCase):
    def test_what_needs_a_person_is_stuck(self):
        asks, look = comment(T + MIN, ASK), comment(T + MIN, f"[@Robin](mention://member/{ME['id']}) please look: {SITE}")
        ended = [run(T, T + 2 * MIN)]
        for name, one in dict(question=issue(comments=[asks], runs=ended), look=issue(status="in_review", since=T + MIN, comments=[look], runs=ended),
                              blocked=issue(status="blocked", runs=ended), never_ran=issue(status="blocked"),
                              limit=issue(runs=ended, handoffs=[handoff(T + MIN, reason="round_limit")]),
                              failed=issue(runs=[run(T, T + MIN, "failed", reason="timeout")]),
                              backlog=issue(status="backlog", comments=[asks], runs=ended)).items():
            with self.subTest(name):
                self.assertEqual(state(one, T + HOUR), "stuck")

    def test_what_goes_on_is_doing(self):
        asks, ended = comment(T + MIN, ASK), [run(T, T + 2 * MIN)]
        for name, one in dict(running=issue(runs=[run(T)]), between=issue(runs=ended), review_without_a_question=issue(status="in_review", runs=ended),
                              may_settle_it=issue(comments=[asks], runs=[run(T)]), planned=issue(runs=ended, wakeups=[wakeup(T + 9 * HOUR)]),
                              answered=issue(status="blocked", comments=[asks, comment(T + 3 * MIN, "Blue", "member")], runs=ended + [run(T + 3 * MIN)]),
                              begun=issue(status="todo", runs=ended)).items():
            with self.subTest(name):
                self.assertEqual(state(one, T + HOUR), "doing")

    def test_stopped_work_gets_the_time_to_recover(self):
        one = issue(runs=[run(T, T + MIN, "failed", reason="timeout")])
        self.assertEqual([state(one, T + MIN + s) for s in (10, rules.HOLD)], ["doing", "stuck"])
        item = dict(held(one, T + HOUR)[0], state="restarted")                  # Focus has let it go on
        self.assertEqual(state(one, T + HOUR, items={one["id"]: [item]}), "doing")

    def test_what_has_not_begun_or_was_cancelled_is_left_out(self):
        for one in (issue(status="backlog"), issue(status="todo"), issue(status="cancelled", runs=[run(T, T + 1)])):
            self.assertIsNone(state(one, T + HOUR))
        self.assertEqual(state(issue(status="done"), T + HOUR), "done")


class StepsTest(unittest.TestCase):
    def test_the_whole_course(self):
        asks, go = comment(T + 4 * MIN, ASK + "\n\nLong reasons.", name="Ann"), comment(T + 9 * MIN, f"[@Ann](mention://agent/{ANN}) " + rules.GO_ON, "member")
        hand = comment(T + 6 * MIN, f"[done] [@Bob](mention://agent/{BOB}) please **check** `it`", name="Ann")
        one = issue(status="done", since=T + 20 * MIN, mover="member", comments=[
            asks, comment(T + 5 * MIN, "Blue", "member"), hand, comment(T + 7 * MIN, "/note for myself", name="Ann"),
            comment(T + 8 * MIN, "run failed", "system"), go, comment(T + 12 * MIN, "## Ready\nSee " + SITE, name="Bob"), comment(T + 13 * MIN, "## Ready\nSee " + SITE, name="Bob")],
            handoffs=[handoff(T + 6 * MIN, "member", comment=hand["id"]), handoff(T + 10 * MIN, "leader", "round_limit")],
            runs=[run(T, T + 4 * MIN), run(T + 6 * MIN, T + 8 * MIN, "failed", agent="a-2", reason="quota_exceeded"),
                  run(T + 8 * MIN, T + 9 * MIN, "failed", agent="a-2", reason="quota_exceeded", parent="r"), run(T + 11 * MIN, T + 12 * MIN, agent="a-2")])
        self.assertEqual(course(one), [
            (0, "opened", "", ""), (0, "started", "Ann", ""), (4, "said", "Ann", "Which colour?"), (5, "said", "Robin", "Blue"), (6, "handed", "Ann", "交給 Bob：please check it"),
            (8, "failed", "Bob", "代理的額度用完了"), (10, "stuck", "Ann", text.WHY["round_limit"]), (11, "started", "Bob", ""), (12, "said", "Bob", "Ready See " + SITE),
            (20, "done", "Robin", "")])

    def test_the_open_question_is_the_stuck_step(self):
        one = issue(status="blocked", since=T + 2 * MIN, comments=[comment(T + MIN, ASK, name="Ann"), comment(T + 9 * MIN, ASK, name="Ann")], runs=[run(T, T + 10 * MIN)])
        self.assertEqual(course(one)[-1], (1, "stuck", "Ann", "Which colour?"))
        self.assertEqual(course(issue(status="blocked", since=T + 2 * MIN))[-1], (2, "stuck", "", ""))

    def test_a_question_keeps_its_choices(self):
        asks = f"[@{ME['name']}](mention://member/{ME['id']}) Which colour?\n\nReply A: red\n\nReply B: blue"
        one = issue(status="blocked", since=T + 2 * MIN, comments=[comment(T + MIN, asks, name="Ann")])
        self.assertEqual(course(one)[-1], (1, "stuck", "Ann", "Which colour? Reply A: red Reply B: blue"))
        one = issue(comments=[comment(T + MIN, f"@{ME['name']}x goes on", name="Ann")])
        self.assertEqual(course(one)[-1][3], f"@{ME['name']}x goes on")

    def test_moves_of_the_status(self):
        """They stay in the course when the question is answered or the work is opened again."""
        def move(n, to, by="a-1", name="Ann"):
            return dict(at=T + n * MIN, by=by, name=name, to=to)
        one = issue(moves=[move(2, "blocked"), move(5, "in_progress"), move(9, "done", "m", "Kim"), move(10, "done"), move(11, "todo"), move(11, "done", ME["id"], ""), move(12, "in_progress"), move(40, "blocked")],
                    comments=[comment(T + MIN, "I need the colour.", name="Ann"), comment(T + 4 * MIN, "Blue", "member")])
        self.assertEqual(course(one), [(0, "opened", "", ""), (1, "stuck", "Ann", "I need the colour."), (4, "said", "Robin", "Blue"), (9, "done", "Kim", ""), (11, "done", "Robin", ""), (40, "stuck", "Ann", "")])

    def test_the_same_words_after_an_answer_are_no_repetition(self):
        one = issue(comments=[comment(T + n * MIN, words, who) for n, words, who in ((1, "Go", "member"), (2, "Done.", "agent"), (3, "Go", "member"), (4, "Done.", "agent"), (5, "Done.", "agent"))])
        self.assertEqual([m for m, *_ in course(one)], [0, 1, 2, 3, 4])

    def test_only_the_newest_twelve(self):
        found = course(issue(comments=[comment(T + n * MIN, f"Part {n}") for n in range(1, 40)]))
        self.assertEqual([m for m, *_ in found], list(range(28, 40)))

    def test_plain_words(self):
        for given, want in ((f"[@Ann]({'mention://agent/' + ANN}) see [the page]({SITE}) and <{SITE}>", f"@Ann see the page {SITE} and {SITE}"),
                            ("> **One**\n- two\n* three `x`", "One two three x"), (f"[{SITE}]({SITE})", SITE), ("![shot](https://x.example/a.png)", "shot"),
                            ("a_b __init__ 3 > 2", "a_b __init__ 3 > 2"), ("[LAB-2](mention://issue/x) [here](/a/b)", "LAB-2 here")):
            self.assertEqual(text.plain(given), want)
        self.assertEqual(recent.short("字" * 240), "字" * 240)
        self.assertEqual(recent.short("字" * 241), "字" * 239 + "…")
        self.assertEqual(recent.short("See " * 50 + SITE + "/" + "x" * 90), ("See " * 50).strip() + "…")       # no half of a link


class FamilyTest(unittest.TestCase):
    def test_children_join_the_issue_above(self):
        top = issue("LAB-1", runs=[run(T, T + MIN)])
        mid = issue("LAB-2", parent=top["id"], created=T + 2 * MIN, status="done", since=T + 5 * MIN, title="Draw it")
        low = issue("LAB-3", parent=mid["id"], created=T + 3 * MIN, status="blocked", since=T + 6 * MIN, title="Pick " + "a colour " * 20)
        idle = issue("LAB-4", parent=top["id"], created=T + 4 * MIN, status="backlog")
        shown = show(renew(T + HOUR, top, mid, low, idle))
        self.assertEqual(list(shown), ["LAB-1"])
        one = shown["LAB-1"]
        self.assertEqual((one["state"], one["at"]), ("stuck", T + 6 * MIN))
        self.assertEqual([(s["kind"], s["text"][:7]) for s in one["steps"]], [("opened", ""), ("started", ""), ("opened", "Draw it"), ("opened", "Pick a "), ("done", "Draw it"), ("stuck", "Pick a ")])
        self.assertLessEqual(max(len(s["text"]) for s in one["steps"]), 60)

    def test_state_of_a_family(self):
        def of(top, *below):
            rows = [issue("LAB-1", status=top)] + [issue(f"LAB-{n}", parent="i-LAB-1", status=s) for n, s in enumerate(below, 2)]
            return (show(renew(T + HOUR, *rows)).get("LAB-1") or {}).get("state")
        for want, *family in (("doing", "in_progress", "done"), ("doing", "backlog", "done"), ("doing", "todo", "in_progress"), ("done", "done", "backlog"), ("doing", "done", "in_progress"),
                              ("stuck", "done", "blocked"), (None, "backlog", "todo"), ("done", "done", "cancelled")):
            self.assertEqual(of(*family), want, family)

    def test_a_child_of_something_unknown_stands_for_itself(self):
        top, low = issue("LAB-1", status="cancelled"), issue("LAB-2", parent="i-LAB-1")
        self.assertEqual(list(show(renew(T + HOUR, top, low))), ["LAB-2"])


class KeepTest(unittest.TestCase):
    def setUp(self):
        self.done = issue(status="done", since=T + HOUR, comments=[comment(T + MIN, "All pages are online.")], runs=[run(T, T + MIN)])
        self.rows = renew(T + 2 * HOUR, self.done)

    def test_finished_work_stays_for_a_week(self):
        self.assertEqual(renew(T + 6 * DAY, rows=self.rows), self.rows)
        self.assertEqual(renew(T + HOUR + 7 * DAY + 1, rows=self.rows), {})

    def test_a_finished_one_above_newer_work_stays(self):
        low = issue("LAB-2", parent=self.done["id"], created=T + 8 * DAY)
        self.assertEqual(list(show(renew(T + 9 * DAY, low, rows=self.rows), T + 9 * DAY)), ["LAB-1"])

    def test_one_that_is_only_listed_keeps_its_steps(self):
        listed = dict(self.done, since=T + 3 * HOUR, mover="", comments=[], runs=[])
        self.assertEqual(renew(T + 4 * HOUR, listed, rows=self.rows), self.rows)
        self.assertEqual([k for _, k, *_ in course(listed)], ["opened", "done"])                 # nothing better is known

    def test_reopened_cancelled_and_deleted(self):
        again = dict(self.done, status="in_progress", since=T + 3 * HOUR)
        self.assertEqual(show(renew(T + 4 * HOUR, again, rows=self.rows))["LAB-1"]["state"], "doing")
        self.assertEqual(show(renew(T + 4 * HOUR, dict(again, status="todo", runs=[]), rows=self.rows)), {})
        self.assertEqual(renew(T + 4 * HOUR, dict(again, status="cancelled"), rows=self.rows), {})
        self.assertEqual(renew(T + 4 * HOUR, rows=self.rows, gone=[self.done["id"]]), {})
        open_ = renew(T + HOUR, issue())
        self.assertEqual(renew(T + 4 * HOUR, rows=open_), {})                                    # open ones are always listed

    def test_one_that_cannot_be_read_stays_as_it_was(self):
        one = issue(comments=[comment(T + MIN, "Half of it.")])
        rows = renew(T + HOUR, one)
        self.assertEqual(renew(T + 2 * HOUR, rows=rows, unread=[issue()]), rows)
        self.assertEqual(renew(T + 2 * HOUR, unread=[issue("LAB-9")]), {})                       # nothing is known of it yet
        for status, want in (("in_progress", "doing"), ("blocked", "stuck"), ("backlog", "")):   # its status is known all the same
            found = renew(T + 2 * HOUR, rows=self.rows, unread=[dict(self.done, status=status)])["i-LAB-1"]
            self.assertEqual((found["state"], found["steps"]), (want, self.rows["i-LAB-1"]["steps"]))
        self.assertEqual(renew(T + 2 * HOUR, rows=self.rows, unread=[dict(self.done, status="cancelled")]), {})


class PageTest(unittest.TestCase):
    def test_the_agreed_form(self):
        rows = renew(T + HOUR, issue(url=SITE))
        bodies = recent.pages(rows, T + 1234)
        n = zlib.crc32(b"i-LAB-1") % 8
        self.assertEqual([json.loads(b).get("at") for b in bodies], [T + 1200] + [None] * 7)
        self.assertEqual(json.loads(bodies[n]) | dict(at=0), dict(talaria="recent", v=1, page=n, pages=8, at=0, items=[dict(
            id="i-LAB-1", code="LAB-1", title="Build part LAB-1", url=SITE, state="doing", at=T, card=None, chat=None, steps=[dict(at=T, kind="opened", by="", text="")], links=[])]))
        self.assertEqual(recent.pages(rows, T + 1300), bodies)
        self.assertEqual([a == b for a, b in zip(recent.pages(rows, T + 1900), bodies)], [False] + [True] * 7)

    def test_the_addresses_agents_wrote(self):
        """A step has room for the beginning of a comment only; the address of the result often stands at its end."""
        site, pull = "https://preview.example.com/shop", "https://git.example.com/a/b/pulls/12"
        said = [comment(T + MIN, "Look at https://old.example.com."), comment(T + 2 * MIN, f"Ready.\n\n{'x' * 300}\n\nPage: {site}\nCode: {pull}."),
                comment(T + 3 * MIN, "Like https://idea.example.com please", "member"), comment(T + 4 * MIN, f"See {SITE} and https://git.example.com/a/b/issues/3, {site}")]
        for status in ("in_progress", "done"):
            rows = renew(T + HOUR, issue(url=SITE, status=status, since=T + 5 * MIN, comments=said))
            links = show(rows)["LAB-1"]["links"]
            self.assertEqual([x["url"] for x in links], [site, pull, "https://old.example.com"])
        self.assertEqual(show(renew(T + 2 * HOUR, rows=rows))["LAB-1"]["links"], links)         # finished work is not read again
        old = {k: {f: v for f, v in r.items() if f != "links"} for k, r in rows.items()}
        self.assertNotIn("links", show(old)["LAB-1"])

    def make(self, count, state, words):
        return [dict(id=f"i{n}", code=f"LAB-{n}", title="題", url="", state=state, at=T + n * 100 + 11, card=None, chat=None,
                     steps=[dict(at=T + n * 100 + k, kind="said", by="Ann", text=words) for k in range(12)]) for n in range(count)]

    def test_the_oldest_steps_go_first(self):
        body = recent.page(1, self.make(40, "done", "字" * 240), T)
        items = json.loads(body)["items"]
        self.assertTrue(99_000 < len(body.encode()) <= 100_000)
        counts = [len(i["steps"]) for i in items]
        self.assertEqual((len(items), counts, counts[0], counts[-1]), (40, sorted(counts), 1, 12))
        self.assertTrue(all(i["steps"][-1]["at"] == i["at"] for i in items))

    def test_then_the_oldest_finished_issues(self):
        items = json.loads(recent.page(1, self.make(200, "done", "字" * 240) + [dict(i, id="open") for i in self.make(3, "stuck", "字" * 240)], T))["items"]
        left = [i["id"] for i in items]
        self.assertEqual((left[-3:], left[0] > "i0", left[-4]), (["open"] * 3, True, "i199"))
        self.assertLessEqual(len(recent.page(1, self.make(400, "doing", "字" * 240), T).encode()), 100_000)

    def test_broken_characters(self):
        self.assertIn("a?\\u0000b", recent.written("a\ud83d\0b"))


class OriginTest(unittest.TestCase):
    def test_only_when_it_is_certain(self):
        one, chat = issue(), dict(profile="default", chat_id="chat-a")
        first, second = card(), card(chat=OTHER)
        later = card(start=T + HOUR, end=T + 2 * HOUR)
        for cards, want in (([first], (first["id"], chat)), ([first, card()], (None, chat)), ([first, second], (None, None)), ([later], (None, chat)),
                            ([later, card(chat=OTHER, start=T + HOUR, end=T + 2 * HOUR)], (None, None)), ([card("LAB-2")], (None, None))):
            found = links.origin(one, cards, T + 3 * HOUR)
            self.assertEqual((found["card"], found["chat"]), want)

    def test_a_chat_that_was_found_before(self):
        def of(cards, *items):
            return links.origin(issue(), cards, T + HOUR, [dict(chat=c, how=h) for c, h in items])["chat"]
        self.assertEqual(of([], (dict(CHAT, user_id="u"), "opened")), CHAT)
        self.assertIsNone(of([], (CHAT, "card")))                               # it was only told there
        self.assertIsNone(of([], (CHAT, "opened"), (OTHER, "only")))
        self.assertIsNone(of([card(chat=None)], (CHAT, "opened")))              # a timer ordered it


class LedgerTest(unittest.TestCase):
    def test_a_ledger_from_before(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "focus.db"
            old = sqlite3.connect(path)
            old.executescript(ledger.SCHEMA.replace("CREATE TABLE IF NOT EXISTS recent(id TEXT PRIMARY KEY, at REAL, detail TEXT);", ""))
            self.assertNotIn("recent", [r[0] for r in old.execute("SELECT name FROM sqlite_master")])
            old.execute("INSERT INTO meta VALUES('read','5')")
            old.commit()
            old.close()
            for _ in range(2):
                led = ledger.Ledger(path)
                led.save("recent", id="i1", at=T, detail=dict(id="i1"))
                self.assertEqual((led.get("read"), led.rows("SELECT * FROM recent")), (5, [dict(id="i1", at=T, detail=dict(id="i1"))]))
                led.close()


class PublishTest(test_plugin_board.Case):
    def write(self, *words):
        self.hermes.calls.clear()
        self.boards.publish(list(words))
        return [args[3] if args[1] == "--board" else " ".join(args[1:3]) for args, _ in self.hermes.calls]

    def bodies(self):
        return [c["body"] for c in self.hermes.data()]

    def test_only_what_changed_costs_a_command(self):
        self.assertEqual(self.write("a", "b", "c"), ["boards list", "boards create"] + ["create"] * 3)
        self.assertEqual(self.write("a", "b", "c"), [])
        self.assertEqual(self.write("a", "x", "c"), ["edit"])
        self.assertEqual(self.bodies(), ["a", "x", "c"])
        one = self.hermes.data()[0]
        self.assertEqual((one["status"], one["assignee"], one["key"], one["title"], self.hermes.boards[BOARD]["subs"]), ("blocked", "你", "focus:recent:0", text.data(1, 3), []))
        self.boards = self.fresh()                                              # a new start of the gateway
        self.assertEqual(self.write("a", "x", "c"), [])

    def test_a_card_that_was_taken_away(self):
        self.write("a", "b")
        for how in ("archived", "deleted", "done", "ready"):
            with self.subTest(how):
                one = self.hermes.data()[1]
                self.hermes.boards[BOARD]["cards"].pop(one["id"]) if how == "deleted" else one.update(status=how)
                self.assertEqual(self.write("a", "b"), ["create"] if how in ("archived", "deleted") else ["archive", "create"])
                self.assertEqual(self.write("a", "b"), [])
                self.assertEqual([(c["body"], c["status"]) for c in self.hermes.data()], [("a", "blocked"), ("b", "blocked")])

    def test_the_board_was_taken_away(self):
        self.write("a", "b")
        for how in ("archived", "deleted"):
            with self.subTest(how):
                self.hermes.boards.pop(BOARD)                                   # archiving moves it away as well
                self.assertEqual(self.write("a", "b"), ["boards list", "boards create", "create", "create"])
                self.assertEqual((self.write("a", "b"), self.bodies()), ([], ["a", "b"]))
        self.boards.forget()
        self.assertIsNone(self.ledger.get("pages"))

    def test_a_new_ledger_finds_the_old_cards(self):
        self.write("a", "b")
        self.ledger.set("pages", None)
        self.assertEqual(self.write("a", "x"), ["create", "create", "edit"])
        self.assertEqual(self.bodies(), ["a", "x"])

    def test_one_that_fails_does_not_hold_up_the_others(self):
        self.write("a", "b", "c")
        self.hermes.broken = [("edit " + self.hermes.data()[0]["id"], "database is locked")]
        with self.assertRaises(board.Refused):
            self.write("x", "y", "c")
        self.assertEqual(self.bodies(), ["a", "y", "c"])
        self.hermes.broken = []
        self.assertEqual((self.write("x", "y", "c"), self.bodies()), (["edit"], ["x", "y", "c"]))

    def test_more_open_cards_than_one_list_holds(self):
        self.boards.ensure()
        for n in range(210):
            self.hermes.put(BOARD, f"LAB-{n}", status="blocked")
        self.write("a", "b")
        self.assertEqual(self.write("a", "b"), [])


class WorkerTest(test_plugin_worker.Case):
    def shown(self, w=None):
        return {i["code"]: i for c in (w or self.w).hermes.data() for i in json.loads(c["body"])["items"]}

    def commands(self, minutes):
        self.w.hermes.calls.clear()
        self.w.run(minutes)
        return [args[3:5] for args, _ in self.w.hermes.calls if args[1:2] == ("--board",) and args[2] == BOARD]

    def test_the_course_of_an_issue(self):
        one = self.w.order()
        self.w.run(2)
        found, opener = self.shown()["LAB-1"], next(iter(self.w.hermes.boards["default"]["cards"]))
        self.assertEqual((found["state"], found["card"], found["chat"], found["url"]), ("doing", opener, test_plugin_worker.CHAT, "https://m.example/LAB-1"))
        self.w.ask(one)
        self.w.run(2)
        self.assertEqual((self.shown()["LAB-1"]["state"], self.shown()["LAB-1"]["steps"][-1]["text"]), ("stuck", "Which colour?"))
        self.w.run(10)
        self.w.type("LAB-1 可以")
        self.w.run(2)
        found = self.shown()["LAB-1"]
        self.assertEqual((found["state"], [s["kind"] for s in found["steps"][-2:]], found["steps"][-2]["text"]), ("doing", ["said", "started"], "可以"))
        self.w.close(one)
        self.w.run(2)
        self.assertEqual(self.shown()["LAB-1"]["state"], "done")
        data = {c["id"] for c in self.w.hermes.data()}
        self.assertEqual((len(data), self.w.agents_asked, [s for s in self.w.hermes.boards[BOARD]["subs"] if s["task_id"] in data]), (8, 0, []))
        self.calm()

    def test_a_quiet_hour_costs_only_the_time_on_the_first_page(self):
        self.w.order()
        self.w.run(12)
        found = self.commands(60)
        self.assertEqual((len(found), {verb for verb, _ in found}, len({one for _, one in found})), (6, {"edit"}, 1))
        self.calm()

    def test_one_changed_issue_rewrites_one_card(self):
        rows = [self.w.order(f"LAB-{n}") for n in range(12)]
        self.w.run(12)
        self.w.at(1, lambda: rows[3]["comments"].append(comment(self.w.now, "Half of it.")))
        self.assertEqual([verb for verb, _ in self.commands(3)], ["edit"])
        self.calm()

    def test_finished_work_stays_for_a_week_also_over_a_restart(self):
        one = self.w.order()
        self.w.run(2)
        one["comments"].append(comment(self.w.now, "All pages are online."))
        self.w.close(one)
        self.w.run(30)
        before = self.shown()["LAB-1"]
        self.w.kill()
        self.w.run(3 * 24 * 60)
        self.assertEqual(self.shown()["LAB-1"], before)
        self.assertEqual(self.w.hermes.shown(), {})
        self.w.run(4 * 24 * 60)
        self.assertEqual(self.shown(), {})
        with self.w.focus.ledger() as led:
            self.assertEqual(led.rows("SELECT * FROM recent"), [])
        self.calm()

    def test_reopened_cancelled_and_deleted(self):
        rows = [self.w.order(f"LAB-{n}") for n in (1, 2, 3)]
        self.w.run(2)
        for one in rows:
            self.w.close(one)
        self.w.run(3)
        self.assertEqual({i["state"] for i in self.shown().values()}, {"done"})
        rows[0].update(status="in_progress", since=self.w.now)
        rows[1].update(status="cancelled", since=self.w.now)
        del self.w.multica.rows["i-LAB-3"]
        self.w.run(2)
        self.assertEqual({k: i["state"] for k, i in self.shown().items()}, {"LAB-1": "doing"})
        self.calm()

    def test_an_issue_that_cannot_be_read_keeps_what_was_there(self):
        one = self.w.order()
        self.w.run(2)
        before = self.shown()
        self.w.kill()                                                           # nothing is left of it in memory
        self.w.multica.broken = {"i-LAB-1"}
        one["comments"].append(comment(self.w.now, "Half of it."))
        self.w.run(5)
        self.assertEqual(self.shown(), before)
        self.w.multica.broken = set()
        self.w.run(2)
        self.assertEqual(self.shown()["LAB-1"]["steps"][-1]["text"], "Half of it.")
        self.calm()

    def test_nothing_is_written_while_multica_is_away_or_focus_is_off(self):
        one = self.w.order()
        self.w.run(12)
        for how in ("away", "off"):
            with self.subTest(how):
                self.w.multica.down, self.w.settings["active"] = how == "away" or None, how != "off"
                self.w.run(1)
                before = [dict(c) for c in self.w.hermes.data()]
                one["comments"].append(comment(self.w.now, f"Part {how}."))
                self.w.run(30)
                self.assertEqual([c["body"] for c in self.w.hermes.data()], [c["body"] for c in before])
                self.w.multica.down, self.w.settings["active"] = None, True
                self.w.run(2)
                self.assertEqual(self.shown()["LAB-1"]["steps"][-1]["text"], f"Part {how}.")

    def test_the_user_takes_the_cards_or_the_board_away(self):
        self.w.order()
        self.w.run(2)
        before = self.shown()
        for how in ("archived", "done", "board"):
            with self.subTest(how):
                if how == "board":
                    del self.w.hermes.boards[BOARD]
                else:
                    self.w.hermes.data()[3].update(status=how)
                    self.w.hermes.data()[0].update(status=how)
                self.w.run(3)
                self.assertEqual((self.shown(), {c["status"] for c in self.w.hermes.data()}, len(self.w.hermes.data())), (before, {"blocked"}, 8))
        self.assertEqual((self.w.said(), self.w.hermes.shown()), ([], {}))
        self.calm()

    def test_they_are_never_a_matter(self):
        self.w.order("LAB-1")
        self.w.run(30)
        self.w.type("可以")
        for one in self.w.hermes.data():
            self.w.type(one["id"] + " 可以")
        self.w.run(30)
        with self.w.focus.ledger() as led:
            self.assertEqual((led.open_items(), led.rows("SELECT * FROM notices"), led.rows("SELECT * FROM answers")), ([], [], []))
        self.assertEqual((len(self.w.hermes.data()), self.w.ours(), {c["status"] for c in self.w.hermes.data()}), (8, [], {"blocked"}))
        self.assertTrue(all(not c["comments"] for c in self.w.hermes.data()))
        self.assertFalse(set(self.w.worker.boards.cards) & {c["id"] for c in self.w.hermes.data()})
        self.calm()

    def test_a_failure_disturbs_nothing_else(self):
        one = self.w.order()
        self.w.hermes.broken = [("focus:recent", "database is locked")]
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        self.assertEqual((len(self.w.said()), self.w.hermes.data()), (1, []))
        self.assertIn("recent", self.w.known("error")["what"])
        self.w.hermes.broken = []
        self.w.run(2)
        self.assertEqual((self.shown()["LAB-1"]["state"], self.w.known("error")), ("stuck", None))

    def test_a_card_that_names_the_issue_only_when_it_ends(self):
        made = self.w.now
        card = self.w.hermes.put("default", "Open the work", status="running", created_at=made - 10)
        card["runs"].append(dict(started_at=made - 10, ended_at=None, summary=""))
        self.w.subscribe(card, test_plugin_worker.CHAT)
        self.w.multica.rows["i-LAB-1"] = issue("LAB-1", since=made, created=made, runs=[run(made)])
        self.w.run(3)
        self.assertEqual((self.shown()["LAB-1"]["card"], self.shown()["LAB-1"]["chat"]), (None, None))
        card.update(status="done")
        card["runs"][0].update(ended_at=self.w.now, summary="Opened LAB-1.")
        self.w.run(3)
        self.assertEqual((self.shown()["LAB-1"]["card"], self.shown()["LAB-1"]["chat"]), (card["id"], test_plugin_worker.CHAT))
        self.calm()

    def test_a_child_adds_to_its_parent(self):
        top = self.w.order("LAB-1")
        low = self.w.multica.rows["i-LAB-2"] = issue("LAB-2", parent="i-LAB-1", title="Draw it", since=self.w.now, created=self.w.now, runs=[run(self.w.now)])
        self.w.run(2)
        self.assertEqual((list(self.shown()), self.shown()["LAB-1"]["state"]), (["LAB-1"], "doing"))
        self.w.ask(low)
        self.w.run(2)
        found = self.shown()["LAB-1"]
        self.assertEqual((found["state"], found["steps"][-1]["text"]), ("stuck", "Draw it：Which colour?"))
        self.w.close(low)
        self.w.run(3 * 24 * 60)                                                 # it has left the lists long ago
        found = self.shown()["LAB-1"]
        self.assertEqual((found["state"], found["steps"][-1]["kind"], found["steps"][-1]["text"], len(top["children"])), ("doing", "done", "Draw it", 0))
        self.calm()


if __name__ == "__main__":
    unittest.main()
