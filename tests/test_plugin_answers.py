import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests
import contextlib
import copy
import importlib.machinery
import json
import logging
import re
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch

from talaria_focus import answers, board, core, links, rules, text, turns
from talaria_focus.multica import Down
from tests.test_plugin_rules import CHAT, MIN, OTHER, ME, T, comment, handoff, issue, run

NOW = T + 1000
BEA, CY = "aaaaaaaa-0000-4000-8000-000000000001", "aaaaaaaa-0000-4000-8000-000000000002"
OPTIONS = "週報要用哪一種排法？\n\n① 依日期排列\n② 依專案分組"
WRITTEN, NOT_WRITTEN, NOT_YET = "已照你的話寫回", "沒有寫回", "還沒寫回"
logging.getLogger("talaria-focus").addHandler(logging.NullHandler())        # keep provoked failures out of the test output


class Clock:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Source:
    """An in-memory Multica with the methods of multica.Multica that a chat turn uses."""

    def __init__(self, clock):
        self.clock, self.issues, self.posts, self.keys = clock, {}, [], {}
        self.trouble = ""           # comment: "late" arrives but times out, "cut" does not arrive, "refused", "hidden" cannot be read back
        self.down = False           # nothing can be read
        self.starts = 2             # seconds until a comment starts a run, None for never
        self.people = {BEA: dict(name="Bea", runtime="m1", archived=False), CY: dict(name="Cy", runtime="m2", archived=False)}
        self.online, self.empty = {"m1": True, "m2": True}, set()

    def ready(self):
        return True

    def me(self):
        return ME

    def agents(self, fresh=False):
        return self.people

    def machines(self, fresh=False):
        return {k: dict(name=k, online=v) for k, v in self.online.items()}

    def spent(self, runtime):
        return runtime in self.empty

    def reread(self, one, now):
        if self.down:
            raise Down("Could not reach the Multica server")
        got = copy.deepcopy(self.issues.get(one))
        if got and self.trouble == "hidden":
            got["comments"] = [c for c in got["comments"] if c["id"] not in self.keys.values()]
        return got

    def comment(self, one, words, parent, key):
        if self.trouble == "refused":
            raise Down("You may not comment here", False, 403)
        if self.trouble == "cut":
            raise Down("multica did not answer in time", None)
        if not words.strip():
            raise Down("stdin content for --content-stdin is empty", None)
        old = key in self.keys
        if not old:
            row = comment(self.clock.time(), words, who="member", by=ME["id"], parent=parent or "")
            self.issues[one]["comments"].append(row)
            self.keys[key] = row["id"]
            self.posts.append((self.issues[one]["code"], words))
        if self.trouble == "late":
            raise Down("multica did not answer in time", None)
        return dict(id=self.keys[key])

    def started(self, one, comment_id):
        at = next(c["at"] for c in self.issues[one]["comments"] if c["id"] == comment_id)
        if self.starts is None or self.clock.time() < at + self.starts:
            return dict(count=0, state="none", agent="", run="", failed="")
        return dict(count=1, state="running", agent="Bea", run="run-" + comment_id, failed="")


class Hermes:
    """In-memory Hermes boards behind ctx.dispatch_tool, with the answers of tools/kanban_tools.py."""

    def __init__(self, clock):
        self.clock, self.cards, self.calls, self.broken = clock, {}, [], set()

    def card(self, one, title="整理週報", slug="main", events=(), comments=(), status="blocked"):
        self.cards[one] = dict(board=slug, runs=[], comments=list(comments), events=list(events),
                               task=dict(id=one, title=title, body="", status=status, created_at=T, result=None))

    def event(self, one, kind, status, /, **payload):
        self.cards[one]["events"].append(dict(kind=kind, payload=payload or None, created_at=int(self.clock.time()), run_id=None))
        self.cards[one]["task"]["status"] = status

    def said(self, one):
        return [c["body"] for c in self.cards[one]["comments"] if c["author"] == "default"]

    def tool(self, name, args):
        self.calls.append(name)
        card = self.cards.get(args.get("task_id"))
        if name in self.broken:
            return json.dumps(dict(error="database is locked"))
        if name == "kanban_list":
            assert set(args) == {"board", "status", "limit"} and args["limit"] <= 200, args
            rows = [c["task"] for c in self.cards.values() if (c["board"], c["task"]["status"]) == (args["board"], args["status"])]
            return json.dumps(dict(tasks=[{k: t[k] for k in ("id", "title", "status", "created_at")} for t in rows], truncated=False))       # it names no session
        if not card or card["board"] != args.get("board"):
            return json.dumps(dict(error=f"task {args.get('task_id')} not found"))
        if name == "kanban_show":
            return json.dumps({k: card[k] for k in ("task", "events", "comments", "runs")})
        if name == "kanban_comment":
            said = re.sub(r"\+?\d{10,}", "[PHONE]", args["body"])              # Hermes hides what looks like a phone number
            card["comments"].append(dict(author="default", body=said, created_at=int(self.clock.time())))
            return json.dumps(dict(ok=True, task_id=args["task_id"], comment_id=len(card["comments"])))
        if name == "kanban_unblock" and card["task"]["status"] in ("blocked", "scheduled"):
            self.event(args["task_id"], "unblocked", "ready")
            return json.dumps(dict(ok=True, status="ready"))
        return json.dumps(dict(error="could not do that"))


class Judge:
    """ctx.llm. `answer` is what the small model returns: a value, an exception, or a function of the prompt."""

    def __init__(self):
        self.answer, self.asked = None, []

    def complete_structured(self, **given):
        self.asked.append(given["input"][0]["text"])
        got = self.answer(given["input"][0]["text"]) if callable(self.answer) else self.answer
        if isinstance(got, Exception):
            raise got
        return types.SimpleNamespace(parsed=got)


def verdict(question, answer="", more=False):
    return dict(question=question, answer=answer, more=more)


def agrees(prompt):
    """A small model that finds an answer in everything: to the question that is named, or else to the first one that was just shown."""
    n = re.search(r"named question (\d+) directly", prompt) or re.search(r"Question (\d+) \(just shown\)", prompt) or re.search(r"Question (\d+)", prompt)
    return verdict(int(n[1]), prompt.rpartition("The message:\n")[2])


def module(name, **has):
    """A stand-in for a module of Hermes."""
    made = types.ModuleType(name)
    made.__spec__ = importlib.machinery.ModuleSpec(name, None)          # the traceback printer looks at it
    vars(made).update(has)
    return made


class Case(unittest.TestCase):
    """One machine: a ledger on disk, an invented Multica, invented boards, and no waiting."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.clock = Clock(NOW)
        self.source, self.hermes, self.judge = Source(self.clock), Hermes(self.clock), Judge()
        self.ctx = types.SimpleNamespace(profile_name="default", state=types.SimpleNamespace(data_dir=self.root / "agent-plugin-talaria-focus-1"),
                                         dispatch_tool=self.hermes.tool, llm=self.judge, settings={})
        self.ctx.get_config = self.ctx.settings.get
        for change in (patch("time.time", self.clock.time), patch("time.sleep", self.clock.sleep),
                       patch.object(board, "hermes", side_effect=AssertionError("a chat turn starts no hermes command")),
                       patch.dict(sys.modules, {"hermes_constants": module("hermes_constants", get_default_hermes_root=lambda: self.root),
                                                "gateway": module("gateway"), "gateway.status": module("gateway.status", get_running_pid=lambda **_: None)})):
            change.start()
            self.addCleanup(change.stop)
        self.focus = core.Focus(self.ctx)
        self.focus.source = (("", ""), self.source)
        self.last, self.count = "", 0

    # What has happened before the user writes

    def question(self, code="LAB-1", words=OPTIONS, title="", **more):
        """An agent asks the user on an issue."""
        one = issue(code, status="blocked", since=NOW - 600, title=title or f"第 {code} 件工作", **more)
        one["comments"].append(comment(NOW - 600, f"[@Robin](mention://member/{ME['id']}) {words}", by=BEA))
        return self.noticed(one)

    def halted(self, code="LAB-1"):
        """The agents handed the work to each other until Multica stopped them."""
        said = comment(NOW - 600, f"[@Cy](mention://agent/{CY}) 換你接著做。", by=BEA)
        return self.noticed(issue(code, title=f"第 {code} 件工作", comments=[said], runs=[run(T, NOW - 595, agent=BEA)],
                                  handoffs=[handoff(NOW - 600, reason="round_limit", to=BEA, comment=said["id"])]))

    def noticed(self, one):
        self.source.issues[one["id"]] = one
        with self.focus.ledger() as led:
            work = self.focus.engine(led)
            work.follow(one["id"], one, rules.judge(one, self.clock.time(), ME), self.clock.time())
            item, = led.open_items(one["id"])
            led.save("items", key=item["key"], body=self.focus.words(one, item["detail"]))
        return item["key"]

    def notice(self, *keys, chat=CHAT):
        """What the worker and the wake do: one message in one chat."""
        with self.focus.ledger() as led:
            items = [led.one("SELECT * FROM items WHERE key=?", key) for key in keys]
            said = text.notice([(i, i["body"]) for i in items])
            led.db.execute("INSERT INTO notices(chat,about,text,made,woken,state) VALUES(?,?,?,?,?,'sent')", (json.dumps(chat), json.dumps(keys), said, NOW, NOW))
            number = led.one("SELECT MAX(id) AS id FROM notices")["id"]
            for item in items:
                led.save("items", key=item["key"], state="sent", chat=chat, how="opened", notice=number, shown=text.seen(item["detail"]))
        return self.plugin(said, chat, items)

    def plugin(self, said, chat=CHAT, listed=()):
        """The chat's newest answer is a text of the plugin and nothing else. `listed` are the numbered matters in it."""
        with self.focus.ledger() as led:
            turns.spoke(led, chat, [said], listed)
        self.last = said
        return said

    def told(self, one, chat=CHAT):
        """The wake of a native card, whose question the plugin showed."""
        with self.focus.ledger() as led:
            card = self.focus.boards(led).show("main", one)
            item, _ = self.focus.native(led, card, rules.judge_card(card, self.clock.time()), chat)
        self.plugin(text.notice([(item, item["body"])]), chat)

    def card_asks(self, one="t_0a1b2c3d", again=False, words="要寄給誰？", **more):
        self.hermes.card(one, **more)
        if again:
            self.hermes.event(one, "block_loop_detected", "triage", kind="needs_input", reason=words, limit=2)
        else:
            self.hermes.event(one, "blocked", "blocked", kind="needs_input", reason=words)
        self.told(one)
        return one

    def asks_again(self, words="要用哪一種顏色？", code="LAB-1"):
        """The agent asks something else on the same issue. Returns the id of that comment."""
        one = self.source.issues["i-" + code]
        one["comments"].append(comment(self.clock.time() - 5, f"[@Robin](mention://member/{ME['id']}) {words}", by=BEA))
        return one["comments"][-1]["id"]

    def settle(self, code="LAB-1"):
        """Somebody answers in Multica itself."""
        self.source.issues["i-" + code]["comments"].append(comment(self.clock.time() - 5, "我在這裡直接回了。", who="member"))

    def known(self, code="LAB-1"):
        """The worker has seen that."""
        with self.focus.ledger() as led:
            for item in led.open_items("i-" + code):
                self.focus.engine(led).close(item, self.clock.time(), "moved on")

    # What the user writes

    def hear(self, words, last=None, chat=CHAT, submission=""):
        """A message as the hook notes it, or None when it is none of our business."""
        self.count += 1
        with self.focus.ledger() as led:
            turn = answers.waiting(led, chat, words, self.last if last is None else last)
        return turn and dict(turn, submission=submission or f"message-{self.count}", chat=chat, text=words)

    def reply(self, words, **more):
        turn = self.hear(words, **more)
        return answers.handle(self.focus, turn) if turn else {}

    def says(self, words, **more):
        """A reply whose receipt stands on the screen afterwards."""
        got = self.reply(words, **more)
        if got.get("reply"):
            self.plugin(got["reply"], listed=got.get("listed") or ())
        return got

    def retry(self):
        """The worker's next try at everything that is still on its way. Returns what it would tell."""
        said = []
        with self.focus.ledger() as led:
            for row in led.rows("SELECT * FROM answers WHERE state='waiting'"):
                said.append(answers.push(self.focus, led, row, led.one("SELECT * FROM items WHERE key=?", row["item"])))
        return said

    def rows(self, sql="SELECT * FROM answers"):
        with self.focus.ledger() as led:
            return led.rows(sql)

    def waits(self):
        with self.focus.ledger() as led:
            return [i["code"] for i in led.open_items()]

    def assertSaid(self, got, *parts):
        for part in parts:
            self.assertIn(part, got.get("reply") or "")

    def assertLeftAlone(self, got):
        """Nothing written, no receipt: the chat's own model answers."""
        self.assertEqual(self.source.posts, [])
        self.assertFalse(got.get("reply"))


class ShortAnswer(Case):
    def test_one_question(self):
        self.notice(self.question())
        got = self.reply("可以")
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])
        self.assertSaid(got, "Focus：", WRITTEN, "LAB-1", "「可以」", "Bea 已經接手")
        self.assertEqual((self.judge.asked, self.waits()), ([], []))

    def test_the_answer_lands_under_the_question(self):
        self.notice(self.question())
        self.reply("可以")
        asked, said = self.source.issues["i-LAB-1"]["comments"]
        self.assertEqual(said["parent"], asked["id"])

    def test_many_ways_to_say_it_need_no_model(self):
        letters = "要哪一個版本？\n\nA. 短的\nB. 長的"
        for n, words in enumerate(("好", "好的。", "可以！", "不要", "先不要", "同意", "沒問題", "OK", "lgtm", "ＯＫ", "A", "選 B", "我選 A", "b", "②", "2", "方案 B 吧", "用①就好"), 1):
            with self.subTest(words):
                self.notice(self.question(f"LAB-{n}", letters if re.search("[AB]|b$", words) else OPTIONS))
                self.assertSaid(self.reply(words), WRITTEN)
                self.assertEqual(self.source.posts[-1], (f"LAB-{n}", words))
        self.assertEqual(self.judge.asked, [])

    def test_what_only_looks_like_an_answer(self):
        """Such words are said about anything. Without a model that says yes nothing is written."""
        self.notice(self.question())
        self.judge.answer = verdict(0)
        for words in ("是喔", "是啊", "是哦", "對哦", "對喔", "對吧", "是吧", "好了", "行了", "不用了", "可以吧", "要了", "對了", "是嗎", "好耶", "不", "行嗎"):
            with self.subTest(words):
                self.assertLeftAlone(self.reply(words))

    def test_an_option_the_question_does_not_have(self):
        self.judge.answer = verdict(0)
        for n, (body, words) in enumerate((("週報要用 PDF 還是 A4？", "A"), ("要延到 2026-12-24 嗎？", "24"), ("請看 https://demo.example.com/a/3 可以嗎？", "3"), ("PLAN-2 可以開始嗎？", "2"), (OPTIONS, "C")), 1):
            with self.subTest(body):
                self.notice(self.question(f"LAB-{n}", body))
                self.assertLeftAlone(self.reply(words))
        self.assertEqual(len(self.judge.asked), 5)

    def test_a_question_back_is_no_answer(self):
        self.notice(self.question())
        self.judge.answer = verdict(0)
        for words in ("可以？", "A 是什麼？", "好了嗎"):
            with self.subTest(words):
                self.assertLeftAlone(self.reply(words))

    def test_several_open_and_no_number(self):
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        got = self.reply("可以")
        self.assertEqual(self.source.posts, [])
        self.assertSaid(got, NOT_YET, "LAB-1", "LAB-2", "單號")
        self.assertEqual(self.waits(), ["LAB-1", "LAB-2"])

    def test_several_open_and_a_number(self):
        self.notice(self.question("LAB-1"), self.question("LAB-12"))
        self.assertSaid(self.reply("LAB-12 可以"), WRITTEN, "LAB-12")
        self.assertEqual((self.source.posts, self.waits()), ([("LAB-12", "可以")], ["LAB-1"]))

    def test_the_number_is_only_an_address(self):
        for n, form in enumerate(("{} 可以", "{}：可以", "{}: 可以", "{}，可以", "{}可以", "  {}\n可以", "可以 {}", "可以（{}）", "可以，{}。"), 1):
            with self.subTest(form):
                self.notice(self.question(f"LAB-{n}"))
                self.reply(form.format(f"lab-{n}" if n % 2 else f"LAB-{n}"))
                self.assertEqual(self.source.posts[-1], (f"LAB-{n}", "可以"))

    def test_only_the_number(self):
        """No words, no answer, and never an empty comment."""
        self.notice(self.question())
        for words in ("LAB-1", "LAB-1：", "（LAB-1）"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]], ["LAB-1"])

    def test_a_number_that_was_only_mentioned(self):
        """The assistant talks about the issue and asks something of its own."""
        self.notice(self.question())
        self.judge.answer = verdict(1, "好")
        self.assertEqual((self.reply("好", last="LAB-1 還在等你決定。要我先幫你訂星期五的餐廳嗎？"), self.source.posts, self.judge.asked), ({}, [], []))

    def test_after_the_question_which_one(self):
        """The plugin's own list counts as shown, and one of the two is settled by now."""
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        self.plugin(self.reply("可以")["reply"])
        self.settle("LAB-1")
        self.assertSaid(self.reply("可以"), "LAB-2")
        self.assertSaid(self.reply("LAB-2 可以"), WRITTEN)

    def test_another_chat_needs_the_number(self):
        self.notice(self.question())
        self.assertIsNone(self.hear("可以", chat=OTHER, last="要我先整理嗎？"))
        self.assertSaid(self.reply("LAB-1 可以", chat=OTHER, last="要我先整理嗎？"), WRITTEN)
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_not_told_yet(self):
        """A question younger than five minutes was never shown, so nobody can be answering it."""
        self.question()
        self.assertIsNone(self.hear("可以", last="要我先整理嗎？"))

    def test_nobody_starts(self):
        self.notice(self.question())
        self.source.starts = None
        self.assertSaid(self.reply("可以"), WRITTEN, "還沒看到它開工")

    def test_yes_to_another_question_of_the_assistant(self):
        """The last message only mentions the issue at its end and asks something of its own."""
        self.notice(self.question())
        with self.focus.ledger() as led:
            last = "明天會下雨。要我幫你把會議改成線上嗎？\n\n" + text.open_still(led.open_items())
        self.judge.answer = verdict(0)
        self.reply("好", last=last)
        self.assertEqual(self.source.posts, [])


class SettledMeanwhile(Case):
    def test_the_list_is_a_minute_old(self):
        self.notice(self.question())
        self.settle()
        self.assertSaid(self.reply("可以"), "LAB-1", "已經不用回了", NOT_WRITTEN)
        self.assertEqual((self.source.posts, self.waits()), ([], []))

    def test_the_worker_knew(self):
        self.notice(self.question())
        self.settle()
        self.known()
        for words in ("可以", "LAB-1 可以"):
            with self.subTest(words):
                self.assertSaid(self.reply(words), "LAB-1", "已經不用回了", NOT_WRITTEN)
        self.assertEqual(self.source.posts, [])

    def test_a_sentence_for_a_settled_question(self):
        self.notice(self.question())
        self.known()
        self.judge.answer = lambda prompt: verdict(1, "依專案分組，字放大一點")
        self.assertSaid(self.reply("依專案分組，字放大一點"), "已經不用回了")
        self.assertEqual(self.source.posts, [])

    def test_one_of_two_is_left(self):
        """The message on the screen shows both, so a bare yes may mean the settled one."""
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        self.known("LAB-1")
        got = self.reply("可以")
        self.assertSaid(got, NOT_YET, "LAB-2")
        self.assertNotIn("- LAB-1", got["reply"])
        self.assertEqual(self.source.posts, [])

    def test_the_other_one_was_settled_without_the_worker(self):
        self.notice(self.question("LAB-1"))
        self.notice(self.question("LAB-2"))
        self.settle("LAB-1")
        self.assertSaid(self.reply("可以"), WRITTEN, "LAB-2")
        self.assertEqual(self.source.posts, [("LAB-2", "可以")])

    def test_one_of_two_numbers_was_settled_and_the_worker_knew(self):
        """The user answered two and must hear about both."""
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        self.known("LAB-1")
        self.judge.answer = verdict(1, "可以")
        got = self.reply("LAB-1 不要，LAB-2 可以")
        self.assertEqual(self.source.posts, [("LAB-2", "可以")])
        self.assertSaid(got, "LAB-1", NOT_WRITTEN)

    def test_the_issue_was_deleted(self):
        self.notice(self.question())
        self.source.issues.clear()
        self.assertSaid(self.reply("可以"), NOT_WRITTEN)


class Quotation(Case):
    def test_the_notice_itself(self):
        """Quoted, the notice says which one is meant. It is not part of the answer."""
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        self.assertSaid(self.reply("> LAB-2 在等你決定：第 LAB-2 件工作\n\n可以"), WRITTEN, "LAB-2")
        self.assertEqual(self.source.posts, [("LAB-2", "可以")])

    def test_an_option(self):
        self.notice(self.question("LAB-1"), self.question("LAB-2", "上線時間？\n\n① 今天\n② 下週一早上"))
        self.assertSaid(self.reply("> ② 下週一早上\n\n好"), WRITTEN, "LAB-2")
        self.assertEqual(self.source.posts, [("LAB-2", "> ② 下週一早上\n\n好")])

    def test_an_option_that_both_questions_have(self):
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        self.assertSaid(self.reply("> ② 依專案分組\n\n好"), NOT_YET)
        self.assertEqual(self.source.posts, [])

    def test_only_a_quotation(self):
        self.notice(self.question())
        got = self.reply("> ② 依專案分組")
        self.assertLeftAlone(got)
        self.assertEqual([i["code"] for i in got["open"]], ["LAB-1"])

    def test_another_message_of_the_assistant(self):
        self.notice(self.question())
        self.judge.answer = verdict(0)
        self.reply("> 要我幫你訂星期五的餐廳嗎？\n\n好")
        self.assertEqual(self.source.posts, [])

    def test_the_notice_of_a_settled_question_while_another_waits(self):
        self.notice(self.question("LAB-1"))
        self.known("LAB-1")
        self.notice(self.question("LAB-2"))
        self.judge.answer = verdict(0)
        self.reply("> LAB-1 在等你決定：第 LAB-1 件工作\n\n可以")
        self.assertEqual(self.source.posts, [])

    def test_an_option_of_a_settled_question(self):
        self.notice(self.question("LAB-1"), self.question("LAB-2", "上線時間？\n\n① 今天\n② 下週一早上"))
        self.known("LAB-2")
        self.assertSaid(self.reply("> ② 下週一早上\n\n好"), "LAB-2", "已經不用回了")
        self.assertEqual(self.source.posts, [])

    def test_something_else_goes_to_the_check_with_the_quotation(self):
        self.notice(self.question())
        self.judge.answer = verdict(1)
        self.assertLeftAlone(self.reply("> 明天會下雨\n\n那就改天"))
        self.assertIn("明天會下雨", self.judge.asked[0])

    def test_a_private_message_and_a_number(self):
        """The words go to the issue. What the chat said about something else does not."""
        self.notice(self.question())
        self.assertSaid(self.reply("> 你明天 10 點回診，記得帶健保卡。\n\nLAB-1 可以"), WRITTEN)
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_the_whole_list_and_one_number(self):
        """The list asks for exactly this answer. The numbers in the quotation must not count."""
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        self.judge.answer = verdict(0)
        self.reply("> 1. LAB-1 在等你決定：第 LAB-1 件工作\n> 2. LAB-2 在等你決定：第 LAB-2 件工作\n\nLAB-1 可以")
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])


    def test_a_few_characters_are_no_quotation_of_the_notice(self):
        """They also stand in its hint, in its heading or in the middle of a line."""
        self.notice(self.question())
        self.judge.answer = verdict(0)
        for quoted in ("工作", "排列", "工作會繼續", "直接在這裡回就好"):
            with self.subTest(quoted):
                self.assertLeftAlone(self.reply(f"> {quoted}\n\n好", last="會議室可以改成 B 棟。工作排程我也順了一下，要照這樣發出去嗎？"))
        self.assertSaid(self.reply("> 週報要用哪一\n\n好", last="早安。"), WRITTEN)

    def test_a_short_line_of_the_question(self):
        self.notice(self.question(words="上線時間？\n\n① 今天\n② 明天"))
        self.assertSaid(self.reply("> ② 明天\n\n好", last="早安。"), WRITTEN)

    def test_words_that_the_assistant_said_as_well(self):
        self.notice(self.question())
        self.judge.answer = verdict(0)
        got = self.reply("> 依專案分組的那一種\n\n好", last="會議記錄我想改成依專案分組的那一種，好嗎？")
        self.assertLeftAlone(got)
        got = self.reply("> ② 依專案分組\n\n好", last="會議記錄有 ① 依日期 ② 依專案分組，我選後面的好嗎？")
        self.assertLeftAlone(got)
        self.assertIn("The message quotes:\n② 依專案分組", self.judge.asked[-1])


class SeveralNumbers(Case):
    def setUp(self):
        super().setUp()
        self.notice(*[self.question(f"LAB-{n}") for n in (1, 2, 3)])

    def test_each_with_its_own_answer(self):
        got = self.reply("LAB-1 可以，LAB-2：不要\nLAB-3 選 ②")
        self.assertEqual(self.source.posts, [("LAB-1", "可以"), ("LAB-2", "不要"), ("LAB-3", "選 ②")])
        self.assertEqual(got["reply"].count(WRITTEN), 3)
        self.assertEqual((self.waits(), self.judge.asked, got["note"]), ([], [], ""))

    def test_alike(self):
        for n, words in enumerate(("LAB-{} 和 LAB-{} 都可以", "LAB-{}、LAB-{} 都可以", "LAB-{} 跟 LAB-{} 好", "LAB-{} and LAB-{} ok")):
            with self.subTest(words):
                one, two = 10 + 2 * n, 11 + 2 * n
                self.notice(self.question(f"LAB-{one}"), self.question(f"LAB-{two}"))
                self.source.posts.clear()
                self.reply(words.format(one, two))
                self.assertEqual([code for code, _ in self.source.posts], [f"LAB-{one}", f"LAB-{two}"])
                self.assertEqual(len({said for _, said in self.source.posts}), 1)

    def test_two_the_same_and_one_not(self):
        self.reply("LAB-1、LAB-2 可以，LAB-3 不要")
        self.assertEqual(self.source.posts, [("LAB-1", "可以"), ("LAB-2", "可以"), ("LAB-3", "不要")])

    def test_one_sentence_about_one_and_the_other(self):
        """不要 and 要 are whole answers only when the next number has one of its own."""
        self.judge.answer = lambda prompt: verdict(1, prompt.split("The message:\n")[1])
        for words in ("LAB-1 不要 LAB-2 那種排法", "LAB-1 要 LAB-2 先做完"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]], ["LAB-1", "LAB-2"])
        self.reply("LAB-1 可以 LAB-2 不要")
        self.assertEqual(self.source.posts, [("LAB-1", "可以"), ("LAB-2", "不要")])

    def test_a_word_in_front(self):
        for n, front in enumerate(("那", "那麼，", "好，", "好的 ", "嗯，", "OK, ", "好，那"), 5):
            with self.subTest(front):
                one, two = f"LAB-{2 * n}", f"LAB-{2 * n + 1}"
                self.notice(self.question(one), self.question(two))
                self.source.posts.clear()
                self.reply(f"{front} {one} 可以，{two} 不要", last="早安。")
                self.assertEqual(self.source.posts, [(one, "可以"), (two, "不要")])

    def test_a_range(self):
        for n, words in enumerate(("LAB-{}～LAB-{} 都可以", "LAB-{}~{} 都可以", "LAB-{} 到 LAB-{} 都可以", "LAB-{}-{} 都可以"), 1):
            with self.subTest(words):
                codes = [f"LAB-{10 * n + k}" for k in range(3)]
                self.notice(*map(self.question, codes))
                self.source.posts.clear()
                self.reply(words.format(10 * n, 10 * n + 2), last="早安。")
                self.assertEqual(self.source.posts, [(code, "都可以") for code in codes])

    def test_the_numbers_behind_the_answer(self):
        """Not built like a list, so nothing is written, and both are named although the notice is not the last message."""
        got = self.reply("都可以，LAB-1 跟 LAB-2", last="早安。")
        self.assertLeftAlone(got)
        self.assertEqual([i["code"] for i in got["open"]], ["LAB-1", "LAB-2"])

    def test_no_number_and_one_of_them_is_picked(self):
        self.judge.answer = verdict(1, "兩個都可以")
        got = self.reply("兩個都可以")
        self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([("LAB-1", "兩個都可以")], ["LAB-2", "LAB-3"]))

    def test_one_that_was_answered_before(self):
        """Its number is part of the sentence, and the user hears that nothing went there."""
        self.reply("LAB-2 可以")
        self.judge.answer = lambda prompt: verdict(1, prompt.split("The message:\n")[1])
        for n, words in enumerate(("LAB-1、LAB-2 都用 ②", "LAB-3 & LAB-2 都用 ②")):
            with self.subTest(words):
                got = self.reply(words, last="早安。")
                self.assertEqual(self.source.posts[n + 1], (words[:5], words))
                self.assertSaid(got, "這句話沒有寫到 LAB-2。")

    def test_one_part_is_no_answer(self):
        self.judge.answer = lambda prompt: verdict(int("LAB-1" in prompt.splitlines()[0]), "可以")
        got = self.reply("LAB-1 可以，LAB-2 是哪一個檔案？")
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])
        self.assertSaid(got, WRITTEN, "LAB-1")
        self.assertRegex(got["note"], r"Nothing was written for LAB-2")

    def test_not_clear_which_is_meant(self):
        """A lead-in, a number twice, or something like a range: better nothing than a guess."""
        self.judge.answer = verdict(1)
        for words in ("先說結論：LAB-1 可以，LAB-2 不要", "LAB-1 可以，LAB-2 不要，LAB-1 還是不要", "LAB-1 到 3 點再做"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertIn("LAB-2", [i["code"] for i in got["open"]])
        self.assertEqual(self.judge.asked, [])

    def test_one_cannot_be_written(self):
        self.settle("LAB-2")
        got = self.reply("LAB-1 可以，LAB-2 可以")
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])
        self.assertSaid(got, WRITTEN, "LAB-2 那一題已經不用回了")

    def test_again_with_the_same_message(self):
        turn = self.hear("LAB-1 可以，LAB-2 不要")
        first, second = answers.handle(self.focus, turn), answers.handle(self.focus, turn)
        self.assertEqual((first["reply"], len(self.source.posts)), (second["reply"], 2))

    def test_something_else_behind_an_answer(self):
        """A part that was cut is written as a whole, as the check may leave out a condition. The assistant hears of the rest."""
        self.judge.answer = lambda prompt: verdict(1, "可以" if "LAB-1" in prompt.splitlines()[0] else "不要", True)
        got = self.reply("LAB-1 可以，LAB-2 不要，另外幫我訂星期五的餐廳")
        self.assertEqual(self.source.posts, [("LAB-1", "可以"), ("LAB-2", "不要，另外幫我訂星期五的餐廳")])
        self.assertTrue(got["note"])

    def test_a_condition_with_a_number_is_never_cut(self):
        """One sentence about LAB-1 that needs LAB-2. Nobody can tell the two apart, so the user says it again."""
        self.judge.answer = lambda prompt: verdict(1, prompt.split("The message:\n")[1])
        got = self.reply("LAB-1 可以，但要等 LAB-2 上線後再做")
        self.assertLeftAlone(got)
        self.assertEqual([i["code"] for i in got["open"]], ["LAB-1", "LAB-2"])

    def test_nobody_can_tell_about_one(self):
        """The check fails for one part. The user has to know."""
        self.judge.answer = lambda prompt: verdict(1, "可以") if "LAB-1" in prompt.splitlines()[0] else None
        got = self.reply("LAB-1 可以，LAB-2 用新的那個做法")
        self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([("LAB-1", "可以")], ["LAB-2"]))

    def test_a_number_without_an_answer(self):
        """Nothing was said about LAB-2, so nothing may be promised about it."""
        self.judge.answer = verdict(1)
        self.assertNotIn(f"{NOT_YET} LAB-2", self.reply("LAB-1 可以 LAB-2").get("reply") or "")


class Sentence(Case):
    WORDS = "依專案分組，標題的字放大一點"

    def setUp(self):
        super().setUp()
        self.notice(self.question())

    def test_yes(self):
        self.judge.answer = verdict(1, self.WORDS)
        got = self.reply(self.WORDS)
        self.assertEqual(self.source.posts, [("LAB-1", self.WORDS)])
        self.assertSaid(got, WRITTEN)
        self.assertFalse(got.get("note"))

    def test_the_check_sees_the_question_and_the_message(self):
        self.reply(self.WORDS)
        for part in ("LAB-1", "② 依專案分組", self.WORDS):
            self.assertIn(part, self.judge.asked[0])

    def test_no(self):
        """Small talk right after a notice. The user is told that the question is still open."""
        self.judge.answer = verdict(0)
        got = self.reply("哈哈，今天的天氣真好")
        self.assertLeftAlone(got)
        self.assertEqual([i["code"] for i in got["open"]], ["LAB-1"])
        self.assertEqual(self.waits(), ["LAB-1"])

    def test_small_talk_later(self):
        """The notice is not on the screen any more, so nothing is added about it."""
        self.judge.answer = verdict(0)
        self.assertFalse(self.reply("今天的天氣真好", last="會議改到三點了。").get("open"))

    def test_an_answer_and_something_else(self):
        self.judge.answer = verdict(1, "依專案分組", True)
        got = self.reply("依專案分組。另外幫我看明天的天氣")
        self.assertEqual(self.source.posts, [("LAB-1", "依專案分組")])
        self.assertSaid(got, WRITTEN)
        self.assertIn("LAB-1", got["note"])

    def test_more_without_any_other_words(self):
        self.judge.answer = verdict(1, self.WORDS, True)
        self.assertFalse(self.reply(self.WORDS + "。").get("note"))

    def test_changed_words_are_not_written(self):
        """What the check made up is never written. Without a second request the user's own words are."""
        self.judge.answer = verdict(1, "用第二個方案", True)
        self.assertLeftAlone(self.reply(self.WORDS))
        self.judge.answer = verdict(1, "用第二個方案")
        self.reply(self.WORDS)
        self.assertEqual(self.source.posts, [("LAB-1", self.WORDS)])

    def test_the_right_one_of_two(self):
        self.notice(self.question("LAB-2", "字型用哪一個？"))
        self.judge.answer = lambda prompt: verdict(next(n for n in (1, 2) if f"Question {n} (just shown): LAB-2" in prompt), "用思源黑體")
        self.reply("用思源黑體")
        self.assertEqual(self.source.posts, [("LAB-2", "用思源黑體")])

    def test_the_one_on_the_screen_comes_first(self):
        self.notice(self.question("LAB-2", "標題這樣可以嗎？"))
        self.judge.answer = verdict(1, "這個可以，但是字再大一點")
        self.reply("這個可以，但是字再大一點")
        self.assertRegex(self.judge.asked[0], r"(?s)^Question 1 \(just shown\): LAB-2 .*Question 2 \(shown earlier\): LAB-1 ")
        self.assertEqual(self.source.posts, [("LAB-2", "這個可以，但是字再大一點")])

    def test_two_answers_in_one_sentence(self):
        """The other half answers the other question, so it must not go to the first."""
        self.notice(self.question("LAB-2", "圖示要用哪個顏色？"), self.question("LAB-3", "結帳頁現在可以上線嗎？"))
        self.judge.answer = verdict(1, "圖示用藍色的")
        for last in (None, "會下雨。\n\n" + self.plugin(text.open_still([item("LAB-2"), item("LAB-3")]))):
            with self.subTest(last), self.focus.ledger() as led:
                self.source.posts.clear()
                led.db.execute("DELETE FROM answers")
                led.db.execute("UPDATE items SET state='sent', closed=NULL, why=NULL")
                del self.source.issues["i-LAB-2"]["comments"][1:]
                got = self.reply("圖示用藍色的，結帳頁先不要上線", last=last)
                self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([("LAB-2", "圖示用藍色的")], ["LAB-3"]))

    def test_one_on_the_screen_and_an_older_one(self):
        """Nothing else stands there that the rest could answer. It is a condition that the check has left out."""
        self.notice(self.question("LAB-2", "標題這樣可以嗎？"))
        self.judge.answer = verdict(1, "這個可以")
        self.reply("這個可以，但是字再大一點")
        self.assertEqual(self.source.posts, [("LAB-2", "這個可以，但是字再大一點")])

    def test_when_the_check_runs_at_all(self):
        """Only for what can be a reply to something of ours. Otherwise nobody has to wait for it."""
        self.judge.answer = verdict(1, "好")
        for words in ("今天的天氣真好", "好", "LAB-33 是什麼？"):
            self.assertFalse(self.reply(words, last="會議改到三點了。").get("open"))
        self.assertEqual(self.reply("好", last=self.plugin(text.recorded(item("LAB-9"), "好", ""))), {})
        self.assertEqual((self.judge.asked, self.source.posts), ([], []))
        self.judge.answer = verdict(0)
        self.reply("LAB-1 是什麼？", last="會議改到三點了。")
        self.reply("> ② 依專案分組\n\n這是什麼？", last="會議改到三點了。")
        self.reply("這是什麼？", last="我在查了。\n\n" + self.plugin(text.open_still([item("LAB-1")])))
        self.assertEqual(len(self.judge.asked), 3)

    def test_a_question_that_the_assistant_has_asked_itself(self):
        """It told the question in its own words, so no notice of ours stands there. What the user says next may well be the answer."""
        self.judge.answer = verdict(1, "依專案分組")
        self.reply("依專案分組", last="LAB-1 做到一半。")
        self.assertEqual((self.judge.asked, self.source.posts), ([], []))
        self.assertSaid(self.reply("依專案分組", last="LAB-1 在問你，週報要用哪一種排法？"), WRITTEN)
        self.assertEqual((len(self.judge.asked), self.source.posts), (1, [("LAB-1", "依專案分組")]))

    def test_a_quotation_from_the_assistants_own_report(self):
        """It may be meant for the assistant, so the check decides."""
        self.judge.answer = verdict(1, "用藍色")
        self.reply("> ② 依專案分組\n\n用藍色", last="LAB-1 問你要用哪一種分組：\n② 依專案分組")
        self.assertEqual((len(self.judge.asked), [code for code, _ in self.source.posts]), (1, ["LAB-1"]))

    def test_nonsense(self):
        for got in (None, [], "1", {}, verdict(2, self.WORDS), verdict(-1, self.WORDS), verdict("1", self.WORDS), verdict(None), dict(answer=self.WORDS)):
            with self.subTest(got):
                self.judge.answer = got
                self.assertLeftAlone(self.reply(self.WORDS))

    def test_named_but_no_answer(self):
        """Whatever the assistant says to it, the user hears that LAB-1 still waits."""
        self.judge.answer = verdict(0)
        for words in ("LAB-1 不要好了，先放著再說", "> ② 依專案分組\n\n這個是什麼意思"):
            with self.subTest(words):
                self.assertEqual([i["code"] for i in self.reply(words, last="早安。")["open"]], ["LAB-1"])

    def test_failure(self):
        self.judge.answer = RuntimeError("no provider")
        with self.assertLogs("talaria-focus", "WARNING") as logged:
            self.assertLeftAlone(self.reply(self.WORDS))
        self.assertNotIn(self.WORDS, "".join(logged.output))

    def test_no_answer_in_time(self):
        """The provider may retry for minutes. The chat goes on, and a late verdict writes nothing."""
        late, join = threading.Event(), threading.Thread.join
        self.judge.answer = lambda prompt: late.wait(5) and verdict(1, self.WORDS)
        waited = []

        def short(thread, timeout=None):
            waited.append(timeout)
            join(thread, 0.05)
        with patch.object(threading.Thread, "join", short):
            got = self.reply(self.WORDS)
        late.set()
        self.assertLeftAlone(got)
        self.assertTrue(waited and all(t and t <= 60 for t in waited))

    def test_a_question_about_the_numbered_issue(self):
        self.judge.answer = verdict(0)
        got = self.reply("LAB-1 現在是誰在做？", last="會議改到三點了。")
        self.assertLeftAlone(got)

    def test_a_sentence_with_a_number(self):
        self.judge.answer = lambda prompt: verdict(1, prompt.split("The message:\n")[1])
        self.reply("LAB-1，" + self.WORDS)
        self.assertEqual(self.source.posts, [("LAB-1", self.WORDS)])


class Attachment(Case):
    def test_it_cannot_be_written_back(self):
        """Neither the file nor half of the message. The question stays open, and the user is told."""
        self.notice(self.question())
        self.judge.answer = verdict(1)
        for words in ("可以\n@image:/tmp/a.png", "LAB-1 可以\n@file:notes.pdf", "照這個做 @url:https://demo.example.com", "@folder:/tmp/x\n好"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]], ["LAB-1"])
                self.assertIn("附件沒辦法寫回工單，所以這句話沒有寫回。LAB-1 還在等你", text.open_still(got["open"], files=got["files"]))
        self.assertEqual(self.waits(), ["LAB-1"])


class Writing(Case):
    def setUp(self):
        super().setUp()
        self.notice(self.question())

    def say(self, words="可以", **more):
        with self.assertLogs("talaria-focus", "WARNING"):
            return self.reply(words, **more)

    def test_the_same_message_twice(self):
        """The second time only the first receipt is repeated, even when nothing can be read by then."""
        turn = self.hear("可以")
        first = answers.handle(self.focus, turn)
        self.source.down = True
        self.assertEqual((answers.handle(self.focus, turn)["reply"], self.source.posts), (first["reply"], [("LAB-1", "可以")]))

    def test_it_times_out_but_arrived(self):
        self.source.trouble = "late"
        self.assertSaid(self.say(), NOT_YET, "LAB-1")
        self.source.trouble = ""
        self.clock.sleep(MIN)
        said, = self.retry()
        self.assertIn(WRITTEN, said)
        self.assertEqual((self.source.posts, self.retry(), self.waits()), ([("LAB-1", "可以")], [], []))

    def test_it_times_out_and_did_not_arrive(self):
        self.source.trouble = "cut"
        self.assertSaid(self.say(), NOT_YET)
        self.source.trouble = ""
        self.clock.sleep(MIN)
        self.assertIn(WRITTEN, self.retry()[0])
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_the_user_says_it_again_while_it_is_on_its_way(self):
        self.source.trouble = "late"
        self.say()
        self.source.trouble = ""
        self.clock.sleep(30)
        self.assertSaid(self.reply("可以"), WRITTEN)
        self.retry()
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_refused(self):
        self.source.trouble = "refused"
        got = self.say()
        self.assertSaid(got, NOT_YET)
        self.assertNotIn(WRITTEN, got["reply"])
        with self.assertLogs("talaria-focus", "WARNING"):
            self.assertIn(NOT_YET, self.retry()[0])
        self.assertEqual((self.source.posts, self.waits()), ([], ["LAB-1"]))

    def test_multica_cannot_be_reached(self):
        self.source.down = True
        self.assertSaid(self.say(), NOT_YET, "連不上 Multica")
        self.source.down = False
        self.assertIn(WRITTEN, self.retry()[0])
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_it_cannot_be_read_back(self):
        """Without proof it is not called written, and the next try writes nothing twice."""
        self.source.trouble = "hidden"
        got = self.reply("可以")
        self.assertSaid(got, "已經送到 LAB-1", "讀不回來")
        self.assertNotIn(NOT_YET, got["reply"])
        self.assertNotIn(WRITTEN, got["reply"])
        self.clock.sleep(MIN)
        self.retry()
        self.source.trouble = ""
        self.assertIn(WRITTEN, self.retry()[0])
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_settled_while_it_could_not_be_written(self):
        self.source.trouble = "cut"
        self.say()
        self.source.trouble = ""
        self.clock.sleep(MIN)
        self.settle()
        self.assertIn(NOT_WRITTEN, self.retry()[0])
        self.assertEqual(self.source.posts, [])

    def test_the_chat_is_remembered_for_the_follow_up(self):
        self.source.trouble = "cut"
        self.say("LAB-1 可以", chat=dict(OTHER, user_id="u"), last="")
        with self.focus.ledger() as led:
            self.assertEqual(led.one("SELECT chat FROM answers")["chat"], OTHER)


    def test_an_error_nobody_planned_for(self):
        """The receipt stays true, and the worker can still finish it."""
        with patch.object(self.source, "reread", side_effect=KeyError("stages")):
            self.assertSaid(self.say(), NOT_YET, "剛才出了錯")
        self.assertIn(WRITTEN, self.retry()[0])
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_the_words_are_there_but_multica_goes_away(self):
        """Whoever reads 還沒寫回 would write it there by hand, a second time."""
        send = self.source.comment

        def then_down(*given):
            got = send(*given)
            self.source.down = True
            return got
        with patch.object(self.source, "comment", then_down):
            got = self.say()
        self.assertSaid(got, "已經送到 LAB-1", "「可以」")
        self.assertNotIn(NOT_YET, got["reply"])
        self.source.down = False
        self.assertIn(WRITTEN, self.retry()[0])
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_since_when_it_fails(self):
        """The worker gives up by this time. An outage does not count, and a try that works clears it."""
        self.source.down = True
        self.say()
        self.assertIsNone(self.rows()[0]["failed"])
        self.source.down, self.source.trouble = False, "refused"
        self.clock.sleep(MIN)
        at = self.clock.time()
        with self.assertLogs("talaria-focus", "WARNING"):
            self.assertIn("Multica 沒有接受", self.retry()[0])
            self.clock.sleep(MIN)
            self.retry()
        self.assertEqual(self.rows()[0]["failed"], at)
        self.source.trouble = ""
        with self.focus.ledger() as led:
            led.db.execute("UPDATE answers SET told=1")                    # the user has seen that it was not written yet
        self.retry()
        row, = self.rows()
        self.assertEqual((row["state"], row["failed"], row["told"]), ("done", None, None))

    def test_the_same_words_of_somebody_else(self):
        """Another member says the same on the issue. That is not this answer."""
        self.source.trouble = "cut"
        self.say()
        self.source.trouble = ""
        self.source.issues["i-LAB-1"]["comments"].append(comment(self.clock.time(), "可以", who="member", by="m-other", parent=self.source.issues["i-LAB-1"]["comments"][0]["id"]))
        self.retry()
        self.assertNotEqual(self.rows()[0]["comment"], self.source.issues["i-LAB-1"]["comments"][1]["id"])

    def test_the_agent_starts_while_the_answer_is_checked(self):
        """The comment is found by its id, although Multica gives the text back in another form."""
        send = self.source.comment

        def other(one, words, parent, key):
            got = send(one, words, parent, key)
            self.source.issues[one]["comments"][-1]["text"] = "**" + words + "**"
            return got
        with patch.object(self.source, "comment", other):
            self.assertSaid(self.reply("可以"), WRITTEN)


class LaterWords(Case):
    """The question or the answer changes while an answer is on its way."""

    def setUp(self):
        super().setUp()
        self.notice(self.question())

    def test_another_question_by_now(self):
        """The words were meant for the question the user saw. The new one is shown, and the next answer is for that one."""
        new = self.asks_again()
        got = self.reply("可以")
        self.assertEqual(self.source.posts, [])
        self.assertSaid(got, "後來又有新的留言", "「可以」還沒寫回", "要用哪一種顏色？", "**LAB-1 ")
        self.assertEqual(([r["state"] for r in self.rows()], got["wrote"], self.waits()), (["newer"], [], ["LAB-1"]))
        self.plugin(got["reply"])
        self.assertSaid(self.reply("可以"), WRITTEN)
        self.assertEqual((self.source.posts, self.source.issues["i-LAB-1"]["comments"][-1]["parent"]), ([("LAB-1", "可以")], new))

    def test_a_newer_notice_is_on_its_way(self):
        """The worker has queued the new question behind this very turn."""
        new = self.asks_again()
        with self.focus.ledger() as led:
            item, = led.open_items()
            found = dict(item["detail"], comment=new)
            number = led.db.execute("INSERT INTO notices(chat,about,text,made,state) VALUES(?,?,'x',?,'sent')", (json.dumps(CHAT), json.dumps([item["key"]]), NOW)).lastrowid
            led.save("items", key=item["key"], detail=found, body=self.focus.words(self.source.issues["i-LAB-1"], found), notice=number, state="sent", shown=text.seen(found))
        got = self.reply("可以")
        self.assertEqual((self.source.posts, [r["state"] for r in self.rows()]), ([], ["newer"]))
        self.assertSaid(got, "後來又有新的留言")
        self.plugin(got["reply"])
        self.assertSaid(self.reply("可以"), WRITTEN)

    def cut(self, words, trouble):
        self.source.trouble = trouble
        with self.assertLogs("talaria-focus", "WARNING"):
            self.reply(words)
        self.source.trouble = ""
        self.clock.sleep(30)

    def test_the_first_answer_did_not_arrive(self):
        self.cut("可以", "cut")
        self.assertSaid(self.reply("不要"), WRITTEN, "「不要」")
        self.assertEqual((self.retry(), self.source.posts), ([], [("LAB-1", "不要")]))
        self.assertEqual([r["state"] for r in self.rows()], ["replaced", "done"])

    def test_the_first_answer_had_arrived(self):
        """It settled the question, and the correction still has to reach the issue, at the same place."""
        self.cut("可以", "late")
        self.assertSaid(self.reply("不要"), WRITTEN, "「不要」")
        asked, *both = self.source.issues["i-LAB-1"]["comments"]
        self.assertEqual([(c["text"], c["parent"]) for c in both], [("可以", asked["id"]), ("不要", asked["id"])])

    def test_the_worker_closed_it_because_the_first_one_arrived(self):
        self.cut("可以", "late")
        self.known()
        self.assertSaid(self.reply("LAB-1 不要"), WRITTEN)
        self.assertEqual([said for _, said in self.source.posts], ["可以", "不要"])

    def test_go_on_and_then_no(self):
        """What was only noted must not start the work after the user has changed the mind."""
        self.notice(self.halted("LAB-2"))
        self.cut("繼續", "cut")
        self.reply("先不要")
        self.assertEqual((self.source.posts, [r["state"] for r in self.rows("SELECT state FROM restarts")]), ([("LAB-2", "先不要")], ["gone"]))


class Stop(Case):
    """Hermes marks the thread of the turn when the user presses Stop or sends a correction."""

    def setUp(self):
        super().setUp()
        self.pressed = False
        change = patch.dict(sys.modules, {"tools": module("tools"), "tools.context": module("tools.context", is_interrupted=lambda: self.pressed)})
        change.start()
        self.addCleanup(change.stop)
        self.notice(self.question())

    def press(self, *_, **__):
        self.pressed = True

    def test_before(self):
        turn = self.hear("可以")
        self.press()
        got = answers.handle(self.focus, turn)
        self.assertLeftAlone(got)
        self.assertEqual((self.rows(), [i["code"] for i in got["open"]]), ([], ["LAB-1"]))

    def test_while_the_small_model_thinks(self):
        """It does not wait for the verdict."""
        late = threading.Event()
        self.judge.answer = lambda prompt: self.press() or late.wait(5) and verdict(1)
        got = self.reply("依專案分組，字放大一點")
        late.set()
        self.assertLeftAlone(got)
        self.assertEqual(self.rows(), [])

    def test_right_before_the_write(self):
        read = self.source.reread
        with patch.object(self.source, "reread", lambda *given: self.press() or read(*given)):
            self.assertLeftAlone(self.reply("可以"))
        self.assertEqual((self.rows(), self.waits()), ([], ["LAB-1"]))

    def test_an_older_answer_stays_on_its_way(self):
        self.source.trouble = "cut"
        with self.assertLogs("talaria-focus", "WARNING"):
            self.reply("可以")
        self.source.trouble, read = "", self.source.reread
        with patch.object(self.source, "reread", lambda *given: self.press() or read(*given)):
            self.reply("不要")
        self.assertEqual([(r["words"], r["state"]) for r in self.rows()], [("可以", "waiting")])

    def test_after_the_write(self):
        """It is written, so the receipt is kept and does not wait for the agent to start."""
        send, self.source.starts = self.source.comment, None
        with patch.object(self.source, "comment", lambda *given: self.press() or send(*given)):
            self.assertSaid(self.reply("可以"), WRITTEN)
        self.assertEqual((self.clock.time(), self.rows()[0]["state"]), (NOW, "done"))

    def test_when_nothing_could_be_written(self):
        """Without this the worker would write it later, although the user took it back. What may have arrived is followed up."""
        for trouble, left in (("away", []), ("refused", []), ("cut", ["waiting"])):
            with self.subTest(trouble):
                self.pressed, self.source.trouble, self.source.down = False, trouble, trouble == "away"
                name = "reread" if trouble == "away" else "comment"
                send = getattr(self.source, name)
                with patch.object(self.source, name, lambda *given: self.press() or send(*given)):
                    self.reply("可以")
                self.assertEqual([r["state"] for r in self.rows()], left)
                self.assertEqual(self.source.posts, [])

    def test_when_the_request_to_go_on_could_not_be_written(self):
        """The worker sends such a request again by itself, so nothing of it may stay behind either."""
        for trouble, left in (("away", []), ("refused", []), ("cut", ["posting"])):
            with self.subTest(trouble):
                self.pressed, code = False, "LAB-" + str(len(trouble))
                self.notice(self.halted(code))
                self.source.trouble, self.source.down = trouble, trouble == "away"
                name = "reread" if trouble == "away" else "comment"
                send = getattr(self.source, name)
                with patch.object(self.source, name, lambda *given: self.press() or send(*given)):
                    self.reply("繼續")
                self.source.trouble, self.source.down = "", False
                self.assertEqual([r["state"] for r in self.rows("SELECT state FROM restarts WHERE state<>'gone'")], left)
                self.assertEqual(self.source.posts, [])
                self.known(code)

    def test_while_it_is_read_back(self):
        """The words stand on the issue, so nothing may say that they do not. The worker looks again."""
        turn, read = self.hear("可以"), self.source.reread

        def reread(*given):
            if self.source.posts:
                self.press()
                raise Down("multica did not answer in time", None)
            return read(*given)
        with patch.object(self.source, "reread", reread), self.assertLogs("talaria-focus", "WARNING"):
            got = answers.handle(self.focus, turn)
        self.assertEqual((self.source.posts, [r["state"] for r in self.rows()], got.get("open")), ([("LAB-1", "可以")], ["waiting"], None))
        self.assertIn("已照你的話寫回 LAB-1", self.retry()[0])
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_between_two_answers(self):
        self.notice(self.question("LAB-2"), self.question("LAB-3"))
        send = self.source.comment
        with patch.object(self.source, "comment", lambda *given: self.press() or send(*given)):
            got = self.reply("LAB-2 可以，LAB-3 不要")
        self.assertEqual((self.source.posts, len(self.rows())), ([("LAB-2", "可以")], 1))
        self.assertIn("Nothing was written for LAB-3", got["note"])


class GoOn(Case):
    def test_a_stopped_issue(self):
        """Not the word itself but a request to the one who was next, under the comment that was stopped."""
        self.notice(self.halted())
        got = self.reply("繼續")
        (code, said), = self.source.posts
        self.assertEqual(code, "LAB-1")
        self.assertIn(f"[@Cy](mention://agent/{CY})", said)
        self.assertNotIn(BEA, said)
        self.assertEqual(self.source.issues["i-LAB-1"]["comments"][-1]["parent"], self.source.issues["i-LAB-1"]["comments"][0]["id"])
        self.assertSaid(got, "Focus：", "Cy", "接續 LAB-1")

    def test_with_the_number_and_twice(self):
        self.notice(self.halted("LAB-1"), self.halted("LAB-2"))
        turn = self.hear("LAB-2 再試一次")
        answers.handle(self.focus, turn)
        answers.handle(self.focus, turn)
        self.assertEqual([code for code, _ in self.source.posts], ["LAB-2"])

    def test_nobody_can(self):
        self.notice(self.halted())
        for why, change in (("沒有連線", dict(online={"m1": True, "m2": False})),
                            ("停用", dict(people=dict(self.source.people, **{CY: dict(name="Cy", runtime="m2", archived=True)})))):
            with self.subTest(why), patch.multiple(self.source, **change):
                self.assertSaid(self.reply("繼續"), "還沒接上 LAB-1", why)
        self.assertEqual((self.source.posts, self.waits()), ([], ["LAB-1"]))

    def test_the_quota_is_simply_tried_again(self):
        """The user knows better than an old note that it was used up."""
        self.notice(self.halted())
        self.source.empty = {"m2"}
        self.assertSaid(self.reply("繼續"), "已請 Cy", "接續 LAB-1")
        self.assertEqual(len(self.source.posts), 1)

    def test_every_yes_means_go_on(self):
        for n, words in enumerate(("好", "可以", "ok", "沒問題", "繼續吧", "好，繼續", "好的，請繼續", "請繼續", "重試", "再試一次", "go", "yes"), 1):
            with self.subTest(words):
                self.notice(self.halted(f"LAB-{n}"))
                self.assertSaid(self.reply(words), f"接續 LAB-{n}")
                self.assertIn("mention://agent/", self.source.posts[-1][1])
        self.assertEqual(self.judge.asked, [])

    def test_no_does_not(self):
        self.notice(self.halted())
        self.assertSaid(self.reply("不要"), WRITTEN)
        self.assertEqual(self.source.posts, [("LAB-1", "不要")])

    def test_it_was_only_noted(self):
        """It did not arrive. The next try sends the very same request once."""
        self.notice(self.halted())
        self.source.trouble = "cut"
        with self.assertLogs("talaria-focus", "WARNING"):
            self.assertSaid(self.reply("繼續"), NOT_YET)
        self.source.trouble = ""
        self.clock.sleep(MIN)
        self.assertIn("已請 Cy 接續 LAB-1", self.retry()[0])
        self.assertEqual((len(self.source.posts), self.retry(), self.waits()), (1, [], ["LAB-1"]))
        self.assertEqual(self.source.issues["i-LAB-1"]["comments"][-1]["parent"], self.source.issues["i-LAB-1"]["comments"][0]["id"])

    def test_other_words_go_to_the_issue_as_they_are(self):
        self.notice(self.halted())
        self.judge.answer = verdict(1, "先跳過圖表，把文字做完")
        self.assertSaid(self.reply("先跳過圖表，把文字做完"), WRITTEN)
        self.assertEqual(self.source.posts, [("LAB-1", "先跳過圖表，把文字做完")])

    def test_on_a_question_it_is_an_answer(self):
        self.notice(self.question())
        self.assertSaid(self.reply("繼續"), WRITTEN, "「繼續」")
        self.assertEqual(self.source.posts, [("LAB-1", "繼續")])

    def test_it_times_out_but_the_work_went_on(self):
        """The request arrived and the agent is running, so the user must not hear that nothing was written."""
        self.notice(self.halted())
        self.source.trouble = "late"
        with self.assertLogs("talaria-focus", "WARNING"):
            self.assertSaid(self.reply("繼續"), NOT_YET)
        self.source.trouble = ""
        self.source.issues["i-LAB-1"]["runs"].append(run(self.clock.time() + 2, agent=CY))
        self.clock.sleep(MIN)
        said, = self.retry()
        self.assertEqual(len(self.source.posts), 1)
        self.assertNotIn(NOT_WRITTEN, said)


    def test_twice_before_anybody_started(self):
        """The request is there already. A second one would start the work twice, and the three-minute message would come twice."""
        self.notice(self.halted())
        self.source.starts = None
        first = self.reply("繼續")
        self.clock.sleep(30)
        second = self.reply("LAB-1 繼續")
        self.assertEqual((len(self.source.posts), second["reply"]), (1, first["reply"]))
        self.assertEqual([(r["state"], bool(r["comment"])) for r in self.rows()], [("done", True), ("done", False)])
        self.clock.sleep(answers.SOON)
        self.reply("LAB-1 繼續")
        self.assertEqual(len(self.source.posts), 2)

    def test_focus_has_just_asked_by_itself(self):
        """Its request may not have arrived yet. It is the same one that goes out, under the same key."""
        self.source.starts = None
        for n, trouble in enumerate(("cut", ""), 1):
            with self.subTest(trouble), self.focus.ledger() as led:
                item, one = led.one("SELECT * FROM items WHERE key=?", self.halted(f"LAB-{n}")), self.source.issues[f"i-LAB-{n}"]
                self.source.trouble = trouble
                with contextlib.suppress(Down):
                    self.focus.carry_on(led, item, one, item["detail"], "focus-continue:auto")
                led.save("items", key=item["key"], state="restarted")
                self.source.trouble = ""
                self.assertSaid(self.reply(f"LAB-{n} 繼續", last="早安。"), f"已請 Cy 接續 LAB-{n}")
                self.assertEqual([code for code, _ in self.source.posts], ["LAB-1", "LAB-2"][:n])
                self.assertEqual(led.one("SELECT state FROM restarts WHERE key=?", item["key"])["state"], "posted")
                self.source.keys.clear()


class NativeCard(Case):
    def test_first_question(self):
        one = self.card_asks()
        got = self.reply("可以")
        said, = self.hermes.said(one)
        self.assertIn("「可以」", said)
        self.assertSaid(got, WRITTEN, "看板卡 " + one, "已經放行")
        self.assertEqual((self.hermes.cards[one]["task"]["status"], self.waits()), ("ready", []))

    def test_second_question_is_only_noted(self):
        one = self.card_asks(again=True)
        self.assertIn("到看板放行", self.last)
        self.assertSaid(self.reply("可以"), WRITTEN, "請到看板放行")
        self.assertEqual((len(self.hermes.said(one)), self.hermes.cards[one]["task"]["status"]), (1, "triage"))
        self.assertNotIn("kanban_unblock", self.hermes.calls)

    def test_a_pull_request_link_does_not_hold_the_card_back(self):
        """Hermes keeps a card for a day when a comment holds such a link."""
        one, words = self.card_asks(), "照 https://github.com/demo/shop/pull/12 的做法，也看 http://github.com/demo/shop/pull/13/files"
        self.judge.answer = verdict(1, words)
        got = self.reply(words)
        said, = self.hermes.said(one)
        self.assertNotRegex(said, r"https?://github\.com/[^/\s]+/[^/\s]+/pull/\d+")
        self.assertIn("github.com/demo/shop/pull/12 的做法", said)
        self.assertSaid(got, "已經放行")

    def test_another_link_stays(self):
        one = self.card_asks()
        self.judge.answer = verdict(1, "看 https://demo.example.com/page")
        self.reply("看 https://demo.example.com/page")
        self.assertIn("https://demo.example.com/page", self.hermes.said(one)[0])

    def test_the_board_refuses_to_release_it(self):
        one = self.card_asks()
        self.hermes.broken = {"kanban_unblock"}
        with self.assertLogs("talaria-focus", "WARNING"):
            got = self.reply("可以")
        self.assertSaid(got, WRITTEN, "卡片還沒放行")
        self.assertNotIn("已經放行", got["reply"])
        self.judge.answer = verdict(0)
        self.assertLeftAlone(self.reply("LAB 好了嗎？"))            # the card only waits for its release
        self.hermes.broken = set()
        self.clock.sleep(MIN)
        self.assertIn("已經放行", self.retry()[0])
        self.assertEqual((len(self.hermes.said(one)), self.hermes.cards[one]["task"]["status"]), (1, "ready"))

    def test_the_words_cannot_be_left(self):
        """A card is never released without the answer on it."""
        one = self.card_asks()
        self.hermes.broken = {"kanban_comment"}
        with self.assertLogs("talaria-focus", "WARNING"):
            self.assertSaid(self.reply("可以"), NOT_YET)
        self.assertEqual(self.hermes.cards[one]["task"]["status"], "blocked")

    def test_released_on_the_board_meanwhile(self):
        one = self.card_asks()
        self.hermes.event(one, "unblocked", "ready")
        self.assertSaid(self.reply("可以"), "已經不用回了", NOT_WRITTEN)
        self.assertEqual(self.hermes.said(one), [])

    def test_the_card_asks_something_new(self):
        """An answer to the first question must not release the second one."""
        one = self.card_asks()
        self.hermes.event(one, "unblocked", "running")
        self.clock.sleep(MIN)
        self.hermes.event(one, "blocked", "blocked", kind="needs_input", reason="要用哪個寄件人？")
        self.assertSaid(self.reply("可以"), NOT_WRITTEN)
        self.assertEqual((self.hermes.said(one), self.hermes.cards[one]["task"]["status"]), ([], "blocked"))

    def test_the_card_is_gone(self):
        self.hermes.cards.pop(self.card_asks())
        self.assertSaid(self.reply("可以"), NOT_WRITTEN)

    def test_a_card_and_an_issue(self):
        self.notice(self.question())
        one = self.card_asks()
        self.assertSaid(self.reply("可以"), "2 件事在等你", one, "LAB-1", "還沒寫回")
        self.assertSaid(self.reply(one + " 可以"), "已經放行", one)
        self.assertEqual((self.source.posts, self.waits()), ([], ["LAB-1"]))

    def test_a_phone_number_is_hidden(self):
        """Hermes stores other words than those it got. The comment is there all the same, and the user knows what is missing."""
        one, words = self.card_asks(), "寄給王小姐 0912345678901"
        self.judge.answer = verdict(1, words)
        self.assertSaid(self.reply(words), WRITTEN, "被 Hermes 遮掉", "已經放行")
        self.assertEqual((len(self.hermes.said(one)), self.hermes.cards[one]["task"]["status"]), (1, "ready"))

    def test_a_hidden_number_and_a_card_that_stays_blocked(self):
        """The next tries only release. The words are never left twice, although they cannot be found by comparing."""
        one, words = self.card_asks(), "寄給王小姐 0912345678901"
        self.judge.answer, self.hermes.broken = verdict(1, words), {"kanban_unblock"}
        with self.assertLogs("talaria-focus", "WARNING"):
            self.reply(words)
            self.retry()
        self.hermes.broken = set()
        self.assertIn("已經放行", self.retry()[0])
        self.assertEqual(len(self.hermes.said(one)), 1)

    def test_a_card_that_cannot_be_read(self):
        """That is not the same as a question that is over."""
        self.card_asks()
        self.hermes.broken = {"kanban_show"}
        with self.assertLogs("talaria-focus", "WARNING"):
            self.assertSaid(self.reply("可以"), NOT_YET)
        self.hermes.broken = set()
        self.assertIn("已經放行", self.retry()[0])


    def test_the_words_are_there_but_the_card_cannot_be_read(self):
        """The board did take them, so nobody may be told to say it again."""
        one, real, shows = self.card_asks(), self.hermes.tool, []

        def tool(name, args):
            shows.append(name)
            return json.dumps(dict(error="database is locked")) if shows.count("kanban_show") == 2 and name == "kanban_show" else real(name, args)
        self.ctx.dispatch_tool = tool
        with self.assertLogs("talaria-focus", "WARNING"):
            got = self.reply("可以")
        self.assertSaid(got, WRITTEN, "卡片還沒放行")
        self.assertIn("已經放行", self.retry()[0])
        self.assertEqual(len(self.hermes.said(one)), 1)

    def test_the_same_word_twice_within_a_minute(self):
        """The comment that stands there is the answer to the first question."""
        one = self.card_asks()
        self.reply("可以")
        self.clock.sleep(30)
        self.hermes.event(one, "block_loop_detected", "triage", kind="needs_input", reason="真的要寄給全部 200 人嗎？", limit=2)
        self.told(one)
        self.clock.sleep(8)
        self.assertSaid(self.reply("可以"), WRITTEN)
        self.assertEqual(len(self.hermes.said(one)), 2)

    def test_an_old_comment_with_the_same_words(self):
        """It is older than the question, so it answers something else, whoever has left it."""
        one = self.card_asks(comments=[dict(author="default", body="使用者在對話裡回答：「可以」", created_at=int(NOW - 7200))])
        self.assertSaid(self.reply("可以"), WRITTEN)
        self.assertEqual(len(self.hermes.said(one)), 2)

    def test_the_same_word_twice_within_a_second(self):
        """Hermes counts in seconds, so only the other row tells that the comment is taken."""
        one = self.card_asks()
        self.reply("可以")
        self.hermes.event(one, "block_loop_detected", "triage", kind="needs_input", reason="真的要寄給全部 200 人嗎？", limit=2)
        self.told(one)
        self.reply("可以")
        self.assertEqual(len(self.hermes.said(one)), 2)

    def test_another_answer_while_it_waits_for_its_release(self):
        """The first answer stands on the card, and only the user can release it. A new one that names the card still counts."""
        one = self.card_asks()
        self.reply("可以")
        self.hermes.event(one, "block_loop_detected", "triage", kind="needs_input", reason="真的要寄給全部 200 人嗎？", limit=2)
        self.told(one)
        self.reply("可以")
        self.assertSaid(self.reply(f"{one} 不要", last="早安。"), WRITTEN)
        self.assertIn("不要", self.hermes.said(one)[-1])
        self.assertEqual(self.reply("可以", last="早安。"), {})

    def test_a_second_question_that_nobody_has_shown(self):
        """The card went on and is blocked again. A number answers the question in the chat, not that one."""
        one = self.card_asks()
        self.hermes.event(one, "unblocked", "running")
        self.clock.sleep(MIN)
        self.hermes.event(one, "blocked", "blocked", kind="needs_input", reason="要用哪個寄件人？")
        with self.focus.ledger() as led:
            card = self.focus.boards(led).show("main", one)
            self.focus.engine(led).follow(one, card, rules.judge_card(card, self.clock.time()), self.clock.time())
        got = self.reply(one + " 可以", last="早安。")
        self.assertSaid(got, "後來又有新的留言", "要用哪個寄件人？")
        self.assertEqual(self.hermes.said(one), [])
        self.plugin(got["reply"])
        self.assertSaid(self.reply("可以"), "已經放行")


class NotSeen(Case):
    """An answer belongs to the question that the user saw."""

    def follow(self, code="LAB-1"):
        """What a pass of the worker notes, without telling anybody."""
        one = self.source.issues["i-" + code]
        with self.focus.ledger() as led:
            work = self.focus.engine(led)
            work.follow(one["id"], one, rules.judge(one, self.clock.time(), ME), self.clock.time())
            for item in led.open_items(one["id"]):
                led.save("items", key=item["key"], body=self.focus.words(one, item["detail"]))
                return item["key"]

    def outage(self, words):
        """The answer waits for Multica. Meanwhile the agent asks once more, and the worker tells that first."""
        self.notice(self.question(words="要刪掉舊的備份嗎？"))
        self.source.down = True
        with self.assertLogs("talaria-focus", "WARNING"):
            self.reply("可以")
        self.clock.sleep(MIN)
        self.asks_again(words)
        self.source.down = False
        self.notice(self.follow())

    def test_another_question_was_told_before_the_answer_got_through(self):
        self.outage("要直接刪掉正式資料庫嗎？")
        said, = self.retry()
        self.assertEqual((self.source.posts, [r["state"] for r in self.rows()], self.waits()), ([], ["newer"], ["LAB-1"]))
        self.assertIn("「可以」還沒寫回", said)

    def test_the_same_question_was_only_asked_again(self):
        self.outage("要刪掉舊的備份嗎？？")
        self.assertIn(WRITTEN, self.retry()[0])
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_the_newer_one_was_on_its_way_when_multica_went_down(self):
        self.notice(self.question())
        self.clock.sleep(MIN)
        self.asks_again()
        shown = self.last
        key = self.follow()
        self.notice(key)
        with self.focus.ledger() as led:
            led.db.execute("UPDATE notices SET woken=NULL WHERE id=2")
        self.source.down = True
        with self.assertLogs("talaria-focus", "WARNING"):
            self.assertSaid(self.reply("可以", last=self.plugin(shown)), NOT_YET)
        self.source.down = False
        self.assertIn("後來又有新的留言", self.retry()[0])
        self.assertEqual(self.source.posts, [])

    def test_a_number_and_a_question_nobody_has_shown(self):
        self.notice(self.question(words="要刪掉舊的備份嗎？"))
        one = self.source.issues["i-LAB-1"]
        self.clock.sleep(MIN)
        one.update(status="in_progress", since=self.clock.time())
        self.follow()
        self.known()
        self.clock.sleep(MIN)
        self.asks_again("要直接刪掉正式資料庫嗎？")
        one.update(status="blocked", since=self.clock.time())
        self.follow()
        got = self.reply("LAB-1 可以")
        self.assertEqual(self.source.posts, [])
        self.assertSaid(got, "後來又有新的留言", "正式資料庫")
        with self.focus.ledger() as led:
            item, = led.open_items()
            self.assertEqual((item["state"], item["chat"], item["shown"]["comment"]), ("told", CHAT, item["detail"]["comment"]))
        self.plugin(got["reply"])
        self.assertSaid(self.reply("可以"), WRITTEN)

    def test_a_newer_one_was_told_in_another_chat(self):
        """This chat has shown the question before it, so the words are not for the one that was only asked over there."""
        self.notice(self.question(words="要刪掉舊的備份嗎？"))
        self.asks_again()
        self.assertSaid(self.reply("LAB-1 可以", chat=OTHER, last="早安。"), "後來又有新的留言", "要用哪一種顏色？")
        self.clock.sleep(MIN)
        new = self.asks_again("要直接刪掉正式資料庫嗎？")
        self.notice(self.follow())
        self.assertSaid(self.reply("LAB-1 可以", chat=OTHER, last="早安。"), "後來又有新的留言", "正式資料庫")
        self.assertEqual(self.source.posts, [])
        self.assertSaid(self.reply("LAB-1 可以", chat=OTHER, last="早安。"), WRITTEN)
        self.assertEqual(self.source.issues["i-LAB-1"]["comments"][-1]["parent"], new)

    def test_the_notice_of_the_newer_one_was_not_heard(self):
        """It is made, but waits behind a long turn or got lost. Then the user has only seen the older one."""
        self.notice(self.question(words="要刪掉舊的備份嗎？"))
        shown = self.last
        self.clock.sleep(MIN)
        self.settle()
        self.follow()
        self.clock.sleep(MIN)
        new = self.asks_again("要直接刪掉正式資料庫嗎？")
        self.notice(self.follow())
        self.assertEqual(len(self.rows("SELECT key FROM items")), 2)
        with self.focus.ledger() as led:
            led.db.execute("UPDATE notices SET woken=NULL WHERE id=2")
        for chat, last in ((OTHER, "早安。"), (CHAT, self.plugin(shown))):
            with self.subTest(last[:4]):
                got = self.reply("LAB-1 可以", chat=chat, last=last)
                self.assertSaid(got, "後來又有新的留言", "正式資料庫")
                self.assertEqual(self.source.posts, [])
                with self.focus.ledger() as led:
                    item, = led.open_items()
                    led.save("items", key=item["key"], state="sent", chat=CHAT)
        with self.focus.ledger() as led:
            led.db.execute("UPDATE notices SET woken=?", (NOW,))
        self.assertSaid(self.reply("LAB-1 可以"), WRITTEN)                      # by now it was heard
        self.assertEqual(self.source.issues["i-LAB-1"]["comments"][-1]["parent"], new)

    def test_what_stands_on_the_screen_was_heard(self):
        """A receipt showed it here, while the worker was just sending it to another chat."""
        self.notice(self.question(words=OPTIONS))
        with self.focus.ledger() as led:
            led.db.execute("UPDATE notices SET woken=NULL")
        self.assertSaid(self.reply("可以"), WRITTEN)

    def test_a_new_question_after_an_answer_in_the_first_minutes(self):
        """The older one was never told, but the user knew it. The same words again are not for the new one."""
        self.question()
        with self.focus.ledger() as led:
            led.db.execute("UPDATE items SET state='new', chat=NULL")
        self.assertSaid(self.reply("LAB-1 可以"), WRITTEN)
        self.clock.sleep(MIN)
        one = self.source.issues["i-LAB-1"]
        one.update(status="in_progress", since=self.clock.time())
        self.follow()
        self.clock.sleep(MIN)
        self.asks_again("要直接刪掉正式資料庫嗎？")
        one.update(status="blocked", since=self.clock.time())
        self.follow()
        self.assertSaid(self.reply("LAB-1 可以"), "後來又有新的留言", "正式資料庫")
        self.assertEqual(len(self.source.posts), 1)

    def test_the_first_question_of_an_issue(self):
        """It may be answered by its number before it was told."""
        self.question()
        self.assertSaid(self.reply("LAB-1 可以", last="早安。"), WRITTEN)


class OwnWords(Case):
    """Short words are meant for the plugin only when nothing but its own text stands in the last message."""

    def setUp(self):
        super().setUp()
        self.shown = self.notice(self.question())
        self.judge.answer = verdict(0)

    def test_a_question_of_the_assistant_next_to_the_notice(self):
        for last in ("**準備好了**\n\n要我先把草稿寄給全部的人嗎？\n\n" + self.shown, self.shown + "\n\n找到三家。要我訂第一家嗎？"):
            for words in ("好", "好，寄吧"):
                with self.subTest(last[:9], words=words):
                    got = self.reply(words, last=last)
                    self.assertLeftAlone(got)
                    self.assertEqual([i["code"] for i in got["open"]], ["LAB-1"])
                    seen = self.judge.asked[-1].split("The assistant's last message:\n")[1].split("\n\nThe message:")[0]
                    self.assertEqual(seen, last.replace(self.shown, "").strip())

    def test_the_assistant_repeats_the_heading(self):
        self.assertLeftAlone(self.reply("好", last="**LAB-1 在等你決定：第 LAB-1 件工作**\n\n週報要用哪一種排法。\n\n星期五有一個會。要我幫你取消嗎？"))

    def test_what_the_check_is_told(self):
        """The short sentence only when it is true. A receipt shows no question, so it is given in full."""
        self.reply("看起來不錯耶")
        self.assertIn("(It only showed the questions marked as just shown.)", self.judge.asked[-1])
        self.reply("看起來不錯耶", last=self.plugin(text.recorded(item("LAB-9"), "跟 LAB-1 一樣", "")))
        self.assertNotIn("It only showed", self.judge.asked[-1])
        self.assertIn("寫回 LAB-9", self.judge.asked[-1])
        self.assertIn("Question 1 (shown earlier): LAB-1", self.judge.asked[-1])


class Numbered(Case):
    """The user answers with the numbers of the notice."""

    def setUp(self):
        super().setUp()
        self.notice(self.question("LAB-10", "預算要多少？"))
        self.notice(self.question("LAB-1"), self.question("LAB-2", "上線時間？\n\n① 今天\n② 下週一早上"))

    def test_short_answers(self):
        for n, words in enumerate(("1 可以，2 不要", "1. 可以\n2. 不要", "1：可以；2：不要", "2 不要，1 可以")):
            with self.subTest(words):
                one, two = f"LAB-{20 + n}", f"LAB-{40 + n}"
                self.notice(self.question(one), self.question(two))
                self.source.posts.clear()
                got = self.reply(words)
                self.assertEqual((sorted(self.source.posts), got["reply"].count(WRITTEN)), ([(one, "可以"), (two, "不要")], 2))
        self.assertEqual(self.judge.asked, [])

    def test_one_answer_for_both_and_one_for_one(self):
        self.reply("1、2 都可以")
        self.assertEqual(self.source.posts, [("LAB-1", "都可以"), ("LAB-2", "都可以")])
        self.notice(self.question("LAB-3"), self.question("LAB-4"))
        self.reply("2 可以")
        self.assertEqual(self.source.posts[2:], [("LAB-4", "可以")])

    def test_a_bare_number(self):
        """A matter, or a choice of one of them?"""
        for words in ("2", "2.", "1、2", "３"):
            with self.subTest(words):
                self.assertSaid(self.reply(words), NOT_YET, "\n1. LAB-1", "\n2. LAB-2")
        self.assertEqual((self.source.posts, self.judge.asked), ([], []))

    def test_a_bare_number_below_a_quotation(self):
        """The quotation says which matter, so the number is a choice."""
        self.assertSaid(self.reply("> ② 下週一早上\n\n2"), WRITTEN)
        self.assertEqual([code for code, _ in self.source.posts], ["LAB-2"])

    def test_the_check_gets_the_numbers_on_the_screen(self):
        self.judge.answer = verdict(2, "用下週一早上那個")
        got = self.reply("用下週一早上那個")
        self.assertRegex(self.judge.asked[0], r"(?s)^Question 1 \(just shown\): LAB-1 .*Question 2 \(just shown\): LAB-2 .*Question 3 \(shown earlier\): LAB-10 ")
        self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([("LAB-2", "用下週一早上那個")], ["LAB-1"]))

    def test_a_number_that_is_none_of_them(self):
        self.judge.answer = verdict(0)
        for words in ("2 點開會可以嗎", "1.5 倍可以", "3 可以"):
            with self.subTest(words):
                self.assertLeftAlone(self.reply(words))

    def test_only_behind_the_notice_itself(self):
        self.assertEqual((self.reply("1 可以，2 不要", last="要我先做哪一個？\n1. 早餐\n2. 午餐"), self.source.posts), ({}, []))


class Places(Case):
    """The numbers of the last list, and what else a digit may be."""

    def many(self, *numbers, words=OPTIONS):
        """One notice with these issues, which are its numbers 1, 2 and so on."""
        self.source.posts.clear(), self.judge.asked.clear()
        return self.notice(*(self.question(f"LAB-{n}", words) for n in numbers))

    def assertWrites(self, words, *posts, **more):
        self.source.posts.clear()
        got = self.says(words, **more)
        self.assertEqual(([(int(code[4:]), said) for code, said in self.source.posts], self.judge.asked), (list(posts), []))
        return got

    def test_one_after_the_other(self):
        """The receipt of the first one does not make the second one the first."""
        self.many(1, 2, 3)
        self.assertWrites("1 可以", (1, "可以"))
        self.assertWrites("2 不要", (2, "不要"))
        self.assertWrites("3 可以", (3, "可以"))
        self.assertWrites("第二件不要，第三件可以")                           # both were answered
        self.assertEqual(self.reply("1 不要"), dict(open=[]))

    def test_the_words_for_a_place(self):
        for n, form in enumerate(("第二件不要，第三件可以", "第2件不要，第 3 件可以", "第二項不要、第三題可以", "第二則：不要；第三張：可以", "那第二件不要，第三件可以"), 1):
            with self.subTest(form):
                self.many(10 * n, 10 * n + 1, 10 * n + 2)
                self.assertWrites(form, (10 * n + 1, "不要"), (10 * n + 2, "可以"))

    def test_how_people_write_numbers(self):
        for n, form in enumerate(("1 好 2 不要", "1. 好 2. 不要", "1可以 2不要", "1) 可以 2) 不要", "1.可以 2.不要", "1 可以/2 不要", "1，可以；2，不要"), 1):
            with self.subTest(form):
                self.many(10 * n, 10 * n + 1)
                self.assertWrites(form, (10 * n, "好" if "好" in form else "可以"), (10 * n + 1, "不要"))
        for n, form in enumerate(("1 和 2 都可以", "1跟2都可以", "1,2 都可以", "1 & 2 都可以", "1 / 2 都可以", "1 與 2 都可以"), 11):
            with self.subTest(form):
                self.many(10 * n, 10 * n + 1)
                self.assertWrites(form, (10 * n, "都可以"), (10 * n + 1, "都可以"))

    def test_also(self):
        self.many(1, 2, 3)
        self.assertWrites("1 可以，2 也可以，3 也不要", (1, "可以"), (2, "也可以"), (3, "也不要"))

    def test_the_list_which_one(self):
        """It has numbers of its own, and they replace those of the notice."""
        self.many(0)
        self.many(1, 2, 3)
        self.assertWrites("1 可以", (1, "可以"))
        got = self.says("可以", last=self.notice(*(i["key"] for i in self.rows("SELECT key FROM items WHERE state<>'closed' AND code<>'LAB-0' ORDER BY code"))))
        self.assertIn("\n1. LAB-2 ", got["reply"])
        self.assertIn("\n2. LAB-3 ", got["reply"])
        self.assertWrites("第一件可以", (2, "可以"))
        self.assertWrites("2 不要", (3, "不要"))

    def test_a_number_never_moves_on(self):
        self.many(1, 2, 3)
        self.known("LAB-1")
        self.assertSaid(self.assertWrites("1 可以"), "LAB-1 那一題已經不用回了")
        self.assertWrites("2 可以", (2, "可以"))

    def test_the_question_that_took_its_place(self):
        """As with the issue number: the newer one is shown first."""
        self.many(1, 2)
        self.clock.sleep(MIN)
        self.asks_again()
        self.assertSaid(self.assertWrites("1 可以"), "後來又有新的留言", "要用哪一種顏色？")

    def test_a_single_notice_does_not_change_them(self):
        self.many(1, 2, words="要寄給客戶嗎？")
        self.notice(self.question("LAB-3", "要上線嗎？"))
        self.assertWrites("2 不要", (2, "不要"))
        self.notice(self.question("LAB-4"))                                     # it has options 1 and 2 itself
        self.assertWrites("2", (4, "2"))

    def test_the_option_of_a_matter(self):
        """Behind a colon the digit is an option, and issue numbers and places never stand together."""
        options = "哪一種？\n\n1. 甲\n2. 乙\n3. 丙"
        for n, (form, *said) in enumerate((("LAB-{}：3，LAB-{} 可以", "3", "可以"), ("1：3，2 可以", "3", "可以"), ("LAB-{}：3\nLAB-{} 不要", "3", "不要"), ("LAB-{}：2", "2"), ("LAB-{} 2", "2")), 1):
            with self.subTest(form):
                self.many(10 * n, 10 * n + 1, 10 * n + 2, words=options)
                self.assertWrites(form.format(10 * n, 10 * n + 1), *zip((10 * n, 10 * n + 1), said))

    def test_an_issue_number_and_a_digit(self):
        self.judge.answer = lambda prompt: verdict(1, prompt.split("The message:\n")[1])
        for n, (form, said) in enumerate((("可以，LAB-{}，2 不要", "可以，LAB-{}，2 不要"), ("LAB-{} 可以，2 點前給我", "可以，2 點前給我"), ("LAB-{}：2，謝謝", "2，謝謝"), ("LAB-{} 可以，2 不要", "可以，2 不要")), 1):
            with self.subTest(form):
                self.many(10 * n, 10 * n + 1)
                self.reply(form.format(10 * n))
                self.assertEqual(self.source.posts, [(f"LAB-{10 * n}", said.format(10 * n))])
                self.assertIn("named question 1 directly", self.judge.asked[0])

    def test_one_two_may_be_option_two(self):
        self.many(1, 2)
        got = self.assertWrites("1 2 都可以")
        self.assertEqual([i["code"] for i in got["open"]], ["LAB-1", "LAB-2"])

    def test_a_digit_that_is_no_address(self):
        self.many(1, 2, 3)
        self.judge.answer = verdict(0)
        for words in ("2 點開會可以嗎", "2個都可以", "1.5 倍可以", "3/1 可以", "1-3 都可以", "1～3 都可以", "1 到 3 都可以", "12:30 可以", "2% 就好了吧", "第二個可以", "第 2 版可以", "v2 可以",
                      "1,000 可以", "ABC-2 可以", "https://demo.example.com/2 可以", "2026 年可以", "我覺得 2 可以", "用 2 可以嗎"):
            with self.subTest(words):
                self.judge.asked.clear(), self.source.posts.clear()
                got = self.reply(words)
                self.assertEqual((self.source.posts, len(self.judge.asked), len(got["open"])), ([], 1, 3))
                self.assertNotIn("The person named", self.judge.asked[0])

    def test_one_number_and_longer_words(self):
        self.many(1, 2)
        self.judge.answer = verdict(2, "用日期排")
        got = self.reply("2 用日期排，字大一點")
        self.assertRegex(self.judge.asked[0], r"^Question 2 \(just shown\): LAB-2 ")
        self.assertIn("The person named question 2 directly (2)", self.judge.asked[0])
        self.assertEqual((self.source.posts, got["open"]), ([("LAB-2", "用日期排，字大一點")], []))

    def test_words_of_the_assistant_next_to_the_notice(self):
        """Then a number may be one of the assistant's."""
        shown = self.many(1, 2)
        self.judge.answer = verdict(0)
        self.assertLeftAlone(self.reply("1 可以，2 不要", last="1. 早餐\n2. 午餐\n\n" + shown))
        self.assertRegex(self.judge.asked[0], r"(?s)^Question 1 \(just shown\): LAB-1 .*Question 2 \(just shown\): LAB-2 ")

    def test_finished_work_in_the_list(self):
        """Nothing can be answered there. The assistant hears of it."""
        self.source.posts.clear()
        self.notice(self.noticed(issue("LAB-1", "done", since=NOW - 400, title="週報")), self.question("LAB-2"))
        got = self.assertWrites("1 好，2 可以", (2, "可以"))
        self.assertIn("Nothing was written for LAB-1", got["note"])

    def test_the_same_message_again(self):
        self.many(1, 2)
        turn = self.hear("1 可以，2 不要")
        self.assertEqual(answers.handle(self.focus, turn)["reply"], answers.handle(self.focus, turn)["reply"])
        self.assertEqual((len(self.source.posts), [r["submission"].partition(":")[2] for r in self.rows()]), (2, ["1", "2"]))

    def test_only_two_or_more_have_numbers(self):
        self.many(1, 2, words="要上線嗎？")
        self.settle("LAB-1")
        self.assertIn("\n- LAB-2 ", self.says("可以")["reply"])
        self.assertWrites("2 可以", (2, "可以"))                                # still the number of the notice


class OneAfterTheOther(Case):
    """A question stands right above, and an older one of this chat is still open. Nobody knows which one a short answer is for."""

    LETTERS = "要用哪一種？\n\nA. 日期\nB. 專案名稱"

    def two(self, one="週報要寄給誰？", other="檔名要用哪一種？"):
        self.notice(self.question("LAB-1", one))
        self.notice(self.question("LAB-2", other))

    def assertAsked(self, got, first="LAB-2", second="LAB-1"):
        self.assertRegex(got["reply"], rf"(?s)2 件事在等你.*還沒寫回.*\n1\. {first} .*\n2\. {second} ")
        self.assertEqual((self.source.posts, self.judge.asked), ([], []))

    def test_a_plain_word_may_be_for_either(self):
        self.two()
        for words in ("可以", "好", "不要", "繼續", "OK"):
            with self.subTest(words):
                self.assertAsked(self.reply(words))
        self.says("可以")
        self.reply("2 可以")
        self.assertEqual(self.source.posts, [("LAB-1", "可以")])

    def test_whatever_was_said_in_between(self):
        self.notice(self.question("LAB-1", "週報要寄給誰？"))
        self.assertEqual(self.reply("今天天氣如何？", last="早安"), {})
        self.notice(self.question("LAB-2", "檔名要用哪一種？"))
        self.assertAsked(self.reply("可以"))

    def test_one_is_over_since_it_was_asked_about(self):
        """The list stands right above. The user hears which one is over, and is asked about the rest."""
        self.two()
        self.says("可以")
        self.settle("LAB-2")
        self.known("LAB-2")
        self.assertSaid(self.says("好"), "LAB-2 那一題已經不用回了", "還有這件在等你", "- LAB-1 ")
        self.assertEqual((self.source.posts, self.judge.asked), ([], []))

    def test_words_for_both(self):
        """What was written to the last one only would leave the other one waiting, and nobody would say so."""
        self.two()
        for words in ("兩個都可以", "这两个都可以", "2 個都好", "兩張都先不要", "全部都可以", "都要", "Both are fine", "兩個都可以，標題放大一點", "都沒問題", "都ok", "都 OK", "全都可以", "通通可以"):
            with self.subTest(words):
                self.assertAsked(self.reply(words))
        self.settle("LAB-1")
        self.known("LAB-1")
        self.judge.answer = verdict(1, "兩個都可以")                              # one question about two things
        self.reply("兩個都可以")
        self.assertEqual(self.source.posts, [("LAB-2", "兩個都可以")])

    def test_all_of_them_are_over(self):
        """Whatever the short answer meant, the user has to hear that nothing was written."""
        for words in ("可以", "都可以", "1"):
            with self.subTest(words):
                self.source.posts.clear()
                self.notice(self.question("LAB-1"), self.question("LAB-2"))
                self.settle("LAB-1")
                self.settle("LAB-2")
                said = self.reply(words)["reply"]
                self.assertEqual(self.source.posts, [])
                self.assertIn(NOT_WRITTEN, said)
                self.assertIn("LAB-1", said)
                self.assertIn("LAB-2", said)

    def test_only_one_of_them_offers_that(self):
        self.two(other=self.LETTERS)
        self.reply("A")
        self.assertEqual((self.source.posts, self.judge.asked), ([("LAB-2", "A")], []))

    def test_only_the_older_one_offers_it(self):
        """The newest one may have its options in a preview, where nobody can see them from here."""
        self.two(self.LETTERS)
        self.assertAsked(self.reply("A"))

    def test_both_offer_it(self):
        self.two(self.LETTERS, self.LETTERS)
        self.assertAsked(self.reply("A"))

    def test_two_stops(self):
        self.notice(self.halted("LAB-1"))
        self.notice(self.halted("LAB-2"))
        self.assertAsked(self.reply("繼續"))

    def test_one_message_with_both(self):
        self.notice(self.question("LAB-1"), self.question("LAB-2", self.LETTERS))
        self.assertAsked(self.reply("選 B"), "LAB-1", "LAB-2")

    def test_the_words_to_go_on(self):
        self.notice(self.question("LAB-1"))
        self.notice(self.halted("LAB-2"))
        for words in ("可以", "好，可以"):
            self.assertAsked(self.reply(words))
        self.reply("繼續")                                                      # what the newest message asks for
        self.assertEqual([code for code, _ in self.source.posts], ["LAB-2"])

    def test_the_words_to_go_on_may_be_an_answer(self):
        self.notice(self.halted("LAB-3"))
        self.notice(self.question("LAB-4", "第一階段好了，要繼續嗎？"))
        self.assertAsked(self.reply("繼續"), "LAB-4", "LAB-3")

    def test_one_that_is_named(self):
        for n, (which, words) in enumerate(((0, "繼續"), (0, "可以"), (1, "繼續"), (1, "可以"))):
            codes = [f"LAB-{2 * n + 1}", f"LAB-{2 * n + 2}"]
            with self.subTest(which=which, words=words):
                self.source.posts.clear()
                self.notice(self.question(codes[0]))
                self.notice(self.question(codes[1]))
                self.reply(f"{codes[which]} {words}")
                self.assertEqual(self.source.posts, [(codes[which], words)])

    def test_one_that_is_quoted(self):
        for code in ("LAB-1", "LAB-2"):
            with self.subTest(code):
                self.source.posts.clear()
                first = self.notice(self.question("LAB-1", "週報要寄給誰？"))
                second = self.notice(self.question("LAB-2", "檔名要用哪一種？"))
                quote = "\n".join("> " + line for line in dict(zip(("LAB-1", "LAB-2"), (first, second)))[code].splitlines())
                self.reply(quote + "\n\n可以")
                self.assertEqual([one for one, _ in self.source.posts], [code])

    def test_both_are_quoted(self):
        """The newest one alone asks for these words, but the user has pointed at both."""
        first = self.notice(self.question("LAB-1"))
        second = self.notice(self.halted("LAB-2"))
        quote = "\n".join("> " + line for line in (first + "\n" + second).splitlines() if line.strip())
        self.assertAsked(self.reply(quote + "\n\n繼續"), "LAB-1", "LAB-2")

    def test_the_newest_is_over(self):
        """Whether the worker has seen that yet or not."""
        for n, known in enumerate((True, False)):
            with self.subTest(known):
                one, two = f"LAB-{2 * n + 1}", f"LAB-{2 * n + 2}"
                self.notice(self.question(one))
                self.notice(self.question(two))
                self.settle(two)
                if known:
                    self.known(two)
                got = self.reply("可以")
                self.assertSaid(got, two + " 那一題已經不用回了", f"還有這件在等你，不確定你回的是不是它，所以還沒寫回：\n- {one} ")
                self.assertEqual(self.source.posts, [])
                self.settle(one), self.known(one)

    def test_the_older_one_is_over(self):
        for n, known in enumerate((True, False)):
            with self.subTest(known):
                self.source.posts.clear()
                one, two = f"LAB-{2 * n + 1}", f"LAB-{2 * n + 2}"
                self.notice(self.question(one))
                self.notice(self.question(two))
                self.settle(one)
                if known:
                    self.known(one)
                self.reply("可以")
                self.assertEqual(self.source.posts, [(two, "可以")])

    def test_the_older_one_is_answered_and_on_its_way(self):
        self.notice(self.question("LAB-1"))
        self.source.down = True
        self.reply("可以")
        self.source.down = False
        self.notice(self.question("LAB-2"))
        self.reply("好")
        self.assertEqual(self.source.posts, [("LAB-2", "好")])

    def test_an_older_one_that_was_only_listed_or_waits_elsewhere(self):
        """This chat has not shown them, so nobody means them with a bare word."""
        self.question("LAB-1"), self.notice(self.question("LAB-3"), chat=OTHER)
        self.notice(self.question("LAB-2"))
        self.reply("可以")
        self.assertEqual(self.source.posts, [("LAB-2", "可以")])

    def test_a_sentence(self):
        """Longer words go to the check, and to the newest question first of all."""
        self.two()
        self.judge.answer = verdict(1, "用日期開頭")
        got = self.reply("用日期開頭")
        self.assertRegex(self.judge.asked[0], r"(?s)^Question 1 \(just shown\): LAB-2 .*Question 2 \(shown earlier\): LAB-1 ")
        self.assertEqual((self.source.posts, got["open"]), ([("LAB-2", "用日期開頭")], []))

    def test_no_answer_at_all(self):
        self.two()
        got = self.reply("今天天氣如何？")
        self.assertLeftAlone(got)
        self.assertEqual([i["code"] for i in got["open"]], ["LAB-2"])

    def test_the_older_one_stands_in_a_condition(self):
        for n, form in enumerate(("可以，但先等 {} 定案", "可以，但先等 {}", "可以，做法參考 {}")):
            with self.subTest(form):
                self.judge.asked.clear(), self.source.posts.clear()
                one, two = f"LAB-{2 * n + 1}", f"LAB-{2 * n + 2}"
                self.notice(self.question(one, "週報要寄給誰？"))
                self.notice(self.question(two, "檔名要用哪一種？"))
                words = form.format(one)
                self.judge.answer = verdict(1, words)
                got = self.reply(words)
                self.assertRegex(self.judge.asked[0], rf"^Question 1 \(just shown\): {two} ")
                self.assertNotIn("directly", self.judge.asked[0])
                self.assertNotIn(one + " 在等你決定", self.judge.asked[0])
                self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([(two, words)], [one]))

    def test_the_rest_may_be_for_the_older_one(self):
        """What is left goes to the assistant, and the user hears that the older one still waits. Without a rest there is nothing to say about it."""
        self.two()
        self.judge.answer = verdict(1, "檔名用日期開頭", True)
        got = self.reply("寄給主管就好，檔名用日期開頭")
        self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([("LAB-2", "檔名用日期開頭")], ["LAB-1"]))
        self.settle("LAB-2"), self.known("LAB-2")
        self.notice(self.question("LAB-3", "標題要用哪一種？"))
        self.judge.answer = verdict(1, "標題用專案名稱")
        self.assertEqual(self.reply("標題用專案名稱")["open"], [])

    def test_a_receipt_came_last(self):
        """"好" may just as well acknowledge that."""
        self.notice(self.question("LAB-1"))
        self.plugin("Focus：LAB-9 已經開工。")
        self.assertEqual((self.reply("好"), self.source.posts), ({}, []))

    def test_the_numbers_of_the_newest_list_count(self):
        self.notice(self.question("LAB-9", "週報要寄給誰？"))
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        self.reply("1 可以，2 不要")
        self.assertEqual(self.source.posts, [("LAB-1", "可以"), ("LAB-2", "不要")])


class Digits(Case):
    """Issue numbers of three digits or more, written without what stands in front of them."""

    def setUp(self):
        super().setUp()
        self.judge.answer = agrees

    def two(self):
        self.source.posts.clear(), self.judge.asked.clear()
        self.count += 1
        one, other = f"LAB-{7000 + 2 * self.count}", f"LAB-{7001 + 2 * self.count}"
        self.notice(self.question(one), self.question(other))
        return one[4:], other[4:]

    def test_one(self):
        for words, said in (("{} 可以", "可以"), ("#{} 可以", "可以"), ("{}可以", "可以"), ("{} 號可以", "可以"), ("{}：不要", "不要"), ("好，{} 可以", "好，{} 可以"), ("不要 {}", "不要"),
                            ("{} 標題太小了，放大一點", "標題太小了，放大一點"), ("{} 這張先不要上線", "這張先不要上線")):
            with self.subTest(words):
                one, other = self.two()
                self.assertSaid(self.reply(words.format(one)), "寫回 LAB-" + one)
                self.assertEqual([(code[4:], text_) for code, text_ in self.source.posts], [(one, said.format(one))])
                self.assertIn("LAB-" + other, self.waits())

    def test_several(self):
        for words, said in (("{}、{} 都可以", ("都可以", "都可以")), ("{} {} 可以", ("可以", "可以")), ("LAB-{}、{}可以", ("可以", "可以")), ("{}～{} 可以", ("可以", "可以")),
                            ("{} 可以，{} 不要", ("可以", "不要")), ("LAB-{} 可以，{} 不要", ("可以", "不要")), ("{}號可以，{}號不要", ("可以", "不要"))):
            with self.subTest(words):
                one, other = self.two()
                self.reply(words.format(one, other))
                self.assertEqual([(code[4:], text_) for code, text_ in self.source.posts], [(one, said[0]), (other, said[1])])

    def test_in_another_chat(self):
        """Only the number tells what is meant there. In an ordinary message it costs one check, and the user hears that nothing was written."""
        one, _ = self.two()
        self.assertSaid(self.reply(f"{one} 可以", last="早安", chat=OTHER), WRITTEN)
        one, _ = self.two()
        self.judge.answer = verdict(0)
        got = self.reply(f"{one} 現在做到哪了？", last="早安", chat=OTHER)
        self.assertLeftAlone(got)
        self.assertEqual([i["code"] for i in got["open"]], ["LAB-" + one])

    def test_what_is_no_issue_number(self):
        one, _ = self.two()
        self.settle("LAB-" + _), self.known("LAB-" + _)
        for words in ("預算 {} 元就好", "用 {}% 的寬度", "放到 https://x.example/{}", "版本 1.{} 就好", "{}.5 就好", "{} 年的資料也要", "A{} 那個", "{}px 就好", "999 可以", "$ {} 以內"):
            with self.subTest(words):
                with self.focus.ledger() as led:
                    turn = answers.waiting(led, OTHER, words.format(one), "早安")
                self.assertEqual((turn or {}).get("named", []), [])

    def test_one_that_focus_does_not_know(self):
        """It is close to a known number, so it is an issue and no answer to what was just shown."""
        one, other = self.two()
        for words in ("{} 可以", "#{} 不要", "{}：可以", "好，{} 可以", "{} 那張先不要"):
            with self.subTest(words):
                got = self.reply(words.format(int(other) + 77))
                self.assertLeftAlone(got)
                self.assertEqual([i["code"][4:] for i in got["open"]], [one, other])
        self.assertEqual(self.judge.asked, [])
        self.reply(f"{one} 可以，{int(one) + 77} 不要")
        self.assertEqual(self.source.posts, [("LAB-" + one, "可以")])

    def test_a_large_figure_is_an_answer(self):
        self.notice(self.question("LAB-7801", "預算要抓多少？"))
        self.reply("3000 就好")
        self.assertEqual(self.source.posts, [("LAB-7801", "3000 就好")])

    def test_a_number_that_two_prefixes_share(self):
        for code in ("LAB-7777", "OPS-7777"):
            self.notice(self.question(code))
        with self.focus.ledger() as led:
            self.assertEqual((answers.waiting(led, OTHER, "7777 可以", "早安") or {}).get("named", []), [])
            self.assertEqual([i["code"] for i in answers.waiting(led, OTHER, "OPS-7777 可以", "早安")["named"]], ["OPS-7777"])

    def test_one_that_is_over(self):
        one, _ = self.two()
        self.settle("LAB-" + one), self.known("LAB-" + one)
        self.assertSaid(self.reply(f"{one} 可以"), f"LAB-{one} 那一題已經不用回了")
        self.assertEqual(self.source.posts, [])

    def test_what_the_numbers_share_is_left_out(self):
        """It may just as well be option 2 of the first, so nothing is written and both are named."""
        self.notice(self.question("LAB-1"), self.question("LAB-2"))
        for words in ("LAB-1、2可以", "LAB-1、2 都可以", "LAB-1,2 可以", "LAB-1和2都可以", "LAB-1 跟 2 可以", "LAB-1、2就好"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]][:2], ["LAB-1", "LAB-2"])
        self.assertEqual(self.judge.asked, [])
        self.notice(self.question("LAB-7169"), self.question("LAB-7170"))
        got = self.reply("7169、70 可以")
        self.assertLeftAlone(got)
        self.assertEqual([i["code"] for i in got["open"]][:2], ["LAB-7169", "LAB-7170"])

    def test_the_second_one_is_not_open(self):
        """It is not known here, and still an issue: nobody may read "2 可以" as option 2 of the first."""
        self.notice(self.question("LAB-1", "週報要不要寄給客戶？"))
        for words in ("LAB-1、2可以", "LAB-1和2都可以", "LAB-1/2 可以", "LAB-1、12 就好"):
            with self.subTest(words):
                self.assertLeftAlone(self.reply(words))
        self.assertEqual(self.judge.asked, [])
        self.reply("LAB-1，12 就好")
        self.assertEqual(self.source.posts, [("LAB-1", "12 就好")])
        self.source.posts.clear()
        self.notice(self.question("LAB-3", "用哪一種？\n\n1. 藍色\n2. 綠色"))
        self.reply("LAB-3、2 就好")
        self.assertEqual(self.source.posts, [("LAB-3", "2 就好")])

    def test_two_that_are_mentioned_in_passing(self):
        """Nothing is written, and all three are named."""
        self.notice(self.question("LAB-7302"), self.question("LAB-7303"), chat=OTHER)
        self.notice(self.question("LAB-7301"))
        got = self.reply("可以，但先等 7302 跟 7303 做完")
        self.assertLeftAlone(got)
        self.assertEqual(sorted(i["code"] for i in got["open"]), ["LAB-7301", "LAB-7302", "LAB-7303"])

    def test_a_figure_behind_one_number(self):
        self.notice(self.question("LAB-1", "幾點上線？\n\n1. 早上\n2. 下午"), self.question("LAB-2"))
        self.reply("LAB-1、2 點前上線就好")
        self.assertEqual([code for code, _ in self.source.posts], ["LAB-1"])

    def test_one_that_is_mentioned_in_passing(self):
        """The answer is for the question right above, and the other issue only stands in its condition."""
        self.notice(self.question("LAB-7302"), chat=OTHER)
        for n, words in enumerate(("可以，但先等 7302 做完", "可以，但先等 LAB-7302 做完")):
            with self.subTest(words):
                self.source.posts.clear(), self.judge.asked.clear()
                self.notice(self.question(f"LAB-731{n}"))
                got = self.reply(words)
                self.assertRegex(self.judge.asked[0], rf"^Question 1 \(just shown\): LAB-731{n} ")
                self.assertNotIn("LAB-7302 在等你決定", self.judge.asked[0])
                self.assertNotIn("directly", self.judge.asked[0])
                self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([(f"LAB-731{n}", words)], ["LAB-7302"]))
        self.judge.asked.clear()
        self.notice(self.question("LAB-7320"))
        self.reply("不要 7302")                                                 # at the end it is an address
        self.assertEqual((self.source.posts[-1], self.judge.asked), (("LAB-7302", "不要"), []))


class Close(Case):
    """Two numbers without a space or a comma where one would expect it, as people type on a phone."""

    def setUp(self):
        super().setUp()
        self.judge.answer = agrees

    def test_an_answer_that_touches_its_number(self):
        for words, said in (("7301ok，7302不要", ["ok", "不要"]), ("7301 可以，7302ok", ["可以", "ok"]), ("7301OK 7302 不要", ["OK", "不要"]), ("7301/7302 都可以", ["都可以"] * 2),
                            ("LAB-7301/7302 可以", ["可以"] * 2), ("7301 / 7302 可以", ["可以"] * 2)):
            with self.subTest(words):
                self.source.posts.clear()
                self.notice(self.question("LAB-7301"), self.question("LAB-7302"))
                self.reply(words)
                self.assertEqual(self.source.posts, [("LAB-7301", said[0]), ("LAB-7302", said[1])])

    def test_the_words_may_stand_on_either_side(self):
        """"ok 7301, no 7302, 7310 ok": the "no" is for the number behind it or for the one in front."""
        for words in ("ok 7301, no 7302, 7310 ok", "好 7301，不要 7302，7310 可以"):
            with self.subTest(words):
                self.source.posts.clear()
                self.notice(self.question("LAB-7301"), self.question("LAB-7302"), self.question("LAB-7310"))
                got = self.reply(words)
                self.assertEqual(self.source.posts, [])
                self.assertEqual({i["code"] for i in got["open"]}, {"LAB-7301", "LAB-7302", "LAB-7310"})

    def test_a_list_number_in_front_of_a_word_that_begins_like_a_unit(self):
        for words, said in (("1 可以，2 筆電版跑版了", "筆電版跑版了"), ("1 可以，2 句子太長", "句子太長"), ("1 可以，2 版面太擠", "版面太擠"), ("1 可以，2 頁面太長", "頁面太長"), ("1 可以，2 word 檔打不開", "word 檔打不開")):
            with self.subTest(words):
                self.source.posts.clear()
                self.judge.answer = lambda prompt: verdict(1, "可以") if "question 1 directly" in prompt else verdict(2, said)
                self.notice(self.question("LAB-1"), self.question("LAB-2"))
                self.reply(words)
                self.assertEqual(self.source.posts, [("LAB-1", "可以"), ("LAB-2", said)])

    def test_it_may_be_either(self):
        """"2 款就好" is an answer to the first question or to the second one."""
        for words in ("1 可以，2 款就好", "1 可以，2 頁就好"):
            with self.subTest(words):
                self.source.posts.clear()
                self.notice(self.question("LAB-1"), self.question("LAB-2"))
                got = self.reply(words)
                self.assertEqual(self.source.posts, [])
                self.assertEqual({i["code"] for i in got["open"]}, {"LAB-1", "LAB-2"})

    def test_like_another_one(self):
        """Each of the matters that are still open is named once."""
        self.judge.answer = verdict(1, "可以，跟 7302 一樣")
        self.notice(self.question("LAB-7301"), self.question("LAB-7302"), self.question("LAB-7310"))
        got = self.reply("可以，跟 7302 一樣")
        self.assertEqual(self.source.posts, [("LAB-7301", "可以，跟 7302 一樣")])
        self.assertEqual(sorted(i["code"] for i in got["open"]), ["LAB-7302", "LAB-7310"])

    def test_the_others(self):
        """The words for one of them are written. That the others got none has to be said."""
        for words, code in (("7301 不要，其他都可以", "LAB-7301"), ("7302 不要，其餘可以", "LAB-7302"), ("2 不要，剩下的可以", "LAB-7302"), ("7301 no, the rest is fine", "LAB-7301")):
            with self.subTest(words):
                self.source.posts.clear()
                codes = ["LAB-7301", "LAB-7302", "LAB-7310"]
                self.notice(*(self.question(c) for c in codes))
                got = self.reply(words)
                self.assertEqual([c for c, _ in self.source.posts], [code])
                self.assertEqual({i["code"] for i in got["open"]}, set(codes) - {code})


class NoAddress(Case):
    """A number stands in the message and says something else than whom the words are for."""

    def setUp(self):
        super().setUp()
        self.judge.answer = agrees

    def two(self, first="LAB-7301", second="LAB-7302", apart=False):
        self.source.posts.clear(), self.judge.asked.clear()
        if apart:
            self.notice(self.question(first), chat=OTHER)
            self.notice(self.question(second))
        else:
            self.notice(self.question(first), self.question(second))

    def test_only_which_one(self):
        """"是 7302" behind the question which one was meant is no approval. The user had said "不要"."""
        self.two()
        self.says("不要")
        for words in ("是 7302", "對，7302", "是的，LAB-7302", "对，7302", "嗯 7302", "yes, 7302", "right, LAB-7302", "7302 那個", "7302 這件", "LAB-7302", "7302", "是 7302 那張"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]], ["LAB-7302"])
        self.assertEqual(self.judge.asked, [])

    def test_a_short_answer_with_the_number_behind_it(self):
        for words, said in (("可以 7302", "可以"), ("不要，LAB-7302", "不要"), ("OK 7302", "OK"), ("好 7302", "好"), ("no 7302", "no")):
            with self.subTest(words):
                self.two()
                self.reply(words)
                self.assertEqual((self.source.posts, self.judge.asked), ([("LAB-7302", said)], []))

    def test_all_but_this_one(self):
        self.two()
        for words in ("7301 以外都可以", "7301之外都可以", "7301 除外，其他都可以", "除了 7301 都可以", "除了 LAB-7301，其他都可以", "扣掉 7301 都可以", "都可以，除了 7301", "all but 7301 are fine", "everything except 7301 is ok"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]], ["LAB-7301", "LAB-7302"])
        self.assertEqual(self.judge.asked, [])

    def test_the_other_one_is_a_condition(self):
        """Whether it stands in the same notice or waits in another chat, the check is not even asked about it. A small model takes it for an address now and then."""
        for n, form in enumerate(("可以，但先等 {}", "可以，等到 {}", "可以，做法參考 {}", "可以，跟 {} 一樣", "照 {} 就好", "ok, after {}", "same as {}")):
            for apart in (True, False):
                with self.subTest(form, apart=apart):
                    one, two = f"LAB-{7100 + 10 * n + 2 * apart}", f"LAB-{7101 + 10 * n + 2 * apart}"
                    self.two(one, two, apart)
                    got = self.reply(form.format(one[4:]))
                    self.assertRegex(self.judge.asked[0], rf"^Question \d \(just shown\): {two} ")
                    self.assertNotIn(one + " 在等你決定", self.judge.asked[0])
                    self.assertNotIn("directly", self.judge.asked[0])
                    self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([(two, form.format(one[4:]))], [one]))
                    self.settle(one), self.known(one), self.settle(two), self.known(two)

    def test_compared_with_the_one_right_above(self):
        """An older one of this chat may be meant, or not. When there is no other, the words can only be for that one."""
        self.two()
        for one in ("LAB-7301", "LAB-7302"):
            self.settle(one), self.known(one)
        self.notice(self.question("LAB-7311"))
        self.reply("照 7311 的標題就好")
        self.assertEqual(self.source.posts, [("LAB-7311", "照 7311 的標題就好")])
        self.source.posts.clear(), self.judge.asked.clear()
        self.notice(self.question("LAB-7312"))
        self.notice(self.question("LAB-7313"))
        got = self.reply("可以，跟 7313 一樣")
        self.assertLeftAlone(got)
        self.assertEqual(([i["code"] for i in got["open"]], self.judge.asked), (["LAB-7313"], []))

    def test_compared_with_one_behind_the_words_of_the_assistant(self):
        self.two()
        got = self.reply("可以，跟 7302 一樣", last="標題要用藍色嗎？")
        self.assertLeftAlone(got)
        self.assertEqual(([i["code"] for i in got["open"]], self.judge.asked), (["LAB-7302"], []))
        self.settle("LAB-7301"), self.known("LAB-7301")                         # also when nothing else is open here
        got = self.reply("可以，跟 7302 一樣", last="標題要用藍色嗎？")
        self.assertEqual(([i["code"] for i in got["open"]], self.judge.asked, self.source.posts), (["LAB-7302"], [], []))
        self.two("LAB-7303", "LAB-7304")
        got = self.reply("可以，跟 7304 一樣", last="LAB-7303 在問你：" + self.source.issues["i-LAB-7303"]["comments"][-1]["text"])
        self.assertNotIn("LAB-7304 在等你決定", self.judge.asked[0])
        self.assertEqual(self.source.posts, [("LAB-7303", "可以，跟 7304 一樣")])

    def test_compared_with_one_and_quoting_the_other(self):
        self.notice(self.question("LAB-7301", "週報要寄給哪一位主管？"))
        self.notice(self.question("LAB-7302", "檔名要用哪一種規則？"))
        self.reply("> 週報要寄給哪一位主管？\n\n可以，跟 7302 一樣")
        self.assertEqual([code for code, _ in self.source.posts], ["LAB-7301"])

    def test_somebody_is_to_be_told(self):
        """"跟 7302 說可以" is for 7302. Behind an English "with" it may be, so the check is asked about both."""
        for words in ("跟 7301 說可以", "跟 7301 那邊說先不要", "和 7301 確認一下標題"):
            with self.subTest(words):
                self.two()
                self.reply(words)
                self.assertIn("directly (LAB-7301)", self.judge.asked[0])
                self.assertEqual(self.source.posts, [("LAB-7301", words)])
        self.two()
        self.reply("go ahead with 7301")
        self.assertRegex(self.judge.asked[0], r"(?s)LAB-7301 在等你決定.*LAB-7302 在等你決定")
        self.assertNotIn("directly", self.judge.asked[0])

    def test_a_figure_behind_the_number(self):
        """It is close to an issue number, and still part of the answer."""
        for code, words, said in (("LAB-7302", "LAB-7302 7500 可以", "7500 可以"), ("LAB-7402", "7402，7000 好", "7402，7000 好"), ("LAB-2130", "LAB-2130 2026 可以", "2026 可以"), ("LAB-1802", "LAB-1802 1830 OK", "1830 OK")):
            with self.subTest(words):
                self.source.posts.clear()
                self.notice(self.question(code, "預算要抓多少？"))
                self.reply(words)
                self.assertEqual(self.source.posts, [(code, said)])

    def test_one_that_was_answered(self):
        """"不要 7303" is for that one, and so it is not for the question that stands there now."""
        self.notice(self.question("LAB-7303"))
        self.says("可以")
        self.notice(self.question("LAB-7302"))
        self.source.posts.clear()
        for words in ("不要 7303", "不要，LAB-7303", "LAB-7303 不要", "7303 不要"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]], ["LAB-7302"])
        self.assertEqual(self.judge.asked, [])

    def test_an_amount(self):
        """An issue with just this number waits elsewhere, or is the one that asks."""
        for n, words in enumerate(("{} 字就好", "{} 以內", "{} 以下", "{} 左右", "{} 字以內", "{}px 寬", "{} px 寬", "{} 塊以內", "{} words max", "{} 筆就好", "{} 萬以內", "{} 年的資料就好", "{} days", "{} 元", "{} 人左右", "{} 分鐘以內", "{} 公分")):
            for own in (False, True):
                with self.subTest(words, own=own):
                    self.source.posts.clear(), self.judge.asked.clear()
                    number = 3000 + 20 * n + 10 * own
                    one, two = f"LAB-{number}", f"LAB-{number if own else number + 5}"
                    if not own:
                        self.notice(self.question(one), chat=OTHER)
                    self.notice(self.question(two, "要多少？"))
                    self.reply(words.format(number))
                    self.assertEqual(self.source.posts, [(two, words.format(number))])
                    self.assertNotIn("directly", self.judge.asked[0])

    def test_no_amount(self):
        for words, said in (("{} 字太小了", "字太小了"), ("{} 可以", "可以"), ("{} 號可以", "可以"), ("{} 張數不夠", "張數不夠"), ("{} 人物太大", "人物太大"), ("{} 頁面跑掉了", "頁面跑掉了"), ("{} 分頁跑掉了", "分頁跑掉了"), ("{} 年度計畫先不要", "年度計畫先不要"), ("刪除 {}", "刪除 {}"), ("{} 外觀可以", "外觀可以"),
                            ("{} 左右再寬一點", "左右再寬一點"), ("{} 萬聖節那版不要", "萬聖節那版不要"), ("{} page ok", "page ok"), ("{} 以下幾點要改", "以下幾點要改"), ("{} 元件太大", "元件太大")):
            with self.subTest(words):
                self.source.posts.clear()
                self.count += 1
                code = f"LAB-{4000 + self.count}"
                self.notice(self.question(code), chat=OTHER)
                self.reply(words.format(code[4:]), last="早安")
                self.assertEqual(self.source.posts, [(code, said.format(code[4:]))])

    def test_a_digit_with_a_unit_behind_a_list(self):
        self.notice(self.question("LAB-1", "摘要要多長？"), self.question("LAB-2"))
        for words in ("2 weeks later, please", "2 days is fine", "2 款就好", "2 筆就好", "2笔就好", "2 條就好", "2 条就好", "2 句話就好", "2 times", "2 words"):
            with self.subTest(words):
                self.source.posts.clear(), self.judge.asked.clear()
                self.reply(words)
                self.assertNotIn("directly", self.judge.asked[0])
                self.assertEqual(self.judge.asked[0].rpartition("The message:\n")[2], words)
                self.notice(self.question("LAB-1", "摘要要多長？"), self.question("LAB-2"))


class NewerThanTheList(Case):
    """The numbers of a list are remembered, and hours later a single question asks for a figure."""

    def setUp(self):
        super().setUp()
        self.notice(*(self.question(f"LAB-{n}", "週報要不要寄給客戶？") for n in (1, 2, 3)))
        self.judge.answer = agrees

    def test_a_figure(self):
        for n, words in enumerate(("3 就好", "3篇就好", "2 組", "3萬以內", "2", "3 張照片，其他拿掉")):
            with self.subTest(words):
                self.source.posts.clear(), self.judge.asked.clear()
                self.notice(self.question(f"LAB-{10 + n}", "首頁要放多少？"))
                self.reply(words)
                self.assertEqual(self.source.posts, [(f"LAB-{10 + n}", words)])
                self.assertNotRegex(self.judge.asked[0], r"LAB-[123] ")         # an older question with that number is not offered

    def test_what_still_goes_by_the_list(self):
        self.notice(self.question("LAB-10", "首頁要放多少？"))
        self.reply("2 不要")
        self.assertEqual((self.source.posts, self.judge.asked), ([("LAB-2", "不要")], []))
        self.notice(self.question("LAB-11", "首頁要放多少？"))
        self.reply("3 那個先等等，我晚點看")
        self.assertEqual(self.source.posts[1:], [("LAB-3", "那個先等等，我晚點看")])

    def test_an_option_of_the_newer_question(self):
        """It reads like the second one of the list, and like option 2 of what stands there now."""
        self.notice(self.question("LAB-10", "用哪一種？\n\n1. 藍色\n2. 綠色"))
        self.reply("2 可以")
        self.assertEqual(self.source.posts, [("LAB-10", "2 可以")])
        self.assertNotIn("LAB-2 ", self.judge.asked[0])

    def test_how_many_right_behind_the_list(self):
        self.judge.answer = verdict(0)
        self.reply("2組就好")
        self.assertRegex(self.judge.asked[0], r"(?s)Question 1 .*Question 2 .*Question 3 ")
        self.assertNotIn("directly", self.judge.asked[0])


class Cutting(Case):
    """The words between the addresses."""

    def setUp(self):
        super().setUp()
        self.notice(self.question("LAB-1"), self.question("LAB-2"))

    def check(self, **said):
        """What the small model says to each: LAB_1=verdict(...)"""
        self.judge.answer = lambda prompt: said.get(re.search(r"LAB-\d", prompt)[0].replace("-", "_"), verdict(0))

    def test_the_answer_in_front_of_the_number(self):
        for words in ("ok LAB-1, no LAB-2", "好 LAB-1，不要 LAB-2", "OK LAB-1\nno LAB-2", "好 LAB-1，LAB-2 不要", "好，LAB-1，不要 LAB-2", "okay LAB-1 no LAB-2", "LAB-1 可以 LAB-2", "LAB-1 可以，LAB-2", "LAB-1：LAB-2 可以"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual([i["code"] for i in got["open"]], ["LAB-1", "LAB-2"])
        self.assertEqual(self.judge.asked, [])
        self.reply("ok, LAB-1 yes, LAB-2 no")
        self.assertEqual(self.source.posts, [("LAB-1", "yes"), ("LAB-2", "no")])

    def test_a_longer_part(self):
        """Both are judged with the whole message, and each part is written as it was cut."""
        self.check(LAB_1=verdict(1, "可以"), LAB_2=verdict(1, "上線後", True))
        got = self.reply("LAB-1 可以但字大一點，LAB-2 上線後就做")
        self.assertEqual(self.source.posts, [("LAB-1", "可以但字大一點"), ("LAB-2", "上線後就做")])
        self.assertTrue(got["note"])
        self.assertEqual([p.split("The message:\n")[1] for p in self.judge.asked], ["LAB-1 可以但字大一點，LAB-2 上線後就做"] * 2)
        self.assertIn("(LAB-2)", self.judge.asked[1])
        self.assertIn("It names other matters too", self.judge.asked[1])

    def test_a_condition_about_the_other_one(self):
        """The check says that its answer reaches into the next part."""
        self.check(LAB_1=verdict(1, "先不要，LAB-2 做完再說"))
        got = self.reply("LAB-1 先不要，LAB-2 做完再說")
        self.assertEqual((self.source.posts, [i["code"] for i in got["open"]]), ([("LAB-1", "先不要，LAB-2 做完再說")], ["LAB-2"]))

    def test_the_same_with_places(self):
        """1 and 2 mean nothing on the issue."""
        self.judge.answer = lambda prompt: verdict(1, "先不要，2 做完再說") if "Question 1" in prompt else verdict(0)
        self.reply("1 先不要，2 做完再說")
        self.assertEqual(self.source.posts, [("LAB-1", "先不要，LAB-2 做完再說")])

    def test_longer_words_for_both(self):
        for words, said in (("LAB-1 跟 LAB-2 合併成一個", "LAB-1 跟 LAB-2 合併成一個"), ("1 跟 2 合併成一個", "LAB-1 跟 LAB-2 合併成一個")):
            with self.subTest(words):
                self.setUp()
                self.judge.answer = lambda prompt: verdict(int(re.search(r"Question (\d)", prompt)[1]), "合併成一個")
                got = self.reply(words)
                self.assertEqual(self.source.posts, [("LAB-1", said), ("LAB-2", said)])
                self.assertNotIn("沒有寫到", got["reply"])

    def test_one_was_answered_before(self):
        self.reply("LAB-1 可以")
        self.source.posts.clear()
        got = self.reply("LAB-1 不要，LAB-2 可以", last="早安。")
        self.assertEqual((self.source.posts, got["open"]), ([("LAB-2", "可以")], []))
        self.assertIn("Nothing was written for LAB-1", got["note"])

    def test_a_quotation_that_fits_both(self):
        self.judge.answer = verdict(1, "兩個都用這個")
        got = self.reply("> ② 依專案分組\n\n兩個都用這個")
        self.assertEqual(([code for code, _ in self.source.posts], [i["code"] for i in got["open"]]), (["LAB-1"], ["LAB-2"]))

    def test_a_quotation_and_two_numbers(self):
        self.reply("> ② 依專案分組\n\nLAB-1 和 LAB-2 都可以")
        self.assertEqual({said for _, said in self.source.posts}, {"> ② 依專案分組\n\n都可以"})

    def test_a_number_that_is_not_open(self):
        """A slip, or another issue of the project. It must not go to what stands on the screen."""
        self.judge.answer = verdict(1, "可以")
        for words in ("LAB-33 可以", "那 LAB-33 可以", "LAB-33 可以，做法跟 LAB-1 一樣"):
            with self.subTest(words):
                got = self.reply(words)
                self.assertLeftAlone(got)
                self.assertEqual(got["open"][0]["code"], "LAB-1")
        self.assertEqual((self.reply("LAB-33 可以", last="早安。"), self.judge.asked), (dict(open=[]), []))
        self.judge.answer = lambda prompt: verdict(1, prompt.split("The message:\n")[1])
        self.reply("可以，做法跟 LAB-33 一樣")
        self.assertEqual(self.source.posts, [("LAB-1", "可以，做法跟 LAB-33 一樣")])

    def test_it_takes_no_time(self):
        turn = self.hear("好")
        for bit in ("1", "1 ", "1-", "1：", "LAB-1 ", "LAB-1～", "第", "第1件", "、", "好", " ", "先不要", "LAB-1 可以，"):
            with self.subTest(bit):
                words, began = bit * (20000 // len(bit)), time.perf_counter()
                answers.cut(words, answers.addresses(words, turn))
                answers.REFUSE.fullmatch(words), answers.GO_ON.fullmatch(words)
                self.assertLess(time.perf_counter() - began, 3)


class TwoOnOneIssue(Case):
    """The user has something to look at, and the agents stopped later."""

    def setUp(self):
        super().setUp()
        said = [comment(NOW - 7200, f"[@Robin](mention://member/{ME['id']}) 預覽做好了 https://demo.example.com/a 請看", by=BEA, id="c-look"),
                comment(NOW - 7000, "Check it", by=BEA, id="c-on"), comment(NOW - 600, f"[@Cy](mention://agent/{CY}) 換你", by=BEA, id="c-stop")]
        one = issue("LAB-1", title="首頁", comments=said, runs=[run(T, NOW - 7100, agent=BEA), run(NOW - 6900, NOW - 595, agent=BEA)],
                    handoffs=[handoff(NOW - 7000, to=CY, comment="c-on"), handoff(NOW - 600, reason="round_limit", to=BEA, comment="c-stop")])
        self.source.issues[one["id"]] = one
        with self.focus.ledger() as led:
            work = self.focus.engine(led)
            work.follow(one["id"], one, rules.judge(one, NOW, ME), NOW)
            for i in led.open_items(one["id"]):
                led.save("items", key=i["key"], body=self.focus.words(one, i["detail"]))
            self.keys = [i["key"] for i in led.open_items(one["id"])]
        self.notice(*self.keys)

    def left(self):
        return [i["kind"] for i in self.rows("SELECT kind FROM items WHERE state<>'closed' AND key NOT IN (SELECT item FROM answers WHERE state='done')")]

    def test_the_example_uses_the_places(self):
        self.assertIn("例如「1 可以」", self.last)
        self.assertIn("例如「1 可以」", self.reply("可以")["reply"])
        self.assertEqual(text.open_still(self.rows("SELECT * FROM items")).count("LAB-1"), 2)            # its name and the example

    def test_which_of_them(self):
        for words, stays in (("LAB-1 可以", ["stopped"]), ("1 可以", ["stopped"]), ("LAB-1 繼續", ["look"]), ("LAB-1 請繼續吧", ["look"]), ("2 繼續", ["look"]), ("LAB-1 retry", ["look"])):
            with self.subTest(words):
                self.setUp()
                self.reply(words)
                self.assertEqual((self.left(), "接續" in self.source.posts[0][1]), (stays, stays == ["look"]))

    def test_to_go_on_when_the_stop_is_over(self):
        """It is no approval of the preview. Somebody took over, or it was asked for before."""
        with self.focus.ledger() as led:
            self.source.issues["i-LAB-1"]["comments"].append(comment(NOW, "我接手", who="member", by="m-other"))
            stop = next(i for i in led.open_items() if i["kind"] == "stopped")
            for why in ("moved on", "answered"):
                self.focus.engine(led).close(stop, NOW, why)
                self.assertSaid(self.reply("LAB-1 繼續"), "LAB-1 那一題已經不用回了")
        self.assertEqual((self.source.posts, self.left()), ([], ["look"]))
        self.assertSaid(self.reply("LAB-1 可以"), WRITTEN)

    def test_to_go_on_when_it_does_not_mean_the_stop(self):
        """Focus let it go on before the user heard of it, or the question came after it. Then the words are for the question."""
        with self.focus.ledger() as led:
            look, stop = (next(i for i in led.open_items() if i["kind"] == kind) for kind in ("look", "stopped"))
            self.focus.engine(led).close(stop, NOW, "moved on")
            for change in (dict(was="restarted", notice=None), dict(since=look["detail"]["at"] - 60)):
                with self.subTest(change):
                    led.save("items", key=stop["key"], **change)
                    self.assertSaid(self.reply("LAB-1 繼續"), WRITTEN, "「繼續」")
                    self.assertEqual(self.source.posts.pop(), ("LAB-1", "繼續"))
                    led.db.execute("DELETE FROM answers")
                    led.save("items", key=look["key"], state="sent", closed=None, why=None)
                    self.source.issues["i-LAB-1"]["comments"].pop()
                    led.save("items", key=stop["key"], was="sent", notice=look["notice"])

    def test_longer_words(self):
        self.judge.answer = verdict(1, "字再大一點")
        self.reply("LAB-1 字再大一點")
        self.assertEqual((self.source.posts, self.left()), ([("LAB-1", "字再大一點")], ["stopped"]))
        self.assertIn("做好了，等你看", self.judge.asked[0])

    def test_the_receipt_does_not_contradict_itself(self):
        """The words stand on the issue, so nothing says below that they do not."""
        self.judge.answer = verdict(1, "字再大一點")
        self.plugin(text.stuck(item("LAB-1"), "failed"))
        got = self.reply("字再大一點")
        self.assertEqual((len(self.source.posts), got["open"]), (1, []))

    def test_both_in_one_message(self):
        """Two answers for one issue need two keys."""
        got = self.reply("1 先不要，2 先不要")
        self.assertEqual((len(self.rows()), got["codes"]), (2, ["LAB-1", "LAB-1"]))

    def test_a_number_that_is_over_does_not_mean_the_other_one(self):
        self.reply("1 可以")
        self.assertFalse(self.reply("1 可以").get("reply"))
        self.assertEqual((len(self.source.posts), self.left()), (1, ["stopped"]))


class OnItsWay(Case):
    """Behind a receipt that says that an answer could not be written yet."""

    def setUp(self):
        super().setUp()
        self.notice(self.question())
        self.source.down = True
        logging.disable(logging.WARNING)
        self.addCleanup(logging.disable, logging.NOTSET)
        self.says("可以")

    def through(self):
        self.source.down = False
        self.clock.sleep(MIN)
        self.retry()
        return [said for _, said in self.source.posts]

    def test_a_refusal(self):
        for words in ("不要", "先不要", "不用了", "算了", "取消", "等等，先不要好了", "no", "cancel", "LAB-1 算了"):
            with self.subTest(words):
                self.setUp()
                self.assertSaid(self.reply(words), NOT_YET)
                self.assertEqual((self.through(), self.judge.asked), ([words.removeprefix("LAB-1 ")], []))

    def test_an_agreement_only_means_i_see(self):
        self.says("先不要")
        for words in ("好", "可以", "ok"):
            self.assertEqual(self.reply(words), {})
        self.assertEqual((self.through(), self.judge.asked), (["先不要"], []))

    def test_longer_words_that_are_no_answer(self):
        for self.judge.answer in (verdict(0), None):
            got = self.reply("我再想一下好了")
            said = text.open_still(got["open"])
            self.assertIn("先前給 LAB-1 的話還在送", said)
            self.assertIn("「LAB-1 先不要」", said)
            self.assertNotIn("在等你", said)
        self.plugin(said)
        self.judge.answer = verdict(0)
        self.assertEqual(self.reply("謝謝")["open"], [])                         # not said twice

    def test_the_receipt_is_given_in_full(self):
        self.judge.answer = verdict(0)
        self.reply("我再想一下好了")
        self.assertIn("還沒寫回 LAB-1", self.judge.asked[0])


class AtOnce(Case):
    """The worker tries again while the user writes. Another copy of the plugin does the same, perhaps in another process."""

    def setUp(self):
        super().setUp()
        self.other = core.Focus(self.ctx)
        self.other.source = self.focus.source

    def during(self, thing, name, what):
        """`what` happens once, inside the next call."""
        real, done = getattr(thing, name), []

        def call(*given, **more):
            got = real(*given, **more)
            if not done:
                done.append(1)
                what()
            return got
        change = patch.object(thing, name, call)
        change.start()
        self.addCleanup(change.stop)

    def refused(self, words="可以"):
        self.source.trouble, self.hermes.broken = "refused", {"kanban_comment"}
        with self.assertLogs("talaria-focus", "WARNING"):
            self.reply(words)
        self.source.trouble, self.hermes.broken = "", set()

    def test_taken_back_while_the_worker_reads(self):
        self.notice(self.question())
        self.refused()
        self.during(self.source, "reread", lambda: self.assertSaid(self.reply("先不要"), WRITTEN))
        self.retry()
        self.assertEqual((self.source.posts, [r["state"] for r in self.rows()]), ([("LAB-1", "先不要")], ["replaced", "done"]))

    def test_the_same_words_on_a_card(self):
        one = self.card_asks()
        self.refused()
        real, done = self.hermes.tool, []

        def tool(name, args):
            got = real(name, args)
            if name == "kanban_show" and not done:
                done.append("")
                done[0] = self.reply("可以")["reply"]
            return got
        self.ctx.dispatch_tool = tool
        said, = self.retry()
        self.assertEqual((len(self.hermes.said(one)), said), (1, done[0]))
        self.assertIn("已經放行", said)

    def test_the_newer_words_wait_for_the_older_ones(self):
        """The other copy is in the middle of its write. Both land, in the order in which they were said."""
        self.notice(self.question())
        self.refused()
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            self.clock.now += seconds
            if len(slept) == 3:                                             # by now the other one is through
                self.source.comment("i-LAB-1", "可以", self.source.issues["i-LAB-1"]["comments"][0]["id"], "focus-answer:message-1")
                with self.other.ledger() as led:
                    row = led.one("SELECT * FROM answers")
                    led.save("answers", submission=row["submission"], busy=None)
                    answers.push(self.other, led, dict(row, busy=None), led.one("SELECT * FROM items"))
        with self.other.ledger() as led:
            answers.begin(led, led.one("SELECT * FROM answers"))
        with patch("time.sleep", sleep):
            self.assertSaid(self.reply("先不要"), WRITTEN, "「先不要」")
        self.assertEqual((self.source.posts, [r["state"] for r in self.rows()]), ([("LAB-1", "可以"), ("LAB-1", "先不要")], ["done", "done"]))
        self.assertEqual(len({c["parent"] for c in self.source.issues["i-LAB-1"]["comments"][1:]}), 1)

    def test_it_does_not_wait_for_ever(self):
        self.notice(self.question())
        self.refused()
        with self.other.ledger() as led:
            answers.begin(led, led.one("SELECT * FROM answers"))
        self.assertSaid(self.reply("先不要"), WRITTEN)
        self.assertLessEqual(self.clock.time() - NOW, answers.PATIENCE + 5)
        self.assertEqual([r["state"] for r in self.rows()], ["replaced", "done"])

    def test_stop_ends_the_wait(self):
        self.notice(self.question())
        self.refused()
        with self.other.ledger() as led:
            answers.begin(led, led.one("SELECT * FROM answers"))
        with patch.object(answers, "halted", lambda: self.clock.time() > NOW + 1):
            got = self.reply("先不要")
        self.assertLeftAlone(got)
        self.assertEqual([(r["words"], r["state"]) for r in self.rows()], [("可以", "waiting")])

    def test_only_one_of_many_may_write(self):
        self.notice(self.question())
        self.refused()
        got = []

        def run():
            with self.other.ledger() as led:
                row = led.one("SELECT * FROM answers")
                gate.wait()
                try:
                    answers.begin(led, row)
                    got.append("one")
                except answers.Taken:
                    got.append("taken")
        gate = threading.Barrier(6)
        threads = [threading.Thread(target=run) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(got), ["one"] + ["taken"] * 5)

    def test_a_copy_that_died(self):
        self.notice(self.question())
        self.refused()
        with self.other.ledger() as led:
            answers.begin(led, led.one("SELECT * FROM answers"))
        self.assertIn(NOT_YET, self.retry()[0])
        self.clock.sleep(answers.HANDS + 1)
        self.assertIn(WRITTEN, self.retry()[0])

    def test_what_is_final_stays(self):
        self.notice(self.question())
        self.reply("可以")
        with self.focus.ledger() as led:
            row, one = led.one("SELECT * FROM answers"), led.one("SELECT * FROM items")
            led.save("answers", submission=row["submission"], state="lost")
            answers.push(self.focus, led, dict(row, comment=None), one)
            self.assertEqual(led.one("SELECT state FROM answers")["state"], "lost")
        self.assertEqual(len(self.source.posts), 1)


class SecondWrite(unittest.TestCase):
    """Which tool calls of an agent write to an issue or a card."""
    IDS = ("LAB-1", "i-77")

    def test_writes(self):
        for tool, args in (("terminal", dict(command='multica issue comment add LAB-1 --content "可以"')),
                           ("terminal", dict(command="multica --profile lab issue comment add i-77 --content-stdin <<'X'\n可以\nX")),
                           ("terminal", dict(command="multica issue comment add \\\n  LAB-1 --content x")),
                           ("terminal", dict(command='multica issue comment add "$ISSUE" --content x')),
                           ("execute_code", dict(code='subprocess.run(["multica", "issue", "comment", "add", "LAB-1", "--content", "x"])')),
                           ("execute_code", dict(code='requests.post(f"{base}/api/issues/i-77/comments", json=x)')),
                           ("mcp__multica__create_comment", dict(issue="lab-1", content="x")),
                           ("terminal", dict(command="hermes kanban unblock LAB-1")), ("kanban_comment", dict(task_id="LAB-1", body="x"))):
            with self.subTest(args):
                self.assertTrue(answers.writes(tool, args, self.IDS))
                self.assertTrue(answers.writes(tool, args))

    def test_other_ways_to_change_it(self):
        for command in ("multica issue status LAB-1 done", "multica issue update LAB-1 --title x", "multica issue assign LAB-1 --to y", "multica issue rerun LAB-1", "multica issue wakeup create LAB-1 --in 5m",
                        "cd /tmp && multica issue comment add --content-stdin LAB-1 < x", "for i in LAB-1; do multica issue comment add $i --content x; done",
                        "curl -X POST https://demo.example.com/api/issues/i-77/comments -d @x", "multica issue comment update c-9 --content x", "multica issue comment add --content '一\n二' LAB-1",
                        "multica issue get LAB-2 && multica issue comment add 'LAB-1' --content x"):
            with self.subTest(command):
                self.assertTrue(answers.writes("terminal", dict(command=command), self.IDS))
        for tool in ("mcp__multica__add_comment", "mcp__m__multica_issue_update", "mcp__m__replyToComment", "mcp__m__post_issue_comment"):
            with self.subTest(tool):
                self.assertTrue(answers.writes(tool, dict(issue_id="i-77", body="x"), self.IDS))

    def test_options_between_the_words(self):
        for command in ("multica issue --profile lab comment add LAB-1 --content x", "multica issue --debug comment --profile=lab add LAB-1", "multica issue --profile 'my lab' status LAB-1 done",
                        "multica issue comment --output json --profile lab add i-77 --content x"):
            with self.subTest(command):
                self.assertTrue(answers.writes("terminal", dict(command=command), self.IDS))
        self.assertTrue(answers.writes("execute_code", dict(code='subprocess.run(["multica", "issue", "--profile", "lab", "comment", "add", "LAB-1"])'), self.IDS))
        for command in ("multica issue --profile lab get LAB-1", "multica issue --profile lab comment list LAB-1", "multica issue --profile lab comment add LAB-2"):
            with self.subTest(command):
                self.assertFalse(answers.writes("terminal", dict(command=command), self.IDS))

    def test_what_only_mentions_it(self):
        for tool, args in (("terminal", dict(command="multica issue comment add LAB-2 --content '和 LAB-1 一樣'")), ("terminal", dict(command="multica issue comment add LAB-2 --content x; echo LAB-1")),
                           ("terminal", dict(command="curl https://demo.example.com/api/issues/i-77/comments")),
                           ("mcp__m__get_issue_updates", dict(issue="LAB-1")), ("mcp__m__search_issues", dict(q="LAB-1")), ("mcp__m__list_posted_comments", dict(issue="LAB-1")),
                           ("mcp__m__create_comment", dict(issue="LAB-2", body="see LAB-1"))):
            with self.subTest(args):
                self.assertFalse(answers.writes(tool, args, self.IDS))

    def test_a_very_long_command(self):
        """Hermes waits for this check before every tool."""
        for piece in ("multica issue comment ", "kanban ", "issue comment add ", "/api/issues/x/comments ", "issue --a b ", "issue --a ", "issue --a='", "issue comment --a 'b ", "'\\", 'multica issue comment add "', "a", "$ ", "\\\n"):
            for tool, name in (("terminal", "command"), ("execute_code", "code")):
                with self.subTest(piece, tool=tool):
                    start = time.perf_counter()
                    answers.writes(tool, {name: "multica " + piece * (200_000 // len(piece))}, self.IDS)
                    self.assertLess(time.perf_counter() - start, 0.5)

    def test_does_not(self):
        for tool, args in (("terminal", dict(command="multica issue get LAB-1")), ("terminal", dict(command="multica issue comment list LAB-1")),
                           ("terminal", dict(command="multica issue comment add LAB-12 --content x")), ("terminal", {}), ("terminal", dict(command=None)),
                           ("mcp__multica__list_comments", dict(issue="LAB-1")), ("mcp__multica__create_comment", dict(issue="LAB-2")),
                           ("kanban_comment", dict(task_id="t_0a1b2c3d")), ("kanban_show", dict(task_id="LAB-1")), ("read_file", dict(path="LAB-1"))):
            with self.subTest(args):
                self.assertFalse(answers.writes(tool, args, self.IDS))


def item(code="LAB-1", kind="ask", title="整理週報", **detail):
    return dict(code=code, kind=kind, title=title, detail=detail)


class Wording(unittest.TestCase):
    def test_one_matter(self):
        said = text.notice([(item(), text.section(item(), NOW, OPTIONS, "https://demo.example.com/LAB-1"))])
        self.assertTrue(said.startswith("**LAB-1 在等你決定：整理週報**"))
        for part in ("> ① 依日期排列", "> ② 依專案分組", "[打開工單](https://demo.example.com/LAB-1)", "\n\n直接在這裡回就好，工作會繼續。"):
            self.assertIn(part, said)

    def test_several_matters(self):
        said = text.notice([(item("LAB-1"), "a"), (item("LAB-2", "look"), "b")])
        self.assertIn("有 2 件事在等你", said)
        self.assertIn("「LAB-1 可以」", said)
        mixed = text.notice([(item("LAB-1", "done"), "a"), (item("LAB-2", "stopped", cause="failed"), "b")])
        self.assertIn("其中 1 件在等你", mixed)
        self.assertIn("「LAB-2 繼續」", mixed)
        self.assertNotIn(text.DONE, said + mixed)

    def test_what_to_reply(self):
        for one, words in ((item(kind="look"), "沒問題就回「可以」，要改就直接寫。"), (item(), "直接在這裡回就好，工作會繼續。"),
                           (item(kind="stopped", cause="failed"), "回「繼續」我就再接一次，或直接寫要怎麼做。"), (item("t_0a1b2c3d", twice=True), "這張卡第二次問你。")):
            with self.subTest(words):
                self.assertTrue(text.notice([(one, "a")]).split("\n\n")[-1].startswith(words))

    def test_what_an_agent_did_asks_for_nothing(self):
        """Said once behind everything. Work that broke off may need the user."""
        one = dict(item(), url="")
        self.assertEqual([text.handled([("lab", one, "好了", done) for done in ends]).count(text.DONE) for ends in ((True,), (True, True), (False,), (True, False))], [1, 1, 0, 0])

    def test_finished_work_asks_for_nothing(self):
        for parts in ([(item(kind="done"), "做好了")], [(item(kind="done"), "a"), (item("LAB-2", "done"), "b")]):
            said = text.notice(parts)
            self.assertNotRegex(said, "直接在這裡|回覆時|在等你")
            self.assertTrue(said.endswith("\n\n不用回覆。") and said.count("不用回覆") == 1, said)

    def test_marks_of_multica_are_taken_out(self):
        said = text.quote(f"[WAIT-HUMAN] [@Robin](mention://member/{ME['id']}) 請看：\n## 選項\n① 一")
        self.assertEqual(said, "> @Robin 請看：\n> **選項**\n> ① 一")

    def test_a_heading_keeps_its_distance(self):
        """Without the empty lines a chat runs the heading and its neighbours together in one paragraph."""
        self.assertEqual(text.quote("請看：\n\n## 選項\n\n① 一"), "> 請看：\n>\n> **選項**\n>\n> ① 一")

    def test_a_long_question_is_cut_and_says_so(self):
        long = "\n\n".join(f"第 {n} 段" + "字" * 90 for n in range(40))
        said = text.quote(long)
        self.assertIn("後面還有，請打開原文", said)
        self.assertLess(len(said), text.ROOM + 200)
        self.assertNotIn("後面還有", text.quote("短的"))

    def test_why_it_stopped(self):
        for cause, why in (("quota", "額度用完"), ("failed", "執行失敗"), ("round_limit", "交接太多次"), ("something new", "執行失敗")):
            self.assertIn(why, text.section(item(kind="stopped", cause=cause), NOW))
        self.assertIn("機器沒有連線", text.section(item(kind="stopped", cause="round_limit"), NOW, why=text.WHY["offline"]))

    def test_when_it_goes_on(self):
        self.assertRegex(text.section(item(kind="parked", until=NOW + 60), NOW), r"預計 (\d\d/\d\d )?\d\d:\d\d 繼續，不用回覆")
        self.assertRegex(text.section(item(kind="parked", until=NOW + 5 * 86400), NOW), r"預計 \d\d/\d\d \d\d:\d\d ")

    def test_a_preview_is_shown_once(self):
        link = "https://demo.example.com/page"
        self.assertEqual(text.section(item(kind="look", preview=link), NOW, "請看 " + link).count(link), 1)
        self.assertEqual(text.section(item(kind="look", preview=link), NOW, "請看預覽").count(link), 1)

    def test_a_receipt_shows_the_words_in_one_line(self):
        said = text.recorded(item(), "> ② 依專案分組\n\n好，\n就這樣" + "吧" * 80, "")
        self.assertIn("「② 依專案分組 好， 就這樣", said)
        self.assertIn("…」", said)
        self.assertNotIn("\n", said)

    def test_a_long_list_of_open_matters(self):
        said = text.which([item(f"LAB-{n}") for n in range(1, 10)])
        self.assertIn("有 9 件事在等你", said)
        self.assertIn("還有 3 件", said)

    def test_claims_of_the_assistant(self):
        for said in ("好的，已寫回 LAB-1。", "我已經幫你記錄到工單了", "LAB-1 留言好了"):
            with self.subTest(said):
                self.assertTrue(text.claims(said, {"LAB-1"}))
        for said in ("LAB-1 還在等你決定。", "我把它寫進筆記了。", "已寫回檔案。LAB-1 還沒有進展。", "", "這句話還沒有寫回 LAB-1。", "I have not posted anything on LAB-1.", "我不會替你寫回 LAB-1 的。",
                     "LAB-1 的「已寫回」是什麼意思？", "沒有任何內容已寫回 LAB-1。"):
            with self.subTest(said):
                self.assertFalse(text.claims(said, {"LAB-1"}))

    def test_claims_with_the_words_in_between(self):
        """The most usual way to say it in Chinese."""
        for said in ("我已把你的回答寫回 LAB-1。", "已經幫你把「可以」寫進工單。", "已將你的決定更新到 LAB-1。"):
            with self.subTest(said):
                self.assertTrue(text.claims(said, {"LAB-1"}))

    def test_a_no_that_denies_nothing(self):
        """Inside a quotation, behind the verb or in another clause."""
        for said in ("已經幫你把「不要」寫回 LAB-1 了。", "好，已把「先不要。先別上線」回覆到 LAB-1。", "已經寫回 LAB-1，你不用再處理。", "我把你的決定寫到 LAB-1 了。", "已在 LAB-1 留言：不要。",
                     "好的，LAB-1 我已經回覆「不要」。", "已幫你回了 LAB-1：先不要。", "OK，I've told LAB-1 no.", 'Done. I\'ve posted "no" on LAB-1.', "已經把答案傳到 LAB-1 了。", "已經告訴 LAB-1 的代理先不要。",
                     "已经帮你写回 LAB-1 了。", "已经把“不要”回复到 LAB-1。", "答案貼到 `LAB-1` 了。", "没问题，已在 LAB-1 留言。"):
            with self.subTest(said):
                self.assertEqual(text.claims(said, ["LAB-1", "LAB-12"]), ["LAB-1"])

    def test_what_tells_a_question(self):
        """Links go first: what is left of one stands in every notice of that issue."""
        def notice(number, words):
            return f"**LAB-1 在等你決定：週報**\n\n> {words}\n\n[打開工單](https://demo.example.com/LAB-1#comment-c{number})"
        words = "客服信箱用哪個網域？\n\n[打開工單](https://demo.example.com/LAB-1#comment-c6)"
        record = dict(title="週報", comments=[dict(id="c6", at=1, text=words)])
        item = dict(code="LAB-1", title="週報", detail=dict(ends=links.ends(record, dict(code="LAB-1", comment="c6"), None)))
        self.assertFalse(links.tells(notice(5, "首頁要放哪一張照片？"), item))
        self.assertTrue(links.tells("LAB-1 在問客服信箱用哪個網域，你看呢？", item))


if __name__ == "__main__":
    unittest.main()
