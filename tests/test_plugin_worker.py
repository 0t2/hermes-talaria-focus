import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests
import contextlib
import copy
import itertools
import logging
import os
import shutil
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from talaria_focus import board, chats, core, ledger, rules, text, turns, worker
from talaria_focus.board import BOARD, HAND
from talaria_focus.multica import Down, Missing
from tests.test_plugin_board import COMMANDS, Context, Hermes, constants
from tests.test_plugin_rules import comment, handoff, issue, run, wakeup

NOW = 1_800_000_000
MIN, HOUR = 60, 3600
CHAT, OTHER, LAB = (dict(profile=p, chat_id=c) for p, c in (("default", "chat-a"), ("default", "chat-b"), ("lab", "chat-c")))
ME = dict(id="m-robin", name="Robin")
LEAD, ANN, BOB = (f"00000000-0000-0000-0000-0000000000a{n}" for n in range(3))
ASK = "[WAIT-HUMAN] Which colour?"
GO = "請接續你手上的這一步"


class Crash(BaseException):
    """The process dies here. Not an Exception, so that nothing in the plugin can catch it."""


class Source:
    """Multica in memory, with the methods of multica.Multica. `rows` is the truth, `issues` what the last read brought."""

    def __init__(self, world):
        self.world, self.rows, self.issues, self.unread, self.gone, self.posted = world, {}, {}, {}, set(), {}
        self.down = self.refuse = self.first = None     # nothing can be read; comments are refused
        self.lag, self.works = set(), True              # issues whose changes the lists do not show yet; agents start on a comment
        self.broken = set()                             # issues whose history cannot be read
        self.people = {one: dict(name=name, runtime="rt-" + name, archived=False) for one, name in ((LEAD, "Lead"), (ANN, "Ann"), (BOB, "Bob"))}
        self.online, self.empty = {"rt-Lead": True, "rt-Ann": True, "rt-Bob": True}, set()

    def up(self):
        if self.down:
            raise Down("Could not reach the Multica server")

    def ready(self):
        return True

    def me(self):
        self.first = self.first or self.up() or ME
        return self.first

    def agents(self, fresh=False):
        self.up()
        return self.people

    def machines(self, fresh=False):
        self.up()
        return {k: dict(name=k, online=v) for k, v in self.online.items()}

    def spent(self, runtime):
        return runtime in self.empty

    def full(self, one):
        row = copy.deepcopy(self.rows[one])
        return row | dict(children=[r["code"] for r in self.rows.values() if r["parent"] == one and r["status"] not in rules.CLOSED])

    def read(self, now, last=None):
        self.up()
        old, start = self.issues, not self.issues
        early = min(last or now, now - 86400) - 600
        new = {i: old[i] if i in self.lag and i in old else self.full(i) for i, r in self.rows.items() if r["status"] not in rules.CLOSED or r["since"] >= early}
        dark = {i: new.pop(i) for i in self.broken & new.keys()}
        self.unread = {i: r | dict(mover="", comments=[], handoffs=[], runs=[], wakeups=[]) for i, r in dark.items() if i not in old}
        new |= {i: old[i] for i in dark if i in old}
        self.gone = old.keys() - self.rows.keys()
        self.issues = new
        return {i for i, r in new.items() if r != old.get(i) and not (start and r["status"] in rules.CLOSED and r["since"] < (last or now) - 600)}

    def reread(self, one, now):
        self.up()
        if one not in self.rows:
            self.issues = {i: r for i, r in self.issues.items() if i != one}
            return None
        if one in self.broken:
            raise Down("server error", http=500)
        self.issues = self.issues | {one: self.full(one)}
        return self.issues[one]

    def comment(self, one, words, parent, key):
        self.up()
        if self.refuse:
            raise self.refuse
        self.world.mark("before comment")
        old = self.posted.get(key)
        if not old:
            said = comment(self.world.now, words, "member", parent=parent or "")
            self.posted[key] = said["id"]
            self.rows[one]["comments"].append(said)
            if self.works:
                self.world.at(2, lambda: self.rows[one]["runs"].append(run(self.world.now, agent=ANN, trigger=[said["id"]])))
        self.world.mark("after comment")
        return dict(id=self.posted[key])

    def started(self, one, said):
        self.up()
        got = [r for r in self.rows[one]["runs"] if said in r["trigger"]]
        return dict(count=len(got), state="running" if got else "none", run=got[-1]["id"] if got else "", failed="", agent="Ann" if got else "")


class World:
    """One Mac: a clock, the Hermes boards, Multica, some chats, and a gateway process with the plugin in it.

    The worker's own loop runs in a thread that takes turns with the test, and all its waiting only moves the clock."""

    def __init__(self, root):
        self.now, self.until, self.root, self.set_back = NOW, NOW, root, 0
        self.hermes, self.multica = Hermes(lambda: self.now, root), Source(self)
        self.hermes.mark = self.mark
        self.hermes.installed["lab"] = "enabled"
        (root / "profiles/lab").mkdir(parents=True)
        self.settings, self.agenda, self.queue, self.order_ = {}, [], [], itertools.count()
        self.rows = {(c["profile"], c["chat_id"]): [] for c in (CHAT, OTHER, LAB)}
        self.typing, self.env, self.origin = set(), {}, None
        self.lose = self.deaf = self.agents_asked = 0       # wakes that get lost, answers to them that are never stored, turns that a chat's agent had to take
        self.slow = 0                                       # so many seconds the agent needs for its answer
        self.steps, self.armed, self.fuse, self.quiet = [], 0, None, False
        self.thread, self.killed, self.fault, self.trouble = None, False, None, []
        self.go, self.back = threading.Semaphore(0), threading.Semaphore(0)

    # Time

    def time(self):
        return self.now

    def monotonic(self):
        return self.now + self.set_back

    def at(self, seconds, what):
        self.agenda.append((self.now + seconds, next(self.order_), what))

    def advance(self, seconds):
        end = self.now + seconds
        while self.agenda and min(self.agenda)[0] <= end:
            event = min(self.agenda)
            self.agenda.remove(event)
            self.now = max(self.now, event[0])
            event[2]()
            self.deliver()
        self.now = max(self.now, end)
        self.deliver()

    def wait(self, seconds):
        """In place of the worker's halt event."""
        while self.now >= self.until and not self.killed:
            self.back.release()
            self.go.acquire()
        if self.killed:
            raise Crash
        self.advance(min(seconds, self.until - self.now))
        return False

    def run(self, minutes=0.0):
        """Let the gateway work for a while, starting it first when there is none. Ends early when the worker ends."""
        self.until = self.now + minutes * MIN
        if self.thread:
            self.go.release()
        else:
            self.boot()
        self.back.acquire()
        if self.fault:
            raise self.fault

    # The process

    def boot(self):
        self.hermes.asleep = set(self.hermes.installed)
        self.copies = {}
        for profile in self.hermes.installed:
            ctx = Context(self.hermes, profile)
            ctx.settings = self.settings
            self.copies[profile] = core.Focus(ctx)
            self.copies[profile].multica = lambda: self.multica
        self.multica.issues, self.multica.unread = {}, {}
        self.turns = {p: turns.Turns(f) for p, f in self.copies.items()}
        self.focus = self.copies["default"]
        lock = worker.claim(self.focus.folder)
        assert lock is not None
        self.worker = worker.Worker(self.focus, lock)
        self.worker.halt = self

        def live():
            try:
                self.worker.run()
            except Crash:
                pass
            except BaseException as e:                      # a fault of this test bench belongs to the test, not to a silent thread
                self.fault = e
            self.thread = None
            self.back.release()
        self.thread, self.killed = threading.Thread(target=live, daemon=True), False
        self.thread.start()

    def kill(self):
        if self.thread:
            self.killed = True
            self.go.release()
            self.back.acquire()

    def mark(self, what):
        if self.armed and not self.quiet:
            self.steps.append(what)
            if len(self.steps) == self.fuse:
                raise Crash(what)

    # Chats

    @contextlib.contextmanager
    def turn(self, chat, origin):
        before = self.env, self.origin, self.quiet
        self.env, self.origin, self.quiet = dict(HERMES_SESSION_PLATFORM="local", HERMES_SESSION_CHAT_ID=chat["chat_id"]), origin, True
        try:
            yield self.rows[chat["profile"], chat["chat_id"]], self.turns[chat["profile"]], "turn-%d" % next(self.order_)
        finally:
            self.env, self.origin, self.quiet = before

    def deliver(self):
        """The Hermes notifier. A chat in the middle of a turn gets the news afterwards."""
        if not self.thread:
            return
        self.queue += self.hermes.wakes()
        ready, self.queue = [q for q in self.queue if q[3]["chat_id"] not in self.typing], [q for q in self.queue if q[3]["chat_id"] in self.typing]
        for wake in ready:
            slug, card, kinds, chat = wake
            if self.lose:
                self.lose -= 1
                continue
            if chat["chat_id"] in self.typing:                  # with the answer to the wake before this one
                self.queue.append(wake)
                continue
            words = (f"[kanban] Task {card['id']} {kinds[-1]}; needs attention.\nTitle: {card['title'][:120]}\nAssignee: @{card['assignee']}\nBoard: {slug}\n\n"
                     "Check the result or decide the next step.\n\nThis is an automatic task-status notification.")
            with self.turn(chat, "kanban_wake") as (rows, copy_, one):
                got = copy_.before(turn_id=one, user_message=words, conversation_history=list(rows))
            self.agents_asked += not got
            if got or not self.slow:
                self.answer(chat, copy_, one, got["message"] if got else self.agent(card))
            else:
                self.typing.add(chat["chat_id"])
                self.at(self.slow, lambda *a, args=(chat, copy_, one, self.agent(card)): self.answer(*args))

    def answer(self, chat, copy_, one, said):
        """The end of a turn that a wake began, unless its process has died."""
        if self.turns[chat["profile"]] is not copy_:
            return
        self.typing.discard(chat["chat_id"])
        with self.turn(chat, "kanban_wake") as (rows, _, _):
            said = copy_.after(response_text=said, turn_id=one) or said
            if self.deaf:
                self.deaf -= 1
            else:
                rows.append(dict(role="assistant", content=said, timestamp=self.now))
            copy_.end(turn_id=one)

    agent = staticmethod(lambda card: "I looked at the card.")

    def begin(self, words="How is the weather?", chat=CHAT):
        """The user sends a message and the chat starts to work on it."""
        self.typing.add(chat["chat_id"])
        with self.turn(chat, None) as (rows, copy_, one):
            rows.append(dict(role="user", content=words, timestamp=self.now, display_metadata=dict(submission_id="s-" + one)))
            copy_.before(turn_id=one, user_message=words, conversation_history=list(rows))
        return one

    def finish(self, one, chat=CHAT):
        """The model answers, unless the plugin did, and the turn ends."""
        def model(request):
            return turns.response("It is fine.", "chat_completions", "m")
        with self.turn(chat, None) as (rows, copy_, _):
            said = copy_.around(request={}, next_call=model, turn_id=one, api_mode="chat_completions").choices[0].message.content
            said = copy_.after(response_text=said, turn_id=one) or said
            rows.append(dict(role="assistant", content=said, timestamp=self.now))
            copy_.end(turn_id=one)
        self.typing.discard(chat["chat_id"])
        return said

    def type(self, words, chat=CHAT):
        return self.finish(self.begin(words, chat), chat)

    def heard(self, chat=CHAT):
        """[(minutes since the start, what the chat shows)]"""
        return [((r["timestamp"] - NOW) / MIN, r["content"]) for r in self.rows[chat["profile"], chat["chat_id"]] if r["role"] == "assistant"]

    def said(self, chat=CHAT):
        return [words for _, words in self.heard(chat)]

    # Work

    def order(self, code="LAB-1", chat=CHAT, **more):
        """A chat had a card opened and that card opened this issue, an hour ago. An agent is at work on it."""
        made = self.now - HOUR
        one = self.multica.rows["i-" + code] = issue(code, url="https://m.example/" + code, **dict(since=made, created=made, runs=[run(made)]) | more)
        card = self.hermes.put("default", "Open the work", f"See {code}.", "done", created_at=made - 10)
        card["runs"].append(dict(started_at=made - 10, ended_at=made + 10, summary=""))
        self.subscribe(card, chat)
        return one

    def subscribe(self, card, chat, slug="default"):
        self.hermes.kanban(COMMANDS["kanban"].parse_args(["--board", slug, "notify-subscribe", "--platform", "local", "--chat-id", chat["chat_id"],
                                                         "--notifier-profile", chat["profile"], "--delivery-mode", "notify+wake", card["id"]]), "default")

    def rest(self, one, state="completed", **more):
        """The agent ends its run."""
        one["runs"][-1].update(ended=self.now, state=state, **more)

    def ask(self, one, words=ASK):
        self.rest(one)
        one["comments"].append(comment(self.now, words))
        return one

    def halt(self, one, reason="round_limit"):
        """Ann hands on to Bob, but Multica refuses and tells their leader instead. So nobody goes on."""
        self.rest(one)
        said = comment(self.now, f"[@Bob](mention://agent/{BOB}) please go on", by=ANN)
        one["comments"].append(said)
        one["handoffs"].append(handoff(self.now, reason=reason, to=LEAD, comment=said["id"]))
        return one

    def close(self, one, status="done", mover="agent"):
        self.rest(one)
        one.update(status=status, since=self.now, mover=mover)

    def ours(self):
        """What was written on Multica with the user's sign-in."""
        return [c["text"] for r in self.multica.rows.values() for c in r["comments"] if c["who"] == "member"]

    def known(self, key):
        """What the plugin remembers under this name."""
        with self.focus.ledger() as led:
            return led.get(key)


def stubs(world):
    """The Hermes modules that the plugin imports when it runs."""
    def module(name, **parts):
        out = types.ModuleType(name)
        vars(out).update(parts)
        return out

    @contextlib.contextmanager
    def reader(profile, patience_s=0):
        def rows(tip, how):
            return [types.SimpleNamespace(as_wire_row=lambda r=r: dict(r)) for r in world.rows[profile, tip][-how.limit:]]
        if profile != "default" and not (world.root / "profiles" / profile).is_dir():
            raise RuntimeError("no store of " + profile)
        yield types.SimpleNamespace(sessions=types.SimpleNamespace(get=lambda one: world.rows.get((profile, one))),
                                    lineage=types.SimpleNamespace(lineage=lambda one: (one,), tip=lambda one: one), messages=types.SimpleNamespace(read_transcript=rows))
    session = module("hermes_cli.plugin_session", turn_origin=lambda: world.origin, in_delegated_child=lambda: False, fork_origin=lambda: "", session_source=lambda: "gui")
    status = module("gateway.status", get_running_pid=lambda cleanup_stale=True: -1)
    context = module("gateway.session_context", get_session_env=lambda name, default="": world.env.get(name, default))
    messages = module("persistence.conversation.messages", TranscriptRead=lambda **k: types.SimpleNamespace(**k), TranscriptView=types.SimpleNamespace(DISPLAY=1))
    return constants(world.root) | {
        "gateway": module("gateway", status=status, session_context=context), "gateway.status": status, "gateway.session_context": context,
        "hermes_cli": module("hermes_cli", plugin_session=session), "hermes_cli.plugin_session": session,
        "persistence": module("persistence"), "persistence.conversation": module("persistence.conversation"), "persistence.conversation.messages": messages,
        "persistence_assembly": module("persistence_assembly", open_persistence_reader=reader, profile_scope=lambda p: types.SimpleNamespace(profile_dir=p))}


class Case(unittest.TestCase):
    def setUp(self):
        self.w = self.fresh()

    @contextlib.contextmanager
    def world(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            w = World(Path(folder).resolve())
            log = logging.getLogger("talaria-focus")
            handler = logging.Handler()
            handler.emit = lambda record: record.exc_info and w.trouble.append(f"{(w.now - NOW) / MIN:.1f}: {record.exc_info[1]!r}")

            def marked(real, name):
                def call(led, *args, **more):
                    w.mark("before " + name)
                    real(led, *args, **more)
                    w.mark("after " + name)
                return call
            for one in (patch.object(board, "hermes", w.hermes), patch("time.time", w.time), patch("time.monotonic", w.monotonic), patch("time.sleep", w.advance), patch.dict(sys.modules, stubs(w)),
                        patch.object(ledger.Ledger, "save", marked(ledger.Ledger.save, "save")), patch.object(ledger.Ledger, "set", marked(ledger.Ledger.set, "set")),
                        patch.object(log, "handlers", [handler]), patch.object(log, "propagate", False)):
                stack.enter_context(one)
            stack.callback(w.kill)
            yield w

    def fresh(self):
        return self.enterContext(self.world())

    def calm(self, w=None):
        """No pass failed."""
        self.assertEqual((w or self.w).trouble, [])


class TellingTest(Case):
    def test_a_question_that_lasts_is_told_once_in_the_right_chat(self):
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2", LAB)
        self.w.run(2.5)
        self.w.ask(one)
        self.w.ask(two, "[WAIT-HUMAN] Which size?")
        self.w.run(4.9)
        self.assertEqual((self.w.said(CHAT), self.w.said(LAB)), ([], []))
        self.w.run(0.6)
        self.w.run(180)
        for chat, code, words in ((CHAT, "LAB-1", "Which colour?"), (LAB, "LAB-2", "Which size?")):
            (minute, said), = self.w.heard(chat)
            self.assertLess(minute, 2.5 + 7)
            self.assertIn(f"{code} 在等你決定", said)
            self.assertIn("> " + words, said)
            self.assertIn(f"https://m.example/{code}#comment-", said)
        self.assertEqual((self.w.said(OTHER), self.w.agents_asked), ([], 0))
        self.assertEqual(self.w.hermes.shown(), {"LAB-1 在等你決定：Build part LAB-1": "blocked", "LAB-2 在等你決定：Build part LAB-2": "blocked"})
        self.calm()

    def test_a_question_that_ends_earlier_is_never_told(self):
        one, two, three = (self.w.order(f"LAB-{n}") for n in (1, 2, 3))
        self.w.run(2)
        for each in (one, two, three):
            self.w.ask(each)
        self.w.run(3)
        one["comments"].append(comment(self.w.now, "Blue", "member"))          # answered on Multica
        two["runs"].append(run(self.w.now))                                      # the agent found out by itself
        self.w.close(three, "cancelled", "member")
        self.w.run(60)
        self.assertEqual((self.w.said(), self.w.hermes.shown() or {}), ([], {}))
        self.calm()

    def test_the_five_minutes_count_from_the_newest_question(self):
        """The first one was over before anybody heard of it. The work was taken up again with another one."""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(2)
        self.w.close(one)
        self.w.run(26)
        one.update(status="in_progress", since=self.w.now, mover="agent")
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Which size?"))
        self.w.run(4.5)
        self.assertEqual([s for s in self.w.said() if "Which size?" in s], [])
        self.w.run(2)
        self.assertEqual(len([s for s in self.w.said() if "Which size?" in s]), 1)
        self.calm()

    def test_it_is_read_once_more_right_before_it_is_told(self):
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        self.w.ask(two)
        self.w.run(3)
        self.w.multica.lag = {"i-LAB-1", "i-LAB-2"}                             # the lists no longer show what happens
        one["comments"].append(comment(self.w.now, "Blue", "member"))
        two["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Red or green? Blue is gone."))
        self.w.run(10)
        (_, said), = self.w.heard()
        self.assertIn("Red or green? Blue is gone.", said)
        self.assertNotIn("LAB-1", said)
        self.calm()

    def test_several_matters_for_one_chat_are_one_message(self):
        one, two, three = (self.w.order(f"LAB-{n}") for n in (1, 2, 3))
        self.w.run(2)
        self.w.ask(one)
        self.w.ask(two, "[WAIT-HUMAN] Which size?")
        self.w.close(three)
        self.w.run(30)
        (_, said), = self.w.heard()
        self.assertTrue(said.startswith("Focus · **有 3 件事要告訴你**，其中 2 件在等你"))
        for words in ("LAB-1 在等你決定", "LAB-2 在等你決定", "LAB-3 做完了", "Which colour?", "Which size?"):
            self.assertIn(words, said)
        self.assertEqual(sorted(self.w.hermes.shown().values()), ["blocked", "blocked", "done"])
        self.calm()

    def test_two_messages_in_one_chat_keep_their_distance(self):
        """The phone shows only the first of two within a minute."""
        one, two, three = self.w.order("LAB-1"), self.w.order("LAB-2"), self.w.order("LAB-3", OTHER)
        self.w.run(2)
        self.w.ask(one)
        self.w.at(20, lambda: self.w.ask(two))
        self.w.at(20, lambda: self.w.ask(three))
        self.w.run(20)
        (first, a), (second, b) = self.w.heard()
        self.assertIn("LAB-1", a)
        self.assertIn("LAB-2", b)
        self.assertGreater((second - first) * MIN, 60)
        self.assertLess(second, 2 + 20 / 60 + 7)
        self.assertLess(self.w.heard(OTHER)[0][0], second)                      # another chat does not wait for this one
        self.calm()

    def test_finished_work_is_told_once_and_leaves_the_board_after_a_day(self):
        one = self.w.order()
        self.w.run(2)
        one["comments"].append(comment(self.w.now, "All pages are online."))
        self.w.close(one)
        self.w.run(30)
        (_, said), = self.w.heard()
        self.assertIn("LAB-1 做完了", said)
        self.assertIn("All pages are online.", said)
        self.assertEqual(self.w.hermes.shown(), {"LAB-1 做完了：Build part LAB-1": "done"})
        self.w.run(24.2 * 60)
        self.assertEqual((len(self.w.said()), self.w.hermes.shown()), (1, {}))
        self.calm()

    def test_a_matter_that_was_settled_leaves_the_board(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        one["comments"].append(comment(self.w.now, "Blue", "member"))
        self.w.run(3)
        self.assertEqual((len(self.w.said()), self.w.hermes.shown()), (1, {}))
        self.calm()

    def test_a_deleted_issue_leaves_the_board(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        del self.w.multica.rows["i-LAB-1"]
        self.w.run(3)
        self.assertEqual((len(self.w.said()), self.w.hermes.shown()), (1, {}))
        self.calm()

    def test_a_new_question_after_an_answer_is_told_again(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        one["comments"].append(comment(self.w.now, "Blue", "member"))
        self.w.run(10)
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Which size?"))
        self.w.run(10)
        self.assertEqual(["Which size?" in s for s in self.w.said()], [False, True])
        self.calm()

    def test_a_chat_without_the_plugin_gets_nothing(self):
        """A wake there would start the chat's own agent, which could decide in the user's place."""
        for state in (None, "disabled"):
            with self.subTest(state), self.world() as w:
                one = w.order("LAB-1", LAB)
                w.hermes.installed["lab"] = state
                w.run(2)
                w.ask(one)
                w.run(60)
                self.assertEqual((w.said(LAB), w.agents_asked), ([], 0))
                self.assertEqual(w.hermes.shown(), {"LAB-1 在等你決定：Build part LAB-1": "blocked"})
                self.calm(w)

    def test_a_deleted_chat_or_no_chat_at_all(self):
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        del self.w.rows["default", "chat-a"]
        self.w.hermes.gone.add(("default", "chat-a"))
        two["code"] = "LAB-9"                                                   # no card names this one
        self.w.ask(one)
        self.w.ask(two)
        self.w.run(60)
        self.assertEqual((self.w.said(OTHER), sorted(self.w.hermes.shown().values())), ([], ["blocked", "blocked"]))
        self.assertEqual(self.w.hermes.boards[BOARD]["subs"], [])
        self.calm()

    def test_old_matters_at_install_are_listed_and_not_told(self):
        one, two, three = (self.w.order(f"LAB-{n}") for n in (1, 2, 3))
        self.w.ask(one)
        self.w.halt(two)
        self.w.close(three)
        self.w.advance(2 * HOUR)
        self.w.run(120)
        self.assertEqual((self.w.said(), self.w.ours()), ([], []))
        self.assertEqual(self.w.hermes.shown(), {"LAB-1 在等你決定：Build part LAB-1": "blocked", "LAB-2 停住了：Build part LAB-2": "blocked"})
        self.calm()

    def test_a_new_question_on_an_old_matter(self):
        """What was asked before the install is only listed. What is asked there later is told, five minutes after it."""
        one = self.w.order()
        self.w.ask(one)
        self.w.advance(2 * HOUR)
        self.w.run(30)
        self.assertEqual(self.w.said(), [])
        self.w.at(60, lambda: one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Which size?")))
        self.w.run(5)
        self.assertEqual(self.w.said(), [])
        self.w.run(60)
        (at, said), = self.w.heard()
        self.assertIn("Which size?", said)
        self.assertNotIn("Which colour?", said)
        self.assertAlmostEqual(at, 156, delta=1.1)
        self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])
        self.calm()

    def test_the_list_shows_what_is_asked_now(self):
        """Nobody knows a chat for this one, so the list is the only place for it."""
        one = self.w.order()
        one["code"] = "LAB-9"                                                   # no card names it
        self.w.run(2)
        self.w.ask(one)
        self.w.run(30)
        card, = self.w.hermes.ours()
        self.assertIn("Which colour?", card["body"])
        for words in ("Which size?", "Which day?"):
            one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] " + words))
            self.w.run(2)
            self.assertIn(words, card["body"])
            self.w.run(24 * 60)
        self.assertEqual([e["kind"] for e in card["events"]].count("edited"), 2)
        self.assertEqual((len(self.w.hermes.ours()), card["status"], self.w.said()), (1, "blocked", []))
        self.calm()

    def test_work_that_was_finished_before_the_install(self):
        """Hermes reported a card at that time and only named the issue. It is no news any more and nothing to do."""
        one, card = self.w.order(), self.w.hermes.put("default", "Watch LAB-1", "", "running")
        self.w.subscribe(card, CHAT)
        self.w.agent = lambda card: "LAB-1 is opened."
        self.w.close(one)
        self.w.hermes("kanban", "complete", card["id"], "--summary=ready")
        self.w.advance(HOUR)
        self.w.run(60)
        self.assertEqual((self.w.said(), self.w.hermes.shown() or {}), (["Focus · 看板卡 t_00000003 做完了：Watch LAB-1\n\nLAB-1 is opened."], {}))
        self.calm()

    def test_hermes_own_message_is_still_on_its_way(self):
        """It tells the question, or Focus adds it there. So nobody says it in a second message, however long that takes."""
        for held, slow, answer in ((25 * MIN, 0, "LAB-1 asks you: Which colour?"), (25 * MIN, 0, "LAB-1 is opened."), (100, 0, "LAB-1 asks you: Which colour?"),
                                   (0, 200, "LAB-1 asks you: Which colour?"), (0, 200, "LAB-1 is opened.")):
            with self.subTest(answer, held=held, slow=slow), self.world() as w:
                one, card = w.order(), w.hermes.put("default", "Watch LAB-1", "", "running")
                w.subscribe(card, CHAT)
                w.agent, w.slow = lambda card, answer=answer: answer, slow
                w.run(2)
                w.ask(one)
                w.run(4)
                turn = held > 100 and w.begin("Rebuild everything")
                if held == 100:                                                 # Hermes has not even begun, and nobody can see why
                    w.typing.add(CHAT["chat_id"])
                    w.at(held + 30, lambda: w.typing.discard(CHAT["chat_id"]))
                w.at(30, lambda: w.hermes("kanban", "complete", card["id"], "--summary=LAB-1 is waiting"))
                w.run(held / MIN)
                if turn:
                    w.finish(turn)
                w.run(60)
                self.assertEqual((len(w.said()), answer in w.said()[-1], w.said()[-1].startswith("Focus · 看板卡 "), "也在等你" in w.said()[-1], sum("Which colour?" in s for s in w.said())), (1 + bool(turn), True, True, "opened" in answer, 1), w.said())
                self.calm(w)

    def test_a_newer_question_behind_one_that_hermes_told(self):
        """What Hermes has told counts as shown, so what is asked later is told like behind our own notice, and only once."""
        for wait, second, told in ((1, "LAB-1 is opened.", 1), (1, "LAB-1 asks you: And which size?", 0), (0, "LAB-1 is opened.", 1), (0, "LAB-1 asks you: And which size?", 0)):
            with self.subTest(second, wait=wait), self.world() as w:            # 0: Hermes tells it before the worker has read of it
                one, cards = w.order(), [w.hermes.put("default", f"Watch LAB-1 ({n})", "", "running") for n in (1, 2)]
                answers_ = ["LAB-1 asks you: Which colour?", second]
                w.agent = lambda card: answers_.pop(0)
                for card in cards:
                    w.subscribe(card, CHAT)
                w.run(2)
                w.ask(one)
                w.run(wait)
                w.hermes("kanban", "complete", cards[0]["id"], "--summary=ready")
                w.run(20)
                self.assertEqual(len(w.said()), 1)
                one["comments"].append(comment(w.now, "[WAIT-HUMAN] And which size?"))
                w.run(1)
                w.hermes("kanban", "complete", cards[1]["id"], "--summary=ready")
                w.run(60)
                self.assertEqual(sum("LAB-1 在等你決定" in s and "And which size?" in s for s in w.said()), told, w.said())
                self.assertEqual(sum("Which colour?" in s for s in w.said()), 1, w.said())
                self.calm(w)

    def test_a_late_report_about_an_older_question_that_ends_alike(self):
        """The chat's agent still talks about the first question when the second is open already. Whoever only looks at the last words would take it for told."""
        first, second = "The title: which colour would you like?", "The button: which colour would you like?"
        for wait in (0, 3, 7):                      # before the first is told by Focus, before the second is, and after that
            with self.subTest(wait), self.world() as w:
                one, card = w.order(), w.hermes.put("default", "Watch LAB-1", "", "running")
                w.agent = lambda card: "LAB-1 asks you: " + first
                w.subscribe(card, CHAT)
                w.run(2)
                w.ask(one, "[WAIT-HUMAN] " + first)
                w.run(1 if not wait else 10)
                one["comments"].append(comment(w.now, "[WAIT-HUMAN] " + second))
                w.run(wait)
                w.hermes("kanban", "complete", card["id"], "--summary=ready")
                w.run(40)
                self.assertEqual(sum("LAB-1 在等你決定" in s and second in s for s in w.said()), 1, w.said())
                self.assertFalse(any("重複" in s for s in w.said()), w.said())
                self.calm(w)

    def test_hermes_reports_a_card_about_the_same_question(self):
        """The chat's agent speaks first. Focus speaks only when that answer did not repeat the question."""
        for answer, told in (("LAB-1 asks you: Which colour?", 1), ("LAB-1 is opened.", 1), ("The card is done.", 1)):
            with self.subTest(answer), self.world() as w:
                one = w.order()
                w.agent = lambda card, answer=answer: answer
                w.run(2)
                card = w.hermes.put("default", "Watch LAB-1", "", "running")
                w.subscribe(card, CHAT)
                w.ask(one)
                w.at(30, lambda: w.hermes("kanban", "complete", card["id"], "--summary=LAB-1 is waiting"))
                w.run(30)
                self.assertEqual(sum("Which colour?" in s for s in w.said()), told, w.said())
                self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
                self.calm(w)

    def test_a_question_on_a_hermes_card_is_told_in_hermes_own_message(self):
        card = self.w.hermes.put("default", "Paint the wall", "", "running")
        self.w.subscribe(card, CHAT)
        self.w.run(2)
        self.w.hermes.comment(card, "Blue is cheaper.", "worker")
        self.w.hermes.block(card, "Which colour?", "needs_input")
        self.w.run(30)
        (minute, said), = self.w.heard()
        self.assertLess(minute, 2.2)
        for words in ("Which colour?", "Blue is cheaper.", f"看板卡 {card['id']} 在等你決定"):
            self.assertIn(words, said)
        self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])
        self.calm()

    def test_the_test_notice(self):
        self.w.run(1)
        self.w.type("hello")
        with self.w.focus.ledger() as led:
            led.set("test", self.w.now)
        self.w.run(20)
        self.assertEqual(self.w.said(), ["It is fine.", text.news(text.TEST)])
        self.assertEqual(self.w.hermes.shown(), {})
        self.calm()


    def test_the_card_that_opened_an_issue_is_archived(self):
        """The user tidies the Hermes board while the work goes on, and Hermes starts again."""
        one = self.w.order()
        self.w.run(30)
        card, = self.w.hermes.boards["default"]["cards"]
        self.w.hermes("kanban", "archive", card)
        self.w.run(2)
        self.w.kill()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(30)
        self.assertEqual(len(self.w.said()), 1)
        self.calm()

    def test_two_chats_that_name_one_issue(self):
        """Nobody guesses: it is only listed, unless one of them told the user already."""
        site = "https://shop.example/preview"
        for answer, chat in (("", None), ("The card is done.", CHAT), (f"LAB-1 can be seen here: {site}", CHAT)):
            with self.subTest(answer), self.world() as w:
                one = w.order()
                for title, where in (("Check LAB-1", CHAT), ("Compare LAB-1", OTHER)):
                    w.subscribe(w.hermes.put("default", title, "", "running"), where)
                w.hermes.boards["default"]["cards"].pop("t_%08x" % 1)["id"]      # the card that opened it is gone
                w.hermes.boards["default"]["subs"].pop(0)
                w.agent = lambda card, answer=answer: answer
                w.run(2)
                w.ask(one, f"[WAIT-HUMAN] Please look: {site}")
                one.update(status="in_review", since=w.now)
                card = next(c for c in w.hermes.boards["default"]["cards"].values() if c["title"] == "Check LAB-1")
                if answer:                                                      # Hermes reports a card about it in one of the chats
                    w.at(60, lambda: w.hermes("kanban", "complete", card["id"], "--summary=ready"))
                two = w.order("LAB-2", LAB)
                w.ask(two)
                w.run(30)
                self.assertEqual((sum(site in s for s in w.said()), w.said(OTHER), len(w.said(LAB))), (1 if chat else 0, [], 1), w.said())
                with w.focus.ledger() as led:
                    item = led.one("SELECT * FROM items WHERE code='LAB-1'")
                self.assertEqual((item["state"], item["chat"]), ("told", CHAT) if chat else ("listed", None))
                self.calm(w)

    def test_the_end_of_a_batch(self):
        rows = [self.w.order(f"LAB-{n}", title=f"Check page {n}") for n in range(1, 6)]
        self.w.run(2)
        for one in rows[:4]:
            self.w.close(one)
            self.w.run(8)
        self.assertEqual(self.w.said(), [])
        rows[4]["comments"].append(comment(self.w.now, "Page 5 is fine."))
        self.w.close(rows[4])
        self.w.run(30)
        said, = self.w.said()
        self.assertEqual((said.count(text.BATCH), "LAB-5 做完了" in said, "Page 5 is fine." in said), (1, True, True))
        self.calm()

    def test_the_last_one_of_a_batch_does_not_end_as_done(self):
        """Somebody still says once that all of it is over."""
        for minutes, how in ((8, dict(status="cancelled")), (1, dict(status="cancelled"))):
            with self.subTest(minutes=minutes, **how), self.world() as w:
                rows = [w.order(f"LAB-{n}", title=f"Check page {n}") for n in range(1, 6)]
                w.run(2)
                for one in rows[:4]:
                    w.close(one)
                    w.run(minutes)
                w.close(rows[4], **how)
                w.run(60)
                said, = w.said()
                self.assertEqual((said.count(text.BATCH), "LAB-4 做完了" in said), (1, True))
                self.assertEqual(w.hermes.shown(), {"LAB-4 做完了：Check page 4": "done"})
                self.calm(w)

    def test_the_end_of_a_batch_that_is_taken_back(self):
        """Within five minutes the last one is open again, so the batch goes on."""
        for how in ("done", "cancelled"):
            with self.subTest(how), self.world() as w:
                rows = [w.order(f"LAB-{n}", title=f"Check page {n}") for n in range(1, 6)]
                w.run(2)
                for one in rows[:4]:
                    w.close(one)
                w.run(20)
                w.close(rows[4], how)
                w.run(3)
                rows[4].update(status="in_progress", since=w.now)
                w.run(30)
                self.assertEqual(w.said(), [])
                w.close(rows[4], "cancelled")
                w.run(30)
                said, = w.said()
                self.assertEqual((said.count(text.BATCH), "LAB-4 做完了" in said), (1, True))
                self.calm(w)

    def test_a_batch_that_the_user_ends(self):
        """They know that it is over."""
        for how in ("done", "cancelled"):
            with self.subTest(how), self.world() as w:
                rows = [w.order(f"LAB-{n}", title=f"Check page {n}") for n in range(1, 6)]
                w.run(2)
                for one in rows[:4]:
                    w.close(one)
                w.run(20)
                w.close(rows[4], how, "member")
                w.run(60)
                self.assertEqual((w.said(), w.hermes.shown() or {}), ([], {}))
                self.calm(w)

    def test_a_batch_that_takes_three_days(self):
        rows = [self.w.order(f"LAB-{n}", title=f"Check page {n}") for n in range(1, 6)]
        self.w.run(2)
        for one in rows[:4]:
            self.w.close(one)
            self.w.run(24 * 60)
        self.assertEqual((self.w.said(), self.w.hermes.shown() or {}), ([], {}))
        self.w.close(rows[4])
        self.w.run(30)
        said, = self.w.said()
        self.assertEqual((said.count(text.BATCH), "LAB-5 做完了" in said), (1, True))
        self.calm()

    def test_finished_work_that_hermes_did_not_mention(self):
        """A card names the issue and ends at the same time. Only an answer that tells the end of the issue counts."""
        for answer, chat, told in (("I opened LAB-1.", "", 1), ("LAB-1 is done.", "", 0), ("LAB-1 已經上線了", "", 0), ("The new page is online.", "", 0),
                                   ("LAB-1 開好了，代理已經開始做。", "", 1), ("LAB-2 完成了，LAB-1 還在進行。", "", 1), ("LAB-1 還沒完成，我會繼續看。", "", 1),
                                   ("I opened LAB-1.", "before", 1), ("I opened LAB-1.", "meanwhile", 1), ("LAB-1 is done.", "meanwhile", 0)):
            with self.subTest(answer, chat=chat), self.world() as w:
                card = w.hermes.put("default", "Open the work", "See LAB-1.", "running")
                card["runs"].append(dict(started_at=w.now, ended_at=None, summary=""))
                w.subscribe(card, CHAT)
                w.agent = lambda card, answer=answer: answer
                one = w.multica.rows["i-LAB-1"] = issue("LAB-1", since=w.now + 5, created=w.now + 5, runs=[run(w.now + 5)])
                w.run(6)
                w.close(one)
                w.run(1)
                if chat:                                                        # an answer that has nothing to do with the report
                    w.type("How is the weather?")
                w.run(1)
                turn = chat == "meanwhile" and w.begin("And tomorrow?")
                w.hermes("kanban", "complete", card["id"], "--summary=Opened LAB-1")
                if turn:
                    w.run(1.5)
                    w.finish(turn)
                w.run(60)
                self.assertEqual(sum("LAB-1 做完了" in s for s in w.said()), told, w.said())
                self.calm(w)

    def test_finished_work_whose_report_is_still_on_its_way(self):
        """Until Hermes' own report stands in the chat, an answer about the weather tells nothing. In the chat that ordered the work everybody waits for it,
        and in another chat only for a minute."""
        for where, turn, slow, answer, lose, told, latest in (
                (CHAT, 0, 0, "", 1, 1, 16), (CHAT, 0, 480, "LAB-1 is done.", 0, 0, 0), (CHAT, 0, 480, "I opened LAB-1.", 0, 1, 18), (CHAT, 20, 100, "I opened LAB-1.", 0, 1, 33),
                (OTHER, 0, 280, "LAB-1 is done.", 0, 0, 0), (OTHER, 180, 0, "LAB-1 is done.", 0, 1, 14)):
            with self.subTest(answer, chat=where["chat_id"], turn=turn, slow=slow, lose=lose), self.world() as w:
                one, card = w.order(), w.hermes.put("default", "Watch LAB-1", "", "running")
                w.subscribe(card, where)
                w.agent, w.slow, w.lose = lambda card, answer=answer: answer, slow, lose
                w.run(6)
                w.close(one)
                w.run(0.5)
                w.type("How is the weather?", where)
                busy = turn and w.begin("Rebuild everything", where)
                w.run(0.5)
                w.hermes("kanban", "complete", card["id"], "--summary=ready")
                w.run(turn)
                if busy:
                    w.finish(busy, where)
                w.run(60)
                ours = [at for at, said in w.heard() if "LAB-1 做完了" in said]
                self.assertEqual(len(ours), told, (w.heard(), w.heard(OTHER)))
                self.assertLess(max(ours, default=-1), latest)
                self.calm(w)

    def test_finished_work_that_the_first_of_two_reports_has_told(self):
        for where in (CHAT, OTHER):
            with self.subTest(where["chat_id"]), self.world() as w:
                one, cards, answers_ = w.order(), [w.hermes.put("default", f"Watch LAB-1 ({n})", "", "running") for n in (1, 2)], ["LAB-1 is done.", "I will check LAB-1 again."]
                w.agent = lambda card, answers_=answers_: answers_.pop(0)
                for card in cards:
                    w.subscribe(card, where)
                w.run(2)
                w.close(one)
                for card in cards:
                    w.run(1)
                    w.hermes("kanban", "complete", card["id"], "--summary=ready")
                w.run(60)
                self.assertEqual(w.said() + w.said(OTHER), [f"Focus · 看板卡 {c['id']} 做完了：{c['title']}\n\n{said}" for c, said in zip(cards, ("LAB-1 is done.", "I will check LAB-1 again."))])
                self.calm(w)

    def test_the_first_of_two_cards_is_done(self):
        """Both stay in the chat, and only the end of the last one has the mark. Who ordered them is what the worker has noted."""
        cards = [self.w.hermes.put("default", f"Step {n}", "", "running") for n in (1, 2)]
        for card in cards:
            self.w.subscribe(card, CHAT)
        self.w.run(2)
        for card in cards:
            self.w.hermes("kanban", "complete", card["id"], "--summary=ready")
            self.w.run(10)
        self.assertEqual(self.w.said(), ["I looked at the card.", f"Focus · 看板卡 {cards[1]['id']} 做完了：Step 2\n\nI looked at the card."])
        self.calm()

    def test_a_batch_with_one_that_cannot_be_read(self):
        """Hermes starts anew. The only open one of the batch is in the lists, but not its history."""
        rows = [self.w.order(f"LAB-{n}", title=f"Check page {n}") for n in range(1, 6)]
        self.w.run(2)
        for one in rows[:4]:
            self.w.close(one)
            self.w.run(1)
        self.w.kill()
        self.w.multica.broken = {"i-LAB-5"}
        self.w.run(60)
        self.assertEqual(self.w.said(), [])
        self.w.multica.broken = set()
        self.w.run(10)
        self.w.close(rows[4])
        self.w.run(30)
        said, = self.w.said()
        self.assertIn("LAB-5 做完了", said)
        self.calm()

    def test_what_waits_costs_nothing(self):
        """Nineteen of twenty are done and wait for the last one, perhaps for days, when closed ones have left the lists. Or an agent may still settle a question."""
        def hour(finished, asked=0, before=30):
            with self.world() as w:
                rows, looked = [w.order(f"LAB-{n}", title=f"Check page {n}") for n in range(20)], []
                w.run(2)
                for one in rows[:finished]:
                    w.close(one)
                for one in rows[:asked]:
                    one["comments"].append(comment(w.now, ASK))                  # and its run goes on
                w.run(before)
                real = w.multica.reread
                w.multica.reread = lambda *a: looked.append(a) or real(*a)
                w.hermes.calls.clear()
                w.run(60)
                self.calm(w)
                return len(looked), len(w.hermes.calls)
        (_, calls), *hours = hour(0), hour(19), hour(19, before=26 * 60), hour(0, asked=5)
        self.assertEqual([looked for looked, _ in hours], [0, 0, 0])
        self.assertLessEqual(max(n for _, n in hours), calls)

    def test_a_question_that_is_said_once_more(self):
        """It has been waiting since the first time."""
        for again in ((), (4,), (4, 8, 12)):
            with self.subTest(again), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one)
                w.run(10)
                for minutes in (0, *again):
                    w.at(minutes * MIN, lambda: one["comments"].append(comment(w.now, "[WAIT-HUMAN] Which font?")))
                w.run(60)
                (_, first), (minute, second) = w.heard()
                self.assertIn("Which font?", second)
                self.assertLess(minute, 12 + 7)
                self.calm(w)

    def test_a_preview_while_somebody_still_works_on_it(self):
        """Who works on the issue may change it once more. Longer than half an hour nobody waits for that."""
        for ends, earliest in ((10, 10), (90, 30)):
            with self.subTest(ends=ends), self.world() as w:
                one = w.order()
                w.run(2)
                one["comments"].append(comment(w.now, "[WAIT-HUMAN] Ready: https://demo.example.com/page"))
                w.at(ends * MIN, lambda: w.rest(one))
                w.run(120)
                (minute, said), = w.heard()
                self.assertIn("LAB-1 做好了，等你看", said)
                self.assertGreaterEqual(minute, 2 + earliest)
                self.assertLess(minute, 2 + earliest + 2.5)
                self.calm(w)

    def test_a_stop_that_hermes_has_told(self):
        for answer, told in (("LAB-1 停住了：最後一次執行失敗，要我再接一次嗎？", 0), ("LAB-1 正在處理，晚點再看。", 1), ("LAB-1 正在處理。LAB-2 停住了。", 1)):
            for reason in ("runtime_timeout", "round_limit"):
                with self.subTest(answer, reason=reason), self.world() as w:
                    w.settings["auto_restart"] = False
                    one = w.order()
                    card = w.hermes.put("default", "Watch LAB-1", "", "running")
                    w.subscribe(card, CHAT)
                    w.agent = lambda card, answer=answer: answer
                    w.run(2)
                    w.halt(one) if reason == "round_limit" else w.rest(one, "failed", reason=reason)
                    w.run(1)
                    w.hermes("kanban", "complete", card["id"], "--summary=LAB-1 failed")
                    w.run(60)
                    self.assertEqual([not s.endswith(answer) and "LAB-1 停住了" in s for s in w.said()], [False] + [True] * told, w.said())
                    self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
                    self.calm(w)

    def test_a_stop_that_hermes_is_about_to_tell(self):
        """Its card ended right before the five minutes were over. The chat gets a little longer to say something about it."""
        self.w.settings["auto_restart"] = False
        one, card = self.w.order(), self.w.hermes.put("default", "Watch LAB-1", "", "running")
        self.w.subscribe(card, CHAT)
        self.w.run(2)
        self.w.halt(one)
        self.w.run(4.7)
        self.w.lose = 1
        self.w.hermes("kanban", "complete", card["id"], "--summary=LAB-1 stopped")
        self.w.run(30)
        (minute, said), = self.w.heard()
        self.assertIn("LAB-1 停住了", said)
        self.assertGreater(minute, 8)
        self.assertLess(minute, 10)
        self.calm()

    def test_a_stop_that_hermes_has_told_still_goes_on(self):
        """The user need not answer when Focus can let the agents go on."""
        one, card = self.w.order(), self.w.hermes.put("default", "Watch LAB-1", "", "running")
        self.w.subscribe(card, CHAT)
        self.w.agent = lambda card: "LAB-1 停住了，要我再接一次嗎？"
        self.w.run(2)
        self.w.halt(one)
        self.w.run(1)
        self.w.hermes("kanban", "complete", card["id"], "--summary=LAB-1 stopped")
        self.w.run(60)
        self.assertEqual((len(self.w.ours()), len(self.w.said())), (1, 1))
        self.calm()

    def test_finished_work_that_hermes_reported_in_another_chat(self):
        """What the ordering chat talks about meanwhile says nothing about that report."""
        for answer, told in (("LAB-1 is done.", 0), ("I will check LAB-1 again.", 1)):
            with self.subTest(answer), self.world() as w:
                one = w.order()
                other = w.hermes.put("default", "Check LAB-1", "", "running")
                w.subscribe(other, OTHER)
                w.agent = lambda card, answer=answer: answer
                w.run(2)
                w.close(one)
                w.run(1)
                w.hermes("kanban", "complete", other["id"], "--summary=ready")
                w.type("How is the weather?")
                w.run(60)
                self.assertEqual(sum("LAB-1 做完了" in s for s in w.said()), told, (w.said(), w.said(OTHER)))
                self.calm(w)

    def test_a_second_question_with_the_same_words_in_it(self):
        """The first one stands in the chat with our own heading. A card's report comes at the same time, so the chat is read before the second is told."""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one, "[WAIT-HUMAN] Shall we remove the old backup?")
        while not self.w.said():
            self.w.run(0.1)
        one["comments"].append(comment(self.w.now, "go on", "member"))
        one["runs"].append(run(self.w.now))
        self.w.run(0.3)
        card = self.w.hermes.put("default", "Watch LAB-1", "", "running")
        self.w.subscribe(card, CHAT)
        self.w.ask(one, "[WAIT-HUMAN] Shall we remove the old backup of the live shop?")
        self.w.at(30, lambda: self.w.hermes("kanban", "complete", card["id"], "--summary=ready"))
        self.w.run(20)
        self.assertEqual(sum("the live shop" in s for s in self.w.said()), 1, self.w.said())
        self.calm()

    def test_a_newer_question_behind_one_that_was_told(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(20)
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] And which size?"))
        asked = (self.w.now - NOW) / MIN
        self.w.run(4)
        self.assertEqual(len(self.w.said()), 1)
        self.w.run(60)
        first, second = self.w.heard()
        self.assertIn("And which size?", second[1])
        self.assertLess(second[0], asked + 7)
        self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])
        card, = (c for c in self.w.hermes.ours() if c["status"] != "archived")
        self.assertIn("And which size?", card["body"])                          # the list shows what is open now
        self.calm()

    def test_work_that_may_still_settle_a_question_is_waited_for(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        one["runs"].append(run(self.w.now))
        self.w.run(20)
        self.assertEqual((self.w.said(), self.w.hermes.shown() or {}), ([], {}))
        self.w.rest(one)
        self.w.run(3)
        self.assertEqual(len(self.w.said()), 1)

    def test_finished_work_first_seen_a_day_late(self):
        """The Mac was off. The card must not go before the message arrived, nor right after it."""
        one = self.w.order()
        self.w.run(2)
        self.w.kill()
        self.w.close(one)
        self.w.advance(30 * HOUR)
        self.w.run(20)
        self.assertEqual((len(self.w.said()), list(self.w.hermes.shown().values())), (1, ["done"]))
        self.w.run(25 * 60)
        self.assertEqual((len(self.w.said()), self.w.hermes.shown()), (1, {}))
        self.calm()

    def test_what_disappeared_while_hermes_was_off(self):
        issue_, card = self.w.order(), self.w.hermes.put("default", "Paint the wall", "", "running")
        gone = self.w.hermes.put("default", "Paint the door", "", "running")
        for each in (card, gone):
            self.w.subscribe(each, OTHER)
        self.w.run(2)
        self.w.ask(issue_)
        for each in (card, gone):
            self.w.hermes.block(each, "Which colour?", "needs_input")
        self.w.run(10)
        self.assertEqual(len(self.w.hermes.shown()), 3)
        self.w.kill()
        del self.w.multica.rows["i-LAB-1"]
        self.w.hermes("kanban", "archive", card["id"])
        del self.w.hermes.boards["default"]["cards"][gone["id"]]
        self.w.hermes.boards["default"]["subs"] = [s for s in self.w.hermes.boards["default"]["subs"] if s["task_id"] != gone["id"]]
        self.w.run(3)
        self.assertEqual(self.w.hermes.shown(), {})
        self.calm()

    def test_another_board_is_removed(self):
        self.w.hermes("kanban", "boards", "create", "shop")
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(4)
        self.w.hermes("kanban", "boards", "rm", "shop", "--delete")
        self.w.run(2)
        self.assertEqual(len(self.w.said()), 1)
        self.calm()

    def test_many_waiting_cards(self):
        self.w.hermes("kanban", "boards", "create", BOARD)
        self.w.run(1)
        with self.w.focus.ledger() as led:
            for n in range(250):
                self.w.multica.rows[f"i{n}"] = self.w.ask(issue(f"OLD-{n}", id=f"i{n}", since=NOW - HOUR, created=NOW - HOUR, runs=[run(NOW - HOUR)]))
        self.w.run(12)
        self.assertEqual(len(self.w.hermes.shown()), 250)
        self.calm()


class QuietTest(Case):
    """The phone shows only the first of two messages within a minute. A chat is quiet 65 seconds after its last answer."""

    def question(self, code="LAB-1", words=ASK, minutes=2.0):
        one = self.w.order(code)
        self.w.run(minutes)
        return self.w.ask(one, words)

    def note(self):
        with self.w.focus.ledger() as led:
            return led.rows("SELECT * FROM notices ORDER BY id")

    def test_after_any_answer_in_the_chat(self):
        self.question()
        self.w.at(4 * MIN + 58, lambda: self.w.type("How is the weather?"))
        self.w.run(20)
        (answer, _), (told, said) = self.w.heard()
        self.assertIn("Which colour?", said)
        self.assertGreaterEqual((told - answer) * MIN, 65)
        self.assertLess((told - answer) * MIN, 75)                              # as soon as it is quiet, not at the next full minute
        self.assertLess(told, 2 + 7)
        self.calm()

    def test_a_chat_that_is_busy_for_40_minutes(self):
        self.question()
        self.w.run(1)
        turn = self.w.begin("Rebuild everything")
        self.w.run(13.5)                                                        # due at 7, and it waits ten minutes from then
        self.assertEqual(([n["rung"] for n in self.note()], self.w.queue), ([], []))
        self.w.run(2)
        self.assertEqual((len(self.note()), len(self.w.queue)), (1, 1))
        self.w.run(24)
        self.w.finish(turn)
        self.w.run(30)
        self.assertEqual(["Which colour?" in s for s in self.w.said()], [False, True], self.w.said())
        self.assertEqual((len(self.note()), self.note()[0]["state"]), (1, "read"))
        self.calm()

    def test_a_long_turn_that_ends_in_the_tenth_minute(self):
        """The ten minutes are only for a chat that stays busy. Behind an answer the phone needs its distance."""
        for minutes in (9, 9.7, 9.95):
            with self.subTest(minutes), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one)
                w.run(4)
                turn = w.begin("Please write the long report")
                w.at((1 + minutes) * MIN, lambda: w.finish(turn))               # the message waits since the seventh minute
                w.run(30)
                (answer, _), (told, _) = w.heard()
                self.assertGreater((told - answer) * MIN, 60)
                self.calm(w)

    def test_one_wake_at_a_time_waits_behind_a_turn(self):
        """They would all come in the same moment, and the phone shows only the first."""
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        turn = self.w.begin("Rebuild everything")
        self.w.run(20)
        one["comments"].append(comment(self.w.now, "Blue", "member"))           # over before anybody heard of it
        one["runs"].append(run(self.w.now))
        self.w.run(3)
        self.w.close(two)
        self.w.run(30)
        self.assertEqual(len(self.w.queue), 1)
        self.w.finish(turn)
        self.w.run(30)
        _, said = self.w.said()
        self.assertEqual(("LAB-2 做完了" in said, "Which colour?" in said), (True, False))
        self.calm()

    def test_a_message_that_cannot_join_waits_until_the_first_was_heard(self):
        """A receipt or the test notice is no matter that can be taken along."""
        self.question()
        self.w.run(1)
        turn = self.w.begin("Rebuild everything")
        self.w.run(20)
        self.assertEqual(len(self.w.queue), 1)
        with self.w.focus.ledger() as led:
            led.set("test", self.w.now)
        self.w.run(30)
        self.assertEqual(len(self.w.queue), 1)
        self.w.finish(turn)
        self.w.run(30)
        _, (first, one), (second, two) = self.w.heard()
        self.assertEqual(("Which colour?" in one, two), (True, text.news(text.TEST)))
        self.assertGreater((second - first) * MIN, 60)
        self.assertLess(second - first, 3)
        self.calm()

    def test_what_comes_later_joins_the_message_that_waits(self):
        """A turn waits three hours for an approval. Afterwards there is one message, with the newest words."""
        one, two, three = (self.w.order(f"LAB-{n}") for n in (1, 2, 3))
        self.w.run(2)
        self.w.ask(one)
        turn = self.w.begin("Rebuild everything")
        self.w.run(20)
        self.w.ask(two, "[WAIT-HUMAN] Which size?")
        self.w.run(20)
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Red or green? Blue is gone."))
        self.w.close(three)
        self.w.run(140)
        self.w.finish(turn)
        self.w.run(30)
        _, said = self.w.said()
        self.assertEqual([said.count(w) for w in ("Red or green?", "Which size?", "LAB-3 做完了", "Which colour?")], [1, 1, 1, 0])
        self.assertEqual(sorted(self.w.hermes.shown().values()), ["blocked", "blocked", "done"])
        self.calm()

    def test_a_newer_question_and_another_matter_in_the_message_that_waits(self):
        """The newer question is not five minutes old when the other matter joins. The text and what counts as shown stay the same thing."""
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        turn = self.w.begin("Rebuild everything")
        self.w.run(20)
        self.w.ask(two, "[WAIT-HUMAN] Which size?")
        self.w.run(3)
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] May I delete the old data?"))
        self.w.run(20)
        self.w.finish(turn)
        self.w.run(180)
        _, said = self.w.said()
        self.assertEqual([said.count(w) for w in ("Which colour?", "May I delete the old data?", "Which size?")], [0, 1, 1])
        self.calm()

    def test_a_question_that_is_settled_while_the_chat_is_busy(self):
        """Before and after the wake was made: the user hears nothing of it a second time."""
        for minutes, heard in ((8, 0), (25, 1)):
            with self.subTest(minutes), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one)
                turn = w.begin("Rebuild everything")
                w.run(minutes)
                one["comments"].append(comment(w.now, "Blue", "member"))
                w.run(5)
                w.finish(turn)
                w.run(30)
                self.assertEqual((len(w.said()) - 1, w.hermes.shown() or {}), (heard, {}), w.said())     # Hermes cannot take a queued wake back
                self.assertNotIn("Which colour?", "".join(w.said()))
                self.calm(w)

    def test_a_card_question_in_a_busy_chat_is_told_by_hermes_alone(self):
        for kind in ("needs_input", None):
            with self.subTest(kind), self.world() as w:
                card = w.hermes.put("default", "Paint the wall", "", "running")
                w.subscribe(card, CHAT)
                w.run(2)
                turn = w.begin("Rebuild everything")
                w.hermes.block(card, "Which colour?", kind)
                w.run(25)
                w.finish(turn)
                w.run(30)
                self.assertEqual(sum("Which colour?" in s for s in w.said()), 1, w.said())
                self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
                self.calm(w)

    def test_a_restart_of_hermes_ends_every_turn(self):
        self.question()
        self.w.begin("Rebuild everything")
        self.w.run(4)
        self.w.kill()
        self.w.typing.clear()
        self.w.run(5)
        self.assertEqual(len([s for s in self.w.said() if "Which colour?" in s]), 1)
        self.calm()

    def test_a_message_written_down_before_a_long_weekend(self):
        self.question()
        with patch.object(worker.Worker, "post", side_effect=Crash):
            self.w.run(8)
        self.w.advance(60 * HOUR)
        self.w.run(5)
        self.assertEqual(len(self.w.said()), 1)
        self.calm()

    def test_the_clock_is_set_back(self):
        self.question()
        self.w.run(2.5)
        self.w.now, self.w.set_back = self.w.now - HOUR, HOUR                   # while the worker rests
        passes, step = [], worker.Worker.step
        with patch.object(worker.Worker, "step", lambda one, now: (passes.append(now), step(one, now))[1]):
            self.w.run(12)
        self.assertGreater(len(passes), 9)
        self.calm()


class CrashTest(Case):
    """The process dies before or after each single command and write. A new one goes on from what is on disk."""

    def every_step(self, places, prepare, check, calm=True, only=None, skip=(), limit=150):
        def armed(real, w):
            def call(*args, **more):
                w.armed += 1
                try:
                    return real(*args, **more)
                finally:
                    w.armed -= 1
            return call
        total = None
        for n in itertools.count():
            if n and n != total and (n in skip or only and n not in only):
                continue
            with self.world() as w, contextlib.ExitStack() as stack:
                w.fuse = n                                  # with 0 nothing happens: the number of steps
                prepare(w)
                for owner, name in places:
                    stack.enter_context(patch.object(owner, name, armed(getattr(owner, name), w)))
                w.run(12)
                step = w.steps[n - 1] if n else "no crash"
                if n:
                    self.assertIsNone(w.thread, step)       # it did die
                    w.advance(20)
                    w.run(14)
                with self.subTest(n=n, step=step):
                    check(w)
                    if calm:
                        self.calm(w)
                total = len(w.steps) if total is None else total
            if n >= total:
                break
            self.assertLess(n, limit)
        self.assertGreater(total, 5)

    SENDING = (worker.Worker, "say"), (worker.Worker, "send"), (worker.Worker, "post"), (worker.Worker, "resend")

    def test_a_newer_question(self):
        """The matter has a card already, and that card rang before."""
        def prepare(w):
            one = w.order()
            w.run(2)
            w.ask(one)
            w.run(10)
            one["comments"].append(comment(w.now, "[WAIT-HUMAN] And which size?"))

        def check(w):
            self.assertEqual(["And which size?" in s for s in w.said()], [False, True], w.said())
            self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
        self.every_step(self.SENDING, prepare, check)

    def test_one_question(self):
        def prepare(w):
            one = w.order()
            w.run(2)
            w.ask(one)

        def check(w):
            self.assertEqual(["Which colour?" in s for s in w.said()], [True], w.said())
            self.assertEqual(w.hermes.shown(), {"LAB-1 在等你決定：Build part LAB-1": "blocked"})
        self.every_step(self.SENDING, prepare, check)

    def test_a_question_and_a_finished_one_together(self):
        def prepare(w):
            one, two = w.order("LAB-1"), w.order("LAB-2")
            w.run(2)
            w.ask(one)
            w.close(two)

        def check(w):
            self.assertEqual([s.count("LAB-1 在等你決定") * s.count("LAB-2 做完了") for s in w.said()], [1], w.said())
            self.assertEqual(sorted(w.hermes.shown().values()), ["blocked", "done"])
        self.every_step(self.SENDING, prepare, check)

    def test_passes_go_on_after_a_crash_behind_a_finished_card(self):
        """Hermes refuses to complete a card twice."""
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        self.w.close(two)
        finish = board.Boards.finish

        def last(*args):
            finish(*args)
            raise Crash
        with patch.object(board.Boards, "finish", last):
            self.w.run(8)
        self.assertIsNone(self.w.thread)
        self.w.run(5)
        self.assertEqual(len(self.w.said()), 1)
        self.calm()

    def test_finished_work_alone(self):
        def prepare(w):
            one = w.order()
            w.run(2)
            w.close(one)

        def check(w):
            self.assertEqual(["LAB-1 做完了" in s for s in w.said()], [True], w.said())
            self.assertEqual(w.hermes.shown(), {"LAB-1 做完了：Build part LAB-1": "done"})
        self.every_step(self.SENDING, prepare, check)

    def test_a_message_that_is_no_matter_of_its_own(self):
        def prepare(w):
            w.run(1)
            w.type("hello")
            with w.focus.ledger() as led:
                led.set("test", w.now)

        def check(w):
            self.assertEqual(w.said()[1:], [text.news(text.TEST)])
            self.assertEqual(w.hermes.shown(), {})
        self.every_step(self.SENDING, prepare, check)

    def test_the_second_try(self):
        """The first message never arrived. The crash comes while it is said again."""
        def prepare(w):
            one = w.order()
            w.run(2)
            w.ask(one)
            w.deaf = 1

        def check(w):
            self.assertEqual(["Which colour?" in s for s in w.said()], [True], w.said())
            self.assertEqual(w.hermes.shown(), {"LAB-1 在等你決定：Build part LAB-1": "blocked"})
        self.every_step([(worker.Worker, "resend")], prepare, check)

    def test_a_restart(self):
        def prepare(w):
            one = w.order()
            w.run(2)
            w.halt(one)

        def check(w):
            self.assertEqual(["Bob" in s and GO in s for s in w.ours()], [True], w.ours())
            self.assertEqual(sum(bool(r["trigger"]) for r in w.multica.rows["i-LAB-1"]["runs"]), 1)
            self.assertEqual((w.said(), w.hermes.shown() or {}), ([], {}))
        self.every_step([(core.Focus, "carry_on")], prepare, check)

    def test_a_restart_while_a_look_is_open(self):
        """What Focus wrote itself is no word from the user, also when it died before it could note that."""
        def prepare(w):
            one = w.order()
            w.run(2)
            w.ask(one, "[WAIT-HUMAN] Please look https://demo.example.com/page")
            w.run(8)
            w.halt(one)

        def check(w):
            self.assertEqual((len(w.ours()), [s.count("LAB-1 做好了，等你看") for s in w.said()]), (1, [1]))
            self.assertEqual(w.hermes.shown(), {"LAB-1 做好了，等你看：Build part LAB-1": "blocked"})
        self.every_step([(core.Focus, "carry_on")], prepare, check)

    def test_a_restart_that_is_refused(self):
        def prepare(w):
            one = w.order()
            w.run(2)
            w.multica.refuse = Missing("comment not found")
            w.halt(one)

        def check(w):
            self.assertEqual([text.WHY["unsent"] in s for s in w.said()], [True], w.said())
            self.assertEqual(w.hermes.shown(), {"LAB-1 停住了：Build part LAB-1": "blocked"})
        self.every_step([(worker.Worker, "choose"), (worker.Worker, "check_restart")], prepare, check)

    def test_a_listed_question_that_finds_its_chat(self):
        """The card that names the issue shows up later."""
        def prepare(w):
            one = w.multica.rows["i-LAB-1"] = issue("LAB-1", since=w.now, created=w.now, runs=[run(w.now)])
            w.run(2)
            w.ask(one)
            w.run(7)
            self.assertEqual((w.said(), list(w.hermes.shown().values())), ([], ["blocked"]))
            card = w.hermes.put("default", "Look after LAB-1", "", "done")
            card["runs"].append(dict(started_at=w.now - 5, ended_at=w.now, summary=""))
            w.subscribe(card, CHAT)

        def check(w):
            self.assertEqual(["Which colour?" in s for s in w.said()], [True], w.said())
            self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
        self.every_step([(worker.Worker, "choose"), *self.SENDING], prepare, check)


class ArrivalTest(Case):
    """A message counts only when it can be read in the chat."""

    def question(self, minutes=2.0):
        one = self.w.order()
        self.w.run(minutes)
        self.w.ask(one)
        return one

    def test_woken_but_not_readable_is_said_once_more(self):
        self.question()
        self.w.deaf = 1
        self.w.run(120)
        (minute, said), = self.w.heard()
        self.assertIn("Which colour?", said)
        self.assertLess(minute, 2 + 12)
        self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])
        self.calm()

    def test_a_card_question_that_goes_down_with_hermes(self):
        """Hermes itself woke the chat for it. The process ends before the answer is stored, and Hermes does not wake it again."""
        for killed in (True, False):
            with self.subTest(killed=killed), self.world() as w:
                card = w.hermes.put("default", "Paint the door", "", "running")
                w.subscribe(card, CHAT)
                w.run(3)
                w.deaf = 1
                w.hermes.block(card, "Which colour?", "needs_input")
                w.run(1)
                if killed:
                    w.kill()
                    w.advance(20)
                w.run(90)
                (minute, said), = w.heard()
                self.assertIn("Which colour?", said)
                self.assertLess(minute, 3 + 7)
                self.assertEqual((list(w.hermes.shown().values()), w.agents_asked), (["blocked"], 0))
                self.calm(w)

    def test_a_question_added_to_a_report_that_goes_down_with_hermes(self):
        for lost in (True, False):
            with self.subTest(lost=lost), self.world() as w:
                one = w.order()
                card = w.hermes.put("default", "Watch LAB-1", "", "running")
                w.subscribe(card, CHAT)
                w.run(3)
                w.ask(one)
                w.run(2)
                w.deaf = int(lost)
                w.hermes("kanban", "complete", card["id"], "--summary=ready")
                w.run(0.3)
                self.assertEqual((len(w.said()), w.agents_asked), (1 - lost, 1))
                if lost:
                    w.kill()
                    w.advance(20)
                w.run(90)
                self.assertEqual([("Which colour?" in s, s.startswith("Focus · 看板卡 t_00000003 做完了：Watch LAB-1。LAB-1 也在等你，寫在這則的最後。\n\nI looked at the card.")) for s in w.said()], [(True, not lost)], w.said())
                self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
                self.calm(w)

    def test_a_wake_that_got_lost_is_repeated(self):
        self.question()
        self.w.lose = 1
        self.w.run(120)
        (_, said), = self.w.heard()
        self.assertIn("Which colour?", said)
        self.calm()

    def test_after_the_second_try_it_is_only_on_the_board(self):
        for fault in ("deaf", "lose"):
            with self.subTest(fault), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one)
                setattr(w, fault, 100)
                w.run(6 * 60)
                self.assertEqual((getattr(w, fault), w.said()), (98, []))
                self.assertEqual(w.hermes.shown(), {"LAB-1 在等你決定：Build part LAB-1": "blocked"})
                self.calm(w)

    def test_a_running_turn_is_not_disturbed(self):
        self.question()
        self.w.run(1)
        turn = self.w.begin("Write a long report")
        self.w.run(24)
        self.assertEqual(self.w.said(), [])
        self.assertEqual(len(self.w.queue), 1)                                  # one message waits for the end of the turn
        self.w.finish(turn)
        self.w.run(30)
        self.assertEqual(["Which colour?" in s for s in self.w.said()], [False, True])
        self.calm()

    def test_a_turn_that_runs_for_an_hour(self):
        """The question must still be readable afterwards, and nothing else about it."""
        self.question()
        self.w.run(1)
        turn = self.w.begin("Rebuild everything")
        self.w.run(60)
        self.w.finish(turn)
        self.w.run(30)
        self.assertEqual(["Which colour?" in s for s in self.w.said()], [False, True], self.w.said())

    def test_closed_chats_are_opened_after_a_restart_of_hermes(self):
        """Hermes delivers nothing to a profile before one of its chats was used."""
        one = self.w.order("LAB-1", LAB)
        self.w.run(2)
        self.w.kill()
        self.w.ask(one)
        self.w.advance(10 * MIN)
        self.w.run(3)
        self.assertEqual(len(self.w.said(LAB)), 1)
        self.calm()

    def test_a_restart_of_hermes_between_the_wake_and_the_answer(self):
        self.question()
        self.w.lose = 1
        self.w.run(5.2)
        self.w.kill()
        self.w.run(12)
        self.assertEqual(["Which colour?" in s for s in self.w.said()], [True])
        self.calm()

    def test_nothing_is_said_again_after_a_restart(self):
        self.question()
        self.w.run(20)
        for _ in range(3):
            self.w.kill()
            self.w.run(15)
        self.assertEqual((len(self.w.said()), list(self.w.hermes.shown().values())), (1, ["blocked"]))
        self.calm()


class OutageTest(Case):
    def down(self):
        self.w.multica.down = True

    def up(self):
        self.w.multica.down = None

    def test_ten_minutes_without_multica(self):
        before, during, over = (self.w.order(f"LAB-{n}") for n in (1, 2, 3))
        self.w.run(2)
        self.w.ask(before)
        self.w.ask(over, "[WAIT-HUMAN] Which size?")
        self.w.run(2)
        self.down()
        self.w.run(2)
        self.w.ask(during, "[WAIT-HUMAN] Which font?")
        over["comments"].append(comment(self.w.now, "Large", "member"))
        self.w.run(8)
        self.assertEqual(self.w.said(), [])                                     # nobody knows whether it still holds
        self.up()
        self.w.run(5)
        said = "\n".join(self.w.said())
        self.assertEqual([said.count(x) for x in ("Which colour?", "Which font?", "Which size?")], [1, 1, 0])
        self.assertLess(self.w.heard()[-1][0], 14 + 3)
        self.w.run(30)
        self.assertEqual("\n".join(self.w.said()), said)
        self.calm()

    def test_the_board_says_that_it_may_be_old(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(8)
        read = text.clock(self.w.known("read"), self.w.now)
        self.down()
        self.w.run(2)
        self.assertEqual(len(self.w.hermes.shown()), 1)                         # a short fault is not worth a card
        self.w.run(28)
        sign = f"讀不到 Multica，這份清單停在 {read}"
        self.assertEqual(self.w.hermes.shown(), {"LAB-1 在等你決定：Build part LAB-1": "blocked", sign: "blocked"})
        self.up()
        self.w.run(2)
        self.assertEqual((list(self.w.hermes.shown()), len(self.w.said())), (["LAB-1 在等你決定：Build part LAB-1"], 1))
        self.calm()

    def test_the_user_takes_the_sign_off_the_board(self):
        """Hermes refuses to archive a card twice."""
        self.w.run(2)
        self.down()
        self.w.run(5)
        sign, = (c for c in self.w.hermes.ours() if c["status"] != "archived")
        self.w.hermes("kanban", "--board", BOARD, "archive", sign["id"])
        self.up()
        self.w.run(10)
        self.assertGreater(self.w.known("pass"), self.w.now - 3 * MIN)
        self.calm()

    def test_cards_of_hermes_are_still_followed(self):
        self.w.run(2)
        self.down()
        self.w.run(1)
        card = self.w.hermes.put("default", "Open the shop", "", "scheduled")
        self.w.subscribe(card, CHAT)
        self.w.hermes.event(card, "scheduled", scheduled_until=self.w.now + 5 * HOUR, reason="Shop opens")
        self.w.run(8)
        self.assertTrue(any("時間到會自己繼續" in title for title in self.w.hermes.shown()))
        self.assertEqual(self.w.said(), [])
        self.calm()

    def test_down_from_the_start(self):
        one = self.w.order()
        self.down()
        self.w.run(10)
        self.assertEqual([t.split("，")[0] for t in self.w.hermes.shown()], ["讀不到 Multica"])
        self.up()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(8)
        self.assertEqual((len(self.w.said()), len(self.w.hermes.shown())), (1, 1))
        self.calm()

    def test_boards_that_cannot_be_read_hold_up_nothing_else(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.hermes.broken = [("kanban_list", "database is locked")]
        self.w.run(10)
        self.assertEqual(len(self.w.said()), 1)
        self.assertIn("database is locked", self.w.known("error")["what"])
        self.w.hermes.broken = []
        self.w.run(3)
        self.assertIsNone(self.w.known("error"))

    def test_nothing_is_decided_before_the_boards_were_read_once(self):
        """Without the cards nobody knows which chat ordered the work."""
        one = self.w.order()
        self.w.run(2)
        self.w.kill()
        self.w.ask(one)
        self.w.hermes.broken = [("boards list", "database is locked")]
        self.w.run(20)
        self.assertEqual((self.w.said(), self.w.hermes.shown()), ([], {}))
        self.w.hermes.broken = []
        self.w.run(3)
        self.assertEqual(len(self.w.said()), 1)

    def test_a_fault_that_cannot_even_be_noted(self):
        """The disk is full: neither the work nor the fault can be written down. The worker stays and goes on later."""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        with patch.object(ledger.Ledger, "save", side_effect=OSError("disk full")), patch.object(ledger.Ledger, "set", side_effect=OSError("disk full")):
            self.w.run(10)
        self.assertIsNotNone(self.w.thread)
        self.w.run(8)
        self.assertEqual(len(self.w.said()), 1)

    def test_a_worker_that_died_in_the_middle_of_a_pass(self):
        """Multica stays in memory, so nothing looks changed to the next worker."""
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        self.w.close(two)
        with patch.object(worker.Worker, "look", side_effect=Crash):
            self.w.run(2)
        self.assertIsNone(self.w.thread)
        with patch.object(self.w.multica, "read", lambda now, last=None: set()):
            kept = self.w.multica.issues
            boot = World.boot

            def again(w):
                boot(w)
                w.multica.issues = kept
            with patch.object(World, "boot", again):
                self.w.run(10)
        said, = self.w.said()
        self.assertIn("LAB-1 在等你決定", said)
        self.assertIn("LAB-2 做完了", said)

    def test_a_listed_matter_that_cannot_be_weighed(self):
        """It has no chat, so it is looked at again in every pass, before anything is said or settled."""
        one = self.w.multica.rows["i-LAB-9"] = issue("LAB-9", runs=[run(self.w.now)])
        two = self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])
        self.w.ask(two)
        weigh = worker.Worker.weigh
        with patch.object(worker.Worker, "weigh", lambda w, i, *rest: 1 / 0 if i["code"] == "LAB-9" else weigh(w, i, *rest)):
            self.w.run(10)
        self.assertEqual(len(self.w.said()), 1)

    def test_one_matter_that_always_fails(self):
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        self.w.ask(two)
        reread = self.w.multica.reread
        self.w.multica.reread = lambda i, now: 1 / 0 if i == "i-LAB-1" else reread(i, now)
        self.w.run(10)
        said, = self.w.said()
        self.assertIn("LAB-2", said)
        self.assertIn("ZeroDivisionError", self.w.known("error")["what"])
        self.assertGreater(self.w.known("pass"), self.w.now - 2 * MIN)

    def test_a_profile_that_cannot_be_asked_does_not_hold_up_the_others(self):
        one, two = self.w.order("LAB-1", LAB), self.w.order("LAB-2", CHAT)
        self.w.run(2)
        self.w.ask(one)
        self.w.at(5, lambda: self.w.ask(two))
        self.w.hermes.broken = [("-p lab plugins list", "config.yaml is not readable")]
        self.w.run(8)
        self.assertEqual((len(self.w.said(CHAT)), self.w.hermes.shown()), (1, {"LAB-2 在等你決定：Build part LAB-2": "blocked"}))
        self.w.run(10)                                                          # after ten minutes it counts as a chat that cannot be reached
        self.assertEqual((len(self.w.hermes.shown()), self.w.said(LAB)), (2, []))
        self.w.run(2)
        self.assertIsNone(self.w.known("error"))
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] And which size?"))
        self.w.run(90)
        self.w.hermes.broken = []                                               # as soon as it can be asked again, the chat hears what is open by then
        self.w.run(60)
        said, = self.w.said(LAB)
        self.assertEqual(("And which size?" in said, "Which colour?" in said, len(self.w.said(CHAT))), (True, False, 1))

    def test_a_parked_card_in_a_profile_that_cannot_be_asked(self):
        """It is only listed, also on a Mac without Multica and while Multica is away, and nothing comes later on."""
        for multica in ("there", "never used", "away"):
            with self.subTest(multica), self.world() as w:
                w.multica.ready = lambda: multica != "never used"
                card = w.hermes.put("default", "Open the shop", "", "scheduled")
                w.subscribe(card, LAB)
                w.run(2)
                w.multica.down = multica == "away"
                w.hermes.event(card, "scheduled", scheduled_until=w.now + 5 * HOUR, reason="Shop opens")
                w.hermes.broken = [("-p lab plugins list", "took too long")]
                w.run(30)
                self.assertEqual((len(w.hermes.shown()), w.said(LAB)), (2 if multica == "away" else 1, []))      # one says that the list may be old
                w.hermes.broken = []
                w.run(20)
                self.assertEqual(w.said(LAB), [])

    def test_a_wake_that_was_lost_right_before_the_profile_could_not_be_asked(self):
        """Nobody can tell whether the chat hears us, so nothing is given up. The same for a message that could not be sent yet."""
        for early in (False, True):
            with self.subTest(early=early), self.world() as w:
                one = w.order("LAB-1", LAB)
                w.run(2)
                w.ask(one)
                lock = [("notify-subscribe", "database is locked")] if early else []
                w.lose, w.hermes.broken = 0 if early else 1, lock
                w.run(5.5)
                w.hermes.broken = [("-p lab plugins list", "took too long"), *lock]
                w.run(40)
                self.assertEqual(w.said(LAB), [])
                w.hermes.broken = []
                w.run(20)
                self.assertEqual(len(w.said(LAB)), 1)

    def test_a_receipt_while_the_profile_cannot_be_asked(self):
        """It was promised, so it comes as soon as it can."""
        one = self.w.order("LAB-1", LAB)
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        self.w.multica.refuse = Down("no network")
        self.assertIn("還沒寫回 LAB-1", self.w.type("可以", LAB))
        self.w.hermes.broken = [("-p lab plugins list", "took too long")]
        self.w.run(30)
        self.w.multica.refuse = None
        self.w.run(15)
        self.assertEqual([c["text"] for c in one["comments"] if c["who"] == "member"], ["可以"])
        self.assertFalse(any("已照你的話寫回" in s for s in self.w.said(LAB)))
        self.w.hermes.broken = []
        self.w.run(5)
        self.assertEqual(sum("已照你的話寫回 LAB-1：「可以」" in s for s in self.w.said(LAB)), 1)

    def test_a_profile_without_the_plugin_is_not_asked_every_minute(self):
        """That is known for sure, so the matter stays on the list."""
        one = self.w.order("LAB-1", LAB)
        self.w.hermes.installed["lab"] = "disabled"
        self.w.run(2)
        self.w.ask(one)
        self.w.run(30)
        self.assertEqual((len(self.w.hermes.shown()), self.w.said(LAB)), (1, []))
        with self.w.focus.ledger() as led:
            self.assertEqual([(i["state"], i["how"]) for i in led.open_items()], [("listed", "opened")])

    def test_a_profile_that_can_be_asked_again_in_time(self):
        one = self.w.order("LAB-1", LAB)
        self.w.run(2)
        self.w.ask(one)
        self.w.hermes.broken = [("-p lab plugins list", "took too long")]
        self.w.run(9)
        self.w.hermes.broken = []
        self.w.run(3)
        self.assertEqual(len(self.w.said(LAB)), 1)

    def test_two_faults_with_hours_between_them(self):
        one, two = self.w.order("LAB-1", LAB), self.w.order("LAB-2", LAB)
        self.w.run(2)
        for one in (one, two):
            self.w.ask(one)
            self.w.run(4.9)
            self.w.hermes.broken = [("-p lab plugins list", "took too long")]
            self.w.run(0.6)
            self.w.hermes.broken = []
            self.w.run(180)
        self.assertEqual(len(self.w.said(LAB)), 2)

    def test_a_card_that_hermes_refuses_for_one_matter_of_two(self):
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one)
        self.w.ask(two, "[WAIT-HUMAN] Which size?")
        self.w.hermes.broken = [("create LAB-1", "refused")]
        self.w.run(10)
        said, = self.w.said()
        self.assertTrue("Which colour?" in said and "Which size?" in said)
        self.w.hermes.broken = []
        self.w.run(10)
        self.assertEqual((len(self.w.said()), len(self.w.hermes.shown())), (1, 2))

    def test_a_notice_to_a_profile_that_was_deleted(self):
        """It is given up, and finished work leaves the board after its day."""
        for how in ("ask", "close"):
            with self.subTest(how), self.world() as w:
                one = w.order("LAB-1", LAB)
                w.run(2)
                getattr(w, how)(one)
                w.lose = 1
                w.run(8)
                shutil.rmtree(w.root / "profiles/lab")
                w.hermes.broken = [("-p lab", "Profile 'lab' does not exist.")]
                w.run(26 * 60)
                with w.focus.ledger() as led:
                    self.assertEqual([n["state"] for n in led.rows("SELECT state FROM notices")], ["lost"])
                self.assertEqual(len(w.hermes.shown()), how == "ask")
                self.calm(w)

    def test_a_chat_that_cannot_be_read_for_days(self):
        """After a day nobody looks for the message there any more."""
        with self.world() as w:
            one = w.order("LAB-1")
            w.run(2)
            w.ask(one)
            w.lose = 9
            w.run(5.05)
            with patch.object(chats, "answers", side_effect=RuntimeError("database disk image is malformed")):
                w.run(60)
                self.assertTrue(w.trouble)
                w.run(24 * 60)
                w.trouble.clear()
                w.run(60)
            with w.focus.ledger() as led:
                self.assertEqual([n["state"] for n in led.rows("SELECT state FROM notices")], ["lost"])
            self.calm(w)

    def test_a_profile_that_was_deleted(self):
        """Before the question, and after it was told but before it arrived."""
        for late in (False, True):
            with self.subTest(late=late), self.world() as w:
                one, two = w.order("LAB-1", LAB), w.order("LAB-2", CHAT)
                w.run(2)
                w.ask(one)
                w.at(5, lambda: w.ask(two))
                w.lose = 1 if late else 0
                w.run(5.05 if late else 1)
                shutil.rmtree(w.root / "profiles/lab")
                w.hermes.broken = [("-p lab", "Profile 'lab' does not exist.")]
                for key in [k for k in w.rows if k[0] == "lab"]:
                    del w.rows[key]
                w.run(30)
                self.assertEqual((len(w.said(CHAT)), sorted(w.hermes.shown().values())), (1, ["blocked", "blocked"]))
                self.calm(w)


class SwitchTest(Case):
    """The user switches Focus off for a while."""

    def test_what_happens_while_it_is_off_is_only_listed(self):
        known, asked, stuck, later = (self.w.order(f"LAB-{n}") for n in (1, 2, 3, 4))
        self.w.run(2)
        self.w.ask(known)
        self.w.run(10)
        self.assertEqual(len(self.w.said()), 1)
        self.w.ask(asked, "[WAIT-HUMAN] Which size?")                           # it has not lasted yet when the switch goes off
        self.w.run(2)
        self.w.settings["active"] = False
        self.w.run(1)
        self.assertEqual([t for t in self.w.hermes.shown() if "Focus 關著" in t], [f"Focus 關著，這份清單停在 {text.clock(self.w.known('off'), self.w.now)}"])
        known["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Which shade?"))
        self.w.halt(stuck)
        self.w.run(60)
        self.w.type("LAB-1 可以")
        self.assertEqual((len([s for s in self.w.said() if "LAB-" in s]), self.w.ours()), (1, []))
        self.w.settings["active"] = True
        self.w.run(60)
        self.assertEqual((len([s for s in self.w.said() if "LAB-" in s]), self.w.ours()), (1, []))
        self.assertEqual(sorted(self.w.hermes.shown()), ["LAB-1 在等你決定：Build part LAB-1", "LAB-2 在等你決定：Build part LAB-2", "LAB-3 停住了：Build part LAB-3"])
        self.assertTrue(any("Which shade?" in c["body"] for c in self.w.hermes.ours()))
        self.w.ask(later, "[WAIT-HUMAN] Which font?")
        self.w.run(10)
        self.assertIn("Which font?", self.w.said()[-1])
        self.w.type("LAB-1 可以")
        self.assertEqual(self.w.ours(), ["可以"])
        self.calm()

    def test_it_works_within_seconds_and_reads_nothing(self):
        self.w.run(2.2)
        self.w.settings["active"] = False
        self.w.run(0.1)
        self.assertTrue(self.w.known("off"))
        self.assertIs(self.w.known("settings")["active"], False)                # where the other profiles look
        with patch.object(self.w.multica, "read", side_effect=AssertionError("read")):
            self.w.run(30)
        self.assertGreater(self.w.known("pass"), self.w.now - 65)               # it still says that it is there
        self.assertEqual(self.w.hermes.ours(), [])                              # no card only to say that it is off
        self.w.settings["active"] = True
        self.w.run(0.1)
        self.assertIsNone(self.w.known("off"))
        self.calm()

    def test_it_stays_off_when_the_gateway_starts_again(self):
        one = self.w.order()
        self.w.run(2)
        self.w.settings["active"] = False
        self.w.run(1)
        off = self.w.known("off")
        self.w.kill()
        self.w.boot()
        self.w.ask(one)
        self.w.run(30)
        self.assertEqual((self.w.said(), self.w.known("off")), ([], off))
        self.calm()

    def test_the_card_that_could_not_be_taken_away(self):
        """Hermes does not answer in the second the switch goes on. The next pass does it."""
        self.w.ask(self.w.order())
        self.w.run(10)
        self.w.settings["active"] = False
        self.w.run(1)
        with patch.object(board.Boards, "drop", side_effect=board.Refused("busy")):
            self.w.settings["active"] = True
            self.w.run(1)
        self.assertTrue(self.w.known("off"))
        self.w.trouble.clear()
        self.w.run(2)
        self.assertEqual((self.w.known("off"), [t for t in self.w.hermes.shown() if "關著" in t]), (None, []))
        self.calm()


class ComesBackTest(Case):
    """A matter is over, or was taken off the board, and then it is open again or something else is asked."""

    def moves(self, one, status, by="agent"):
        one.update(status=status, since=self.w.now, mover=by)

    def shown(self):
        """The waiting cards as the user sees them: (heading, words)."""
        return [(c["title"], c["body"]) for c in self.w.hermes.ours() if c["status"] != "archived"]

    def test_the_old_question_is_taken_off_the_board_and_a_newer_one_was_asked(self):
        """In the seconds before the next pass, or while the newer one lasts its five minutes."""
        for how in ("archive", "complete"):
            for first in ("card", "question"):
                with self.subTest(how=how, first=first), self.world() as w:
                    self.w = w
                    one = w.order()
                    w.run(2)
                    w.ask(one)
                    w.run(10.1)
                    card, = w.hermes.ours()

                    def take():
                        w.hermes("kanban", "--board", BOARD, how, card["id"], *(["--summary=ok"] if how == "complete" else []))
                    if first == "card":
                        take()
                        w.run(1 / 3)
                        w.ask(one, "[WAIT-HUMAN] Which font?")
                    else:
                        w.ask(one, "[WAIT-HUMAN] Which font?")
                        w.run(3)
                        take()
                    w.run(120)
                    self.assertEqual([("Which colour?" in s, "Which font?" in s) for s in w.said()], [(True, False), (False, True)])
                    (title, words), = self.shown()
                    self.assertIn("Which font?", words)
                    self.calm(w)

    def test_a_question_that_stands_in_a_stopped_hand_off(self):
        """One comment hands on to Bob and asks the user as well. The stop is told and is over, and the question still waits."""
        self.w.settings["auto_restart"] = False
        one = self.w.order()
        self.w.run(2)
        self.w.rest(one)
        said = comment(self.w.now, f"[@Bob](mention://agent/{BOB}) please go on\n\n[@Robin](mention://member/m-robin) Which colour?", by=ANN)
        one["comments"].append(said)
        one["handoffs"].append(handoff(self.w.now, reason="round_limit", to=LEAD, comment=said["id"]))
        self.w.run(10)
        self.assertIn("停住了", self.w.said()[-1])
        self.w.type("LAB-1 繼續")
        self.w.run(5)
        for each in one["runs"]:
            if each["state"] == "live":
                each.update(ended=self.w.now, state="completed")
        self.w.run(60)
        self.assertIn("在等你決定", self.w.said()[-1])
        self.assertIn("Which colour?", self.w.said()[-1])
        self.calm()

    def test_something_new_about_the_same_preview_after_it_was_over(self):
        """The assistant showed the preview before the new question was asked, so that did not tell it."""
        site = "https://p.test/x"
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one, "[WAIT-HUMAN] The page is ready: " + site)
        self.moves(one, "blocked")
        self.w.run(10)
        self.moves(one, "in_progress", "member")
        self.assertIn("已經不用回了", self.w.type("LAB-1 可以"))
        self.w.run(3)
        self.moves(one, "blocked")
        self.w.run(20)
        self.w.rows[CHAT["profile"], CHAT["chat_id"]].append(dict(role="assistant", content=f"LAB-1 的預覽在這裡：{site}", timestamp=self.w.now))
        self.w.run(20)
        one["comments"].append(comment(self.w.now, f"[WAIT-HUMAN] Blue or green? {site}"))
        self.w.run(40)
        self.assertEqual(sum("Blue or green?" in s for s in self.w.said()), 1)
        self.calm()

    def test_the_status_moves_in_the_second_before_the_answer(self):
        """The finding now counts from an older question. The one that was told last is still the open one."""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(40)
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Shall I publish it?"))
        self.moves(one, "blocked")
        self.w.run(10)
        self.moves(one, "in_progress")
        self.w.run(0.1)
        self.w.type("LAB-1 可以")
        self.assertEqual(self.w.ours(), ["可以"])
        self.calm()

    def test_two_questions_about_the_same_site(self):
        """The notice for the first one shows the address too, and says nothing about the second."""
        site = "https://staging.example.com/"
        one, two = self.w.order("LAB-1"), self.w.order("LAB-2")
        self.w.run(2)
        self.w.ask(one, "[WAIT-HUMAN] Blue or green? " + site)
        self.w.run(3)
        self.w.ask(two, "[WAIT-HUMAN] Shall the phone number go? " + site)
        self.w.run(60)
        self.assertEqual([sum(words in s for s in self.w.said()) for words in ("Blue or green?", "Shall the phone number go?")], [1, 1])
        self.calm()

    def test_hermes_told_it_and_it_counts_again(self):
        """What the assistant said before the user heard that it is over does not tell it the second time."""
        site = "https://p.test/x"
        one = self.w.order()
        self.w.run(2)
        with patch.object(World, "agent", staticmethod(lambda card: f"LAB-1 is ready: {site}")):
            self.w.ask(one, "[WAIT-HUMAN] The page is ready: " + site)
            card = self.w.hermes.put("default", "Build LAB-1", "LAB-1", "running")
            self.w.subscribe(card, CHAT)
            self.w.advance(20)
            self.w.hermes("kanban", "complete", card["id"], "--summary=LAB-1 ok")
            self.w.run(15)
            self.assertEqual(len(self.w.said()), 1)
            self.moves(one, "todo", "member")
            self.w.run(0.1)
            self.assertIn("已經不用回了", self.w.type("LAB-1 可以"))
            self.w.run(5)
            self.moves(one, "in_progress")
            self.w.run(60)
        self.assertIn("做好了，等你看", self.w.said()[-1])
        self.calm()

    def test_the_chat_is_gone_and_a_newer_question_comes(self):
        """The board shows it, and an answer from another chat is for that one."""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        del self.w.rows["default", "chat-a"]
        self.w.run(12)
        self.w.ask(one, "[WAIT-HUMAN] Which font?")
        self.w.run(30)
        (title, words), = self.shown()
        self.assertIn("Which font?", words)
        self.assertNotIn("Which colour?", words)
        self.calm()

    def test_open_again_while_its_message_waits(self):
        """The message was about a question that is over by then. The same one or another one follows in its own time."""
        for taken, words in ((False, ASK), (True, "[WAIT-HUMAN] Which font?")):
            with self.subTest(taken=taken), self.world() as w:
                self.w = w
                one = w.order()
                w.run(2)
                turn = w.begin("Please write the long report")
                w.ask(one)
                self.moves(one, "blocked")
                w.run(18)
                if taken:
                    card, = [c for c in w.hermes.ours() if c["status"] == "blocked"]
                    w.hermes("kanban", "--board", BOARD, "archive", card["id"])
                    w.run(3)
                    w.ask(one, words)
                else:
                    self.moves(one, "in_progress", "member")
                    w.run(3)
                    self.moves(one, "blocked")
                w.run(2.5)
                w.finish(turn)
                w.run(0.2)
                self.assertEqual(w.said()[1:], ["LAB-1 後來有新的進展，這則不用處理了。"])
                w.run(60)
                self.assertEqual(len(w.said()), 3)
                self.assertIn(words.removeprefix("[WAIT-HUMAN] "), w.said()[-1])
                self.calm(w)

    def test_withdrawn_at_the_moment_its_message_is_heard(self):
        for codes in (("LAB-1",), ("LAB-1", "LAB-2")):
            with self.subTest(codes), self.world() as w:
                self.w = w
                rows = [w.order(c) for c in codes]
                w.run(2)
                turn = w.begin("Please write the long report")
                for one in rows:
                    w.ask(one)
                    self.moves(one, "blocked")
                w.run(17.5)
                self.moves(rows[0], "in_progress", "member")
                w.run(2)
                w.finish(turn)
                w.run(3)
                self.assertEqual([s for s in w.said() if "**LAB-1 在等你決定" in s], [])
                self.moves(rows[0], "blocked")
                w.run(120)
                self.assertEqual(len([s for s in w.said() if "**LAB-1 在等你決定" in s]), 1)
                self.calm(w)

    def test_answered_too_late_and_open_again(self):
        """The user was told that it is over. So they hear that it is not."""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.moves(one, "blocked")
        self.w.run(10.1)
        self.moves(one, "in_progress", "member")
        self.w.run(0.3)
        self.assertIn("已經不用回了", self.w.type("可以"))
        self.w.run(2)
        self.moves(one, "blocked")
        self.w.run(120)
        self.assertEqual([("在等你決定" in s, "Which colour?" in s) for s in self.w.said()], [(True, True), (False, False), (True, True)])
        self.assertIn("寫回 LAB-1", self.w.type("可以"))
        self.assertEqual(self.w.ours(), ["可以"])
        self.calm()

    def test_two_questions_were_told_and_the_issue_is_blocked_once_more(self):
        """Nothing new is asked, so the chat is not called."""
        one = self.w.order()
        self.w.run(2)
        for words in (ASK, "[WAIT-HUMAN] Which font?"):
            self.w.ask(one, words)
            self.moves(one, "blocked")
            self.w.run(20)
        self.moves(one, "in_progress", "member")
        self.w.run(5)
        self.moves(one, "blocked")
        self.w.run(60)
        self.assertEqual([("Which colour?" in s, "Which font?" in s) for s in self.w.said()], [(True, False), (False, True)])
        (title, words), = self.shown()
        self.assertIn("Which font?", words)
        self.calm()

    def test_shown_in_another_chat_while_its_message_waits(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        turn = self.w.begin("Please write the long report")
        self.w.ask(one, "[WAIT-HUMAN] Which font?")
        self.w.run(20)
        self.assertIn("Which font?", self.w.type("LAB-1 可以", OTHER))
        self.w.run(1)
        self.w.finish(turn)
        self.w.run(3)
        self.assertEqual(self.w.said()[-1], "LAB-1 剛才已經在另一個對話告訴你了，在那邊回答就好。")
        self.assertIn("寫回 LAB-1", self.w.type("可以", OTHER))
        self.assertEqual(self.w.ours(), ["可以"])
        self.calm()


    def waiting_message(self, w):
        """A chat that is busy for an hour, and a message for it with one card on the board."""
        one = w.order()
        w.run(2)
        turn = w.begin("Please write the long report")
        w.ask(one)
        self.moves(one, "blocked")
        w.run(17)
        self.assertEqual(w.said(), [])
        card, = [c for c in w.hermes.ours() if c["status"] == "blocked"]
        return one, turn, card

    def test_the_card_of_a_waiting_message_is_taken_off_the_board(self):
        """Another question joins that message. It is told with it, and gets a card of its own."""
        for how in ("archive", "complete"):
            for pause in (0.1, 3):
                with self.subTest(how=how, pause=pause), self.world() as w:
                    self.w = w
                    one, turn, card = self.waiting_message(w)
                    w.hermes("kanban", "--board", BOARD, how, card["id"], *(["--summary=ok"] if how == "complete" else []))
                    w.run(pause)
                    w.ask(one, "[WAIT-HUMAN] Which font?")
                    w.run(15)
                    (title, words), = self.shown()
                    self.assertIn("Which font?", words)
                    w.finish(turn)
                    w.run(30)
                    # Hermes tells the chat about a card that the user has finished. That message cannot be taken back.
                    self.assertEqual([("Which colour?" in s, "Which font?" in s) for s in w.said()[1:] if how == "archive" or "重複" not in s], [(False, True)])
                    self.assertEqual(len(self.shown()), 1)
                    self.calm(w)

    def test_taken_off_the_board_while_its_message_waits(self):
        """Nothing else is asked, so it stays away, also when another matter joins the message."""
        one, turn, card = self.waiting_message(self.w)
        two = self.w.order("LAB-2")
        self.w.hermes("kanban", "--board", BOARD, "archive", card["id"])
        self.w.ask(two)
        self.w.run(12)
        self.assertEqual([title.split(" ")[0] for title, _ in self.shown()], ["LAB-2"])
        self.w.finish(turn)
        self.w.run(30)
        self.assertEqual(["LAB-1" in s for s in self.w.said()[1:]], [False])
        self.assertEqual([title.split(" ")[0] for title, _ in self.shown()], ["LAB-2"])
        self.calm()

    def test_over_when_its_message_was_written_anew(self):
        """The chat never heard of it. So it does once the question is open again."""
        one, turn, card = self.waiting_message(self.w)
        two = self.w.order("LAB-2")
        self.moves(one, "in_progress", "member")
        self.w.ask(two)
        self.w.run(12)
        self.w.finish(turn)
        self.w.run(3)
        self.assertEqual([("LAB-1" in s, "LAB-2" in s) for s in self.w.said()[1:]], [(False, True)])
        self.moves(one, "blocked")
        self.w.run(20)
        self.assertEqual([("LAB-1" in s, "LAB-2" in s) for s in self.w.said()[2:]], [(True, False)])
        self.calm()

    def test_the_same_question_counts_from_another_message(self):
        """The issue moves on and is blocked again. The chat has heard this very question, so it does not ring."""
        for first, taken in ((5, False), (20, False), (5, True)):
            with self.subTest(first=first, taken=taken), self.world() as w:
                self.w = w
                one = w.order()
                w.run(2)
                w.ask(one)
                self.moves(one, "blocked")
                w.run(first + 1)
                if taken:
                    card, = w.hermes.ours()
                    w.hermes("kanban", "--board", BOARD, "archive", card["id"])
                    w.run(3)
                w.ask(one, "[WAIT-HUMAN] Which font?")
                self.moves(one, "blocked")
                w.run(6)
                self.moves(one, "in_progress", "member")
                w.run(8)
                self.moves(one, "blocked")
                w.run(60)
                self.assertEqual([("Which colour?" in s, "Which font?" in s) for s in w.said()], [(True, False), (False, True)])
                (title, words), = self.shown()
                self.assertIn("Which font?", words)
                self.calm(w)


    def test_the_card_is_taken_off_in_the_middle_of_a_pass(self):
        """Another matter joins the waiting message at that moment. What the user took off stays away, but not a question they have not seen."""
        for newer in (False, True):
            with self.subTest(newer=newer), self.world() as w:
                self.w = w
                one, turn, card = self.waiting_message(w)
                two = w.order("LAB-2")
                w.ask(two)
                w.run(4)
                if newer:
                    w.ask(one, "[WAIT-HUMAN] Which font?")
                real, late = worker.Worker.act, []

                def act(self_, now):
                    if not late and w.now >= two["comments"][-1]["at"] + rules.HOLD:
                        late.append(w.hermes("kanban", "--board", BOARD, "archive", card["id"]))
                    real(self_, now)
                with patch.object(worker.Worker, "act", act):
                    w.run(12)
                self.assertEqual(len(late), 1)
                self.assertEqual(sorted(title.split(" ")[0] for title, _ in self.shown()), ["LAB-1", "LAB-2"] if newer else ["LAB-2"])
                w.finish(turn)
                w.run(30)
                self.assertEqual([("LAB-2" in s, "Which font?" in s) for s in w.said()[1:]], [(True, newer)])
                self.calm(w)

    def test_another_question_comes_while_the_board_is_tidied(self):
        """The user took the card off the board for the old one, and the look of this pass was too early for the new one."""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        card, = self.w.hermes.ours()
        self.w.hermes("kanban", "--board", BOARD, "archive", card["id"])
        real, late = worker.Worker.neat, []

        def neat(self_, *args):
            if not late:
                late.append(self.w.ask(one, "[WAIT-HUMAN] Which font?"))
                self.w.now += 1
                real(self_, *args[:-1], self.w.now)
            else:
                real(self_, *args)
        with patch.object(worker.Worker, "neat", neat):
            self.w.run(20)
        self.assertEqual([("Which colour?" in s, "Which font?" in s) for s in self.w.said()], [(True, False), (False, True)])
        self.assertEqual(len(self.shown()), 1)
        self.calm()

    def test_what_was_taken_off_the_board_stays_away(self):
        """Two questions, each with a status change of its own. Blocked once more much later, both count from the first one again."""
        one = self.w.order()
        self.w.run(2)
        for words in (ASK, "[WAIT-HUMAN] Which font?"):
            self.w.ask(one, words)
            self.moves(one, "blocked")
            self.w.run(12)
            card, = [c for c in self.w.hermes.ours() if c["status"] == "blocked"]
            self.w.hermes("kanban", "--board", BOARD, "archive", card["id"])
            self.w.run(12)
        self.moves(one, "in_progress", "member")
        self.w.run(30)
        self.moves(one, "blocked")
        self.w.run(60)
        self.assertEqual([("Which colour?" in s, "Which font?" in s) for s in self.w.said()], [(True, False), (False, True)])
        self.assertEqual(self.shown(), [])
        self.calm()


class AssistantWasFirstTest(Case):
    """The user asks how it goes, and the assistant tells them before the five minutes are over. Then the chat is not called to hear it again."""

    def tells(self, words):
        real = turns.response
        with patch.object(turns, "response", lambda said, *more: real(words if said == "It is fine." else said, *more)):
            self.w.type("How is LAB-1?")

    def test_a_question(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(2)
        self.tells("LAB-1 asks you: Which colour?")
        self.w.run(30)
        self.assertEqual(len(self.w.said()), 1)
        self.assertEqual([title.split("：")[0] for title in self.w.hermes.shown()], ["LAB-1 在等你決定"])
        self.assertIn("寫回 LAB-1", self.w.type("LAB-1 可以"))
        self.calm()

    def test_a_newer_question(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(20)
        self.w.ask(one, "[WAIT-HUMAN] Which font?")
        self.w.run(2)
        self.tells("LAB-1 asks you: Which font?")
        self.w.run(30)
        self.assertEqual(len(self.w.said()), 2)
        card, = [c for c in self.w.hermes.ours() if c["status"] != "archived"]
        self.assertIn("Which font?", card["body"])
        self.calm()

    def test_the_end(self):
        one = self.w.order()
        self.w.run(2)
        self.w.close(one)
        self.w.run(2)
        self.tells("LAB-1 is done.")
        self.w.run(30)
        self.assertEqual(self.w.said(), ["LAB-1 is done."])
        self.assertFalse(self.w.hermes.shown())
        self.calm()


class WhatIsAskedTest(Case):
    """The words of a matter change while it stays open."""

    def test_the_same_preview_again(self):
        """Only that it is still there is no news. Another question about it is one."""
        look = "[WAIT-HUMAN] It is ready: https://demo.example.com/shop"
        for words, times in (("Checked it once more: https://demo.example.com/shop", 1), ("[WAIT-HUMAN] Still at https://demo.example.com/shop. May I delete the old customer data?", 2)):
            with self.subTest(words), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one, look)
                w.run(10)
                w.ask(one, words)
                w.run(60)
                self.assertEqual(len(w.said()), times)
                self.calm(w)

    def test_first_a_look_and_then_a_decision(self):
        """The heading, the hint and the card go by what is asked now."""
        done, ask = "[WAIT-HUMAN] It is ready: https://demo.example.com/v1", "[WAIT-HUMAN] The upload is broken. May I delete the old customer data?"
        heads = dict(in_review="LAB-1 做好了，等你看", blocked="LAB-1 在等你決定")
        for steps in ((("in_review", done), ("blocked", ask)), (("blocked", ask), ("in_review", done))):
            with self.subTest(steps[0][0]), self.world() as w:
                one = w.order()
                w.run(2)
                for status, words in steps:
                    w.ask(one, words)
                    one.update(status=status, since=w.now, mover="agent")
                    w.run(12)
                    self.assertIn(f"**{heads[status]}：", w.said()[-1])
                    self.assertEqual([title.split("：")[0] for title in w.hermes.shown()], [heads[status]])
                self.assertEqual(len(w.said()), 2)
                self.calm(w)

    def test_a_heading_changes_on_the_board_alone(self):
        """No chat is known, so nothing but the card tells."""
        one = self.w.multica.rows["i-LAB-1"] = issue("LAB-1", url="https://m.example/LAB-1", since=self.w.now - HOUR, created=self.w.now - HOUR, runs=[run(self.w.now - HOUR)])
        self.w.run(2)
        self.w.ask(one, "[WAIT-HUMAN] It is ready: https://demo.example.com/v1")
        one.update(status="in_review", since=self.w.now, mover="agent")
        self.w.run(12)
        self.assertEqual([title.split("：")[0] for title in self.w.hermes.shown()], ["LAB-1 做好了，等你看"])
        self.w.ask(one, "[WAIT-HUMAN] May I delete the old customer data?")
        one.update(status="blocked", since=self.w.now, mover="agent")
        self.w.run(12)
        self.assertEqual([title.split("：")[0] for title in self.w.hermes.shown()], ["LAB-1 在等你決定"])
        self.assertEqual(self.w.said(), [])
        self.calm()

    def test_a_wait_that_is_repeated(self):
        """Never told. The card always has the time that counts now."""
        one = self.w.order()
        self.w.run(2)
        self.w.rest(one)
        one["wakeups"] = [wakeup(self.w.now + 2 * HOUR, "every")]
        self.w.run(122)
        one["wakeups"][0]["next"] = self.w.now + 2 * HOUR
        one["runs"].append(run(self.w.now))
        self.w.run(5)
        self.w.rest(one)
        self.w.run(30)
        then, = [c["body"] for c in self.w.hermes.ours() if c["status"] != "archived"]
        self.assertIn(text.clock(one["wakeups"][0]["next"], self.w.now), then)
        self.assertEqual(self.w.said(), [])
        self.calm()


class QuietCardTest(Case):
    """Once a message was read, nothing the user does with its card is news to the chat."""

    def finished(self, w):
        w.run(5)
        before = len(w.said())
        self.assertEqual(w.hermes.boards[BOARD]["subs"], [])
        for card in list(w.hermes.ours()):
            if card["status"] == "blocked":
                w.hermes("kanban", "--board", BOARD, "complete", card["id"], "--summary=ready")
        w.run(10)
        self.assertEqual(w.said()[before:], [])

    def test_after_an_ordinary_message(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        self.finished(self.w)
        self.calm()

    def test_the_agent_had_told_it_first(self):
        one = self.w.order()
        self.w.run(2)
        turn = self.w.begin("How is LAB-1?")
        self.w.ask(one)
        self.w.run(16.5)
        real = turns.response
        with patch.object(turns, "response", lambda said, *more: real("LAB-1 asks you: Which colour?" if said == "It is fine." else said, *more)):
            self.w.finish(turn)
        self.finished(self.w)
        self.calm()

    def test_the_one_command_takes_too_long(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.hermes.broken = [("notify-unsubscribe", "took too long")]
        with self.assertLogs("talaria-focus", "ERROR"):
            self.w.run(7)
        self.w.hermes.broken = []
        self.finished(self.w)

    def test_hermes_is_restarted_right_before_it(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        real = board.Boards.mute

        def die(*_):
            board.Boards.mute = real
            raise Crash
        with patch.object(board.Boards, "mute", die):
            self.w.run(8)
            self.assertIsNone(self.w.thread)
        self.w.advance(20)
        self.finished(self.w)


class OwnBoardTest(Case):
    def told(self, *codes):
        rows = [self.w.order(code) for code in codes]
        self.w.run(2)
        for one in rows:
            self.w.ask(one)
        self.w.run(10)
        self.assertEqual(len(self.w.said()), 1)
        return rows

    def test_the_user_archives_a_card(self):
        self.told("LAB-1", "LAB-2")
        card = next(c for c in self.w.hermes.ours() if c["title"].startswith("LAB-1"))
        self.w.hermes("kanban", "--board", BOARD, "archive", card["id"])
        self.w.run(60)
        self.assertEqual((list(self.w.hermes.shown()), len(self.w.said())), (["LAB-2 在等你決定：Build part LAB-2"], 1))
        self.calm()

    def test_the_user_marks_a_card_as_done(self):
        """That is no news to them, so the chat stays silent."""
        self.told("LAB-1", "LAB-2")
        self.w.run(5)
        self.assertEqual(self.w.hermes.boards[BOARD]["subs"], [])
        for card in list(self.w.hermes.ours()):
            self.w.hermes("kanban", "--board", BOARD, "complete", card["id"], "--summary=ready")
        self.w.run(60)
        self.assertEqual((self.w.hermes.shown(), len(self.w.said())), ({}, 1))
        self.calm()

    def test_the_next_question_after_the_user_was_through_with_one(self):
        """They took its card off the board, or their answer had expired. No word of theirs stands on the issue, but what is asked later is news."""
        for how in ("archive", "complete", "expired"):
            with self.subTest(how):
                self.w = self.fresh()
                one, = self.told("LAB-1")
                if how == "expired":
                    self.w.multica.down = True
                    self.w.type("LAB-1 Blue")
                    self.w.close(one)
                    self.w.run(3)
                    self.w.multica.down = False
                    self.w.run(10)
                    one.update(status="in_progress", since=self.w.now, mover="member")
                else:
                    card, = self.w.hermes.ours()
                    self.w.hermes("kanban", "--board", BOARD, how, card["id"], *(["--summary=ready"] if how == "complete" else []))
                self.w.run(60)
                self.assertEqual((self.w.hermes.shown(), len(self.w.said())), ({}, 3 if how == "expired" else 1), self.w.said())
                asked = self.w.now
                one["comments"].append(comment(asked, "[WAIT-HUMAN] Which size?"))
                self.w.run(24 * 60)
                at, = (at for at, s in self.w.heard() if "Which size?" in s)
                self.assertAlmostEqual(at, (asked - NOW) / MIN + 5, delta=1.1)
                self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])
                self.calm()

    def test_the_user_deletes_the_whole_board(self):
        for how in (["--delete"], []):
            self.w = self.fresh()
            one, two = self.told("LAB-1", "LAB-2")
            self.w.hermes("kanban", "boards", "rm", BOARD, *how)
            self.w.run(3)
            self.assertEqual(sorted(self.w.hermes.shown()), ["LAB-1 在等你決定：Build part LAB-1", "LAB-2 在等你決定：Build part LAB-2"])
            self.w.run(60)
            self.assertEqual(len(self.w.said()), 1)                             # the list comes back without a sound
            one["comments"].append(comment(self.w.now, "Blue", "member"))
            self.w.run(3)
            self.assertEqual(list(self.w.hermes.shown()), ["LAB-2 在等你決定：Build part LAB-2"])
            self.calm()


class AnswerTest(Case):
    def asked(self):
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        self.assertEqual(len(self.w.said()), 1)
        return one

    def test_an_answer_is_written_once_and_the_matter_is_closed(self):
        one = self.asked()
        said = self.w.type("可以")
        self.assertIn("Focus：已照你的話寫回 LAB-1：「可以」。Ann 已經接手。", said)
        self.w.run(30)
        self.assertEqual(self.w.ours(), ["可以"])
        self.assertEqual(one["comments"][-1]["parent"], one["comments"][0]["id"])
        self.assertEqual((len(self.w.said()), self.w.hermes.shown()), (2, {}))
        self.calm()

    def test_an_answer_that_could_not_be_written_is_written_later_and_reported(self):
        self.asked()
        self.w.multica.down = True
        self.assertIn("還沒寫回 LAB-1：現在連不上 Multica。我會繼續試", self.w.type("可以"))
        self.w.run(10)
        self.assertEqual((self.w.ours(), len(self.w.said())), ([], 2))
        self.w.multica.down = None
        self.w.run(30)
        self.assertEqual(self.w.ours(), ["可以"])
        self.assertEqual([s.startswith("Focus：已照你的話寫回 LAB-1") for s in self.w.said()], [False, False, True])
        self.assertEqual(self.w.hermes.shown(), {})
        self.calm()

    def test_a_write_whose_result_got_lost_is_not_written_twice(self):
        self.asked()
        write = self.w.multica.comment

        def cut(*args):
            write(*args)
            self.w.multica.comment = write
            raise Down("multica did not answer in time", None)
        self.w.multica.comment = cut
        self.assertIn("還沒寫回 LAB-1", self.w.type("可以"))
        self.w.run(10)
        self.assertEqual((self.w.ours(), self.w.said()[-1].startswith("Focus：已照你的話寫回 LAB-1"), len(self.w.said())), (["可以"], True, 3))
        self.calm()

    def test_an_answer_that_multica_keeps_refusing_is_given_up_after_an_hour(self):
        self.asked()
        self.w.multica.refuse = Down("comments are closed", False, 403)
        self.assertIn("還沒寫回", self.w.type("可以"))
        self.w.run(55)
        self.assertEqual(len(self.w.said()), 2)
        self.w.run(120)
        self.assertEqual((len(self.w.said()), self.w.ours()), (3, []))
        self.assertTrue(self.w.said()[-1].startswith("Focus · 你的話一直寫不進 LAB-1：「可以」。請打開工單自己貼上"), self.w.said()[-1])
        self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])     # the question itself is still open
        self.calm()

    def test_a_crash_while_an_answer_is_written(self):
        """Hermes dies in the middle of the user's turn, before or after the words reached Multica."""
        for before in (True, False):
            self.w = self.fresh()
            self.asked()
            write = self.w.multica.comment

            def die(*args):
                before or write(*args)
                raise Crash
            self.w.multica.comment = die
            turn = self.w.begin("可以")
            with self.assertRaises(Crash):
                self.w.finish(turn)
            self.w.typing.clear()
            self.w.kill()
            self.w.multica.comment = write
            self.w.run(12)
            self.assertEqual((self.w.ours(), sum("已照你的話寫回 LAB-1" in s for s in self.w.said())), (["可以"], 1), self.w.said())
            self.calm()

    def test_an_answer_that_starts_nobody_is_reported_once(self):
        self.asked()
        self.w.multica.works = False
        self.assertIn("還沒看到它開工，我會繼續看", self.w.type("可以"))
        self.w.run(2)
        self.assertEqual(len(self.w.said()), 2)
        self.w.run(60)
        self.assertEqual(self.w.said()[2:], ["Focus · 你的話已經寫回 LAB-1，但過了 3 分鐘還沒有代理開工。"])
        self.calm()

    def test_an_answer_that_was_written_late_and_starts_nobody(self):
        """First that it is written. The three minutes begin there, however long ago it was said."""
        self.asked()
        self.w.multica.works, self.w.multica.down = False, True
        self.w.type("可以")
        self.w.run(10)
        self.w.multica.down = None
        self.w.run(30)
        (written, first), (idle, second) = self.w.heard()[2:]
        self.assertIn("已照你的話寫回 LAB-1：「可以」。還沒看到它開工，我會繼續看", first)
        self.assertEqual(second, "Focus · 你的話已經寫回 LAB-1，但過了 3 分鐘還沒有代理開工。")
        self.assertGreaterEqual(idle - written, 3)
        self.assertLess(idle - written, 6)
        self.calm()

    def test_an_answer_right_before_multica_goes_away(self):
        """The agents start when it is back. They have three minutes from then on before anybody says that they did not."""
        for minutes, told in ((2, 0), (9, 1)):
            with self.subTest(minutes), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one)
                w.run(10)
                w.multica.works = False
                w.type("可以")
                w.multica.down = True
                w.run(12)
                w.multica.down = None
                w.at(minutes * MIN, lambda: one["runs"].append(run(w.now, agent=ANN, trigger=[one["comments"][-1]["id"]])))
                w.run(30)
                self.assertEqual(sum("還沒有代理開工" in s for s in w.said()), told, w.said())
                self.calm(w)

    def test_the_receipt_keeps_its_distance_to_another_message(self):
        """The phone drops the second of two messages within a minute, here the word that the answer arrived."""
        two = self.w.order("LAB-2")
        self.asked()
        self.w.multica.down = True
        self.w.type("LAB-1 可以")
        self.w.ask(two, "[WAIT-HUMAN] Which size?")
        self.w.run(10)
        self.w.multica.down = None
        self.w.run(10)
        minutes = [m for m, s in self.w.heard()[2:]]
        self.assertEqual(len(minutes), 2)
        self.assertGreater((minutes[1] - minutes[0]) * MIN, 60)


    def test_a_receipt_that_no_turn_has_shown(self):
        """The model failed or was stopped after the words were written. The chat gets the receipt once, as a message of its own."""
        self.asked()
        with patch.object(turns.Turns, "after", lambda *a, **k: None):
            turn = self.w.begin("可以")
            with patch.object(turns, "response", lambda *a: None), self.assertRaises(AttributeError):
                self.w.finish(turn)
            self.w.typing.clear()
            with self.w.turn(CHAT, None) as (rows, copy_, _):
                copy_.end(turn_id=turn)
        with self.w.focus.ledger() as led:
            led.save("answers", submission="s-" + turn, item=led.one("SELECT key FROM items")["key"], words="可以", at=self.w.now, state="done", chat=CHAT,
                     note="Focus：已照你的話寫回 LAB-1：「可以」。", told=None, run="r")
        self.w.run(1.5)
        self.assertEqual(len(self.w.said()), 1)
        self.w.run(30)
        self.assertEqual(self.w.said()[1:], ["Focus：已照你的話寫回 LAB-1：「可以」。"])
        self.calm()

    def test_several_receipts_are_one_message(self):
        self.w.run(1)
        with self.w.focus.ledger() as led:
            for n, state in enumerate(("done", "lost", "waiting", "replaced")):
                led.save("items", key=f"k{n}", ref=f"i{n}", code=f"LAB-{n}", state="closed")
                led.save("answers", submission=f"s{n}", item=f"k{n}", words="x", at=self.w.now, state=state, chat=CHAT, note=f"Note {n}.", run="r")
        with patch("talaria_focus.answers.push"):
            self.w.run(10)
        self.assertEqual(self.w.said(), ["Focus · Note 0.\n\nNote 1."])
        self.calm()

    def test_only_the_newest_answer_is_tried_again(self):
        self.asked()
        with self.w.focus.ledger() as led:
            key = led.one("SELECT key FROM items")["key"]
            for n, words in enumerate(("Red", "Blue")):
                led.save("answers", submission=f"s{n}", item=key, words=words, at=self.w.now + n, state="waiting", chat=CHAT, note="")
        self.w.run(10)
        self.assertEqual(self.w.ours(), ["Blue"])
        with self.w.focus.ledger() as led:
            self.assertEqual([r["state"] for r in led.rows("SELECT state FROM answers")], ["replaced", "done"])
        self.calm()

    def test_a_turn_settles_an_answer_while_the_worker_looks_at_it(self):
        """What the turn has brought to an end stays as it is."""
        for newer in (False, True):
            with self.subTest(newer=newer), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one)
                w.run(10)
                with w.focus.ledger() as led:
                    key = led.one("SELECT key FROM items")["key"]
                    for n in range(1 + newer):
                        led.save("answers", submission=f"s{n}", item=key, words="Red", at=w.now, state="waiting", chat=CHAT, note="", failed=w.now - 2 * HOUR)

                    def settle(*_):
                        led.db.execute("UPDATE answers SET state='done', note='Written.', told=1, seen=1 WHERE submission='s0'")
                        return "Lost."

                    def retry(row, now, real=w.worker.retry):
                        if newer and row["submission"] == "s0":
                            settle()
                        real(row, now)
                    with patch.object(w.worker, "retry", retry), patch("talaria_focus.answers.push"), patch.object(text, "lost", settle):
                        w.run(3)
                    self.assertEqual(led.one("SELECT state, note, told FROM answers WHERE submission='s0'"), dict(state="done", note="Written.", told=1))

    def test_the_hour_counts_from_the_first_refusal(self):
        """Multica was away for three hours. That alone is no reason to give up when the first write after it fails."""
        self.asked()
        self.w.multica.down = True
        self.w.type("可以")
        self.w.run(180)
        self.w.multica.down, self.w.multica.refuse = None, Down("try again later", False, 503)
        self.w.run(30)
        self.assertEqual(len(self.w.said()), 2)
        self.w.multica.refuse = None
        self.w.run(5)
        self.assertEqual((self.w.ours(), len(self.w.said())), (["可以"], 3))
        self.assertNotIn("還沒有代理開工", "".join(self.w.said()))
        self.calm()


class RestartTest(Case):
    def halted(self, w=None):
        w = w or self.w
        one = w.order()
        w.run(2)
        w.halt(one)
        return one

    def test_a_refused_hand_off_is_carried_on_without_a_word(self):
        one = self.halted()
        self.w.run(4.9)
        self.assertEqual(self.w.ours(), [])
        self.w.run(60)
        self.assertEqual(self.w.ours(), [f"[@Bob](mention://agent/{BOB}) {GO}。"])
        self.assertEqual(one["comments"][-1]["parent"], one["handoffs"][0]["comment"])
        self.assertEqual((self.w.said(), self.w.hermes.shown() or {}), ([], {}))
        self.calm()

    def test_a_stop_behind_something_to_look_at(self):
        """The agents went on after they had asked for a look. The look stays open while Focus lets the work go on."""
        for answer in (0, 3, 9):                                # never, before the restart, behind it
            with self.subTest(answer=answer), self.world() as w:
                one = w.order()
                w.run(2)
                w.ask(one, "[WAIT-HUMAN] Please look https://demo.example.com/page")
                w.run(8)
                self.assertEqual([s.count("LAB-1 做好了，等你看") for s in w.said()], [1])
                one["comments"].append(comment(w.now, "Bob, check the numbers"))
                one["handoffs"].append(handoff(w.now, kind="member", to=BOB, comment=one["comments"][-1]["id"]))
                one["runs"].append(run(w.now, agent=BOB))
                w.run(20)
                w.halt(one)
                w.run(answer or 9)
                self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
                if answer:
                    self.assertIn("Focus：已照你的話寫回 LAB-1：「OK」。Ann 已經接手。", w.type("LAB-1 OK"))
                    self.assertEqual(one["comments"][-1]["parent"], one["comments"][0]["id"])
                w.run(30)
                again = [f"[@Bob](mention://agent/{BOB}) {GO}。"]
                self.assertEqual(w.ours(), {0: again, 3: ["OK"], 9: again + ["OK"]}[answer])
                self.assertEqual(len(w.said()), 2 if answer else 1)
                self.assertEqual(len(w.hermes.shown() or {}), 0 if answer else 1)
                self.calm(w)

    def test_a_restart_that_starts_nobody_is_told(self):
        self.halted()
        self.w.multica.works = False
        self.w.run(7)
        self.assertEqual((len(self.w.ours()), self.w.said()), (1, []))
        self.w.run(60)
        (minute, said), = self.w.heard()
        self.assertLess(minute, 2 + 5 + 7)
        self.assertIn("LAB-1 停住了", said)
        self.assertIn("回「繼續」我就再接一次", said)
        self.assertEqual((len(self.w.ours()), list(self.w.hermes.shown().values())), (1, ["blocked"]))
        self.calm()

    def test_a_restart_that_starts_nobody_on_an_issue_that_cannot_be_read(self):
        """Hermes starts anew as well. The restart is not forgotten, it is told when the issue can be read again."""
        self.halted()
        self.w.multica.works = False
        self.w.run(6)
        self.assertEqual((len(self.w.ours()), self.w.said()), (1, []))
        self.w.kill()
        self.w.multica.broken = {"i-LAB-1"}
        self.w.run(20)
        self.assertEqual(self.w.said(), [])
        self.w.multica.broken = set()
        self.w.run(20)
        said, = self.w.said()
        self.assertIn(text.WHY["late"], said)
        self.assertEqual((len(self.w.ours()), self.w.hermes.shown()), (1, {"LAB-1 停住了：Build part LAB-1": "blocked"}))
        self.calm()

    def test_switched_off_it_only_tells(self):
        self.w.settings["auto_restart"] = False
        self.halted()
        self.w.run(60)
        self.assertEqual(self.w.ours(), [])
        (minute, said), = self.w.heard()
        self.assertLess(minute, 2 + 7)
        self.assertIn("原因：代理之間來回交接太多次，被 Multica 擋下。", said)
        self.calm()

    def test_nobody_could_go_on(self):
        for reason, change in (("代理的額度用完了", lambda m: m.empty.add("rt-Bob")), ("執行的機器沒有連線", lambda m: m.online.update({"rt-Bob": False})),
                               ("要接手的代理已經停用", lambda m: m.people[BOB].update(archived=True)), ("要接手的代理已經停用", lambda m: m.people.pop(BOB))):
            with self.subTest(reason), self.world() as w:
                change(w.multica)
                self.halted(w)
                w.run(60)
                self.assertEqual(w.ours(), [])
                (minute, said), = w.heard()
                self.assertLess(minute, 2 + 7)
                self.assertIn(f"原因：{reason}。", said)
                self.assertEqual(list(w.hermes.shown().values()), ["blocked"])
                self.calm(w)

    def test_a_run_that_failed_is_told_and_not_repeated(self):
        for reason, words in (("agent_error.provider_quota_limit", "代理的額度用完了"), ("runtime_timeout", "最後一次執行失敗")):
            with self.subTest(reason), self.world() as w:
                one = w.order()
                w.run(2)
                w.rest(one, "failed", reason=reason)
                w.run(30)
                self.assertEqual(w.ours(), [])
                (_, said), = w.heard()
                self.assertIn(f"原因：{words}。", said)
                self.calm(w)

    def test_three_times_a_day_and_then_it_is_told(self):
        one = self.halted()
        for n in range(3):
            self.w.run(20)
            self.assertEqual((len(self.w.ours()), self.w.said()), (n + 1, []))
            self.w.halt(one)
        self.w.run(20)
        self.assertEqual(len(self.w.ours()), 3)
        (_, said), = self.w.heard()
        self.assertIn("LAB-1 停住了", said)
        one["runs"].append(run(self.w.now))                                      # a day later there is room again
        self.w.run(24 * 60)
        self.w.halt(one)
        self.w.run(20)
        self.assertEqual((len(self.w.ours()), len(self.w.said())), (4, 1))
        self.calm()

    def test_somebody_else_carried_it_on(self):
        one = self.halted()
        self.w.run(3)
        one["runs"].append(run(self.w.now))
        self.w.run(30)
        self.assertEqual((self.w.ours(), self.w.said()), ([], []))
        self.calm()

    def test_multica_fails_while_it_is_restarted(self):
        """The words may or may not have arrived. Either way one restart, and no word to the user."""
        for arrived in (True, False):
            with self.subTest(arrived=arrived), self.world() as w:
                write = w.multica.comment

                def cut(*args):
                    arrived and write(*args)
                    w.multica.comment = write
                    raise Down("multica did not answer in time", None)
                w.multica.comment = cut
                self.halted(w)
                w.run(30)
                self.assertEqual((len(w.ours()), w.said()), (1, []))
                self.calm(w)

    def test_multica_goes_away_in_the_middle_of_a_restart(self):
        """The words are noted and cannot be written for ten minutes. The user is not asked for what is done anyway."""
        self.halted()
        self.w.multica.refuse = Down("busy", False, 503)
        self.w.run(5.2)
        self.w.multica.down = True
        self.w.run(10)
        self.w.multica.down = self.w.multica.refuse = None
        self.w.run(30)
        self.assertEqual((len(self.w.ours()), self.w.said()), (1, []))
        self.calm()

    def test_a_restart_that_multica_keeps_refusing(self):
        self.halted()
        self.w.multica.refuse = Down("comments are closed", False, 403)
        self.w.run(12)
        (minute, said), = self.w.heard()
        self.assertLess(minute, 2 + 5 + 6)
        self.assertIn(text.WHY["unsent"], said)                                 # nobody was asked to go on, so nobody can be late
        self.w.multica.refuse = None
        self.w.run(60)
        self.assertEqual((self.w.ours(), len(self.w.said())), ([], 1))
        self.calm()

    def test_a_restart_whose_comment_is_not_possible(self):
        """The comment it should go under was deleted, and the issue is still there."""
        self.halted()
        self.w.multica.refuse = Missing("comment not found")
        self.w.run(60)
        (minute, said), = self.w.heard()
        self.assertLess(minute, 2 + 5 + 3)
        self.assertIn(text.WHY["unsent"], said)
        self.assertEqual(self.w.hermes.shown(), {"LAB-1 停住了：Build part LAB-1": "blocked"})
        self.calm()

    def test_a_restart_without_a_known_chat(self):
        one = self.halted()
        one["code"] = "LAB-9"
        self.w.run(30)
        self.assertEqual((len(self.w.ours()), self.w.said()), (1, []))
        self.calm()


class SilentTest(Case):
    def test_an_order_without_a_card_that_falls_silent(self):
        """Its chat stands on the issue. Nothing changes there any more, so only the clock brings it up. The lead of the project goes on."""
        w = self.w
        one = w.multica.rows["i-LAB-1"] = issue("LAB-1", url="https://m.example/LAB-1", home=LAB, lead=LEAD, since=w.now, created=w.now, runs=[run(w.now)])
        w.run(2)
        w.rest(one)
        w.run(115)
        self.assertEqual((w.said(), w.said(LAB)), ([], []))
        w.run(60)
        said, = w.said(LAB)
        for words in (text.NEWS + "**LAB-1 停住了", "超過 2 小時沒有任何動靜"):
            self.assertIn(words, said)
        w.type("繼續", LAB)
        self.assertEqual([c.count("mention://agent/" + LEAD) for c in w.ours()], [1])
        self.assertEqual(w.said(), [])
        self.calm()


    def review(self, words="Everything is done: https://demo.example.com/page", w=None, **more):
        """An order whose agent has handed it in, without asking anybody."""
        w = w or self.w
        one = w.multica.rows["i-LAB-1"] = issue("LAB-1", url="https://m.example/LAB-1", **dict(home=LAB, lead=LEAD, since=w.now, created=w.now, runs=[run(w.now)]) | more)
        w.run(2)
        w.ask(one, words)
        one.update(status="in_review", since=w.now)
        return one

    def test_an_order_in_review(self):
        """The last word is an agent's: something to look at after five minutes, told once. The reply goes under that comment."""
        one = self.review()
        self.w.run(4)
        self.assertEqual(self.w.said(LAB), [])
        self.w.run(3)
        said, = self.w.said(LAB)
        for words in (text.NEWS + "**LAB-1 做好了，等你看", "> Everything is done", f"#comment-{one['comments'][0]['id']})", "沒問題就回「可以」"):
            self.assertIn(words, said)
        self.w.run(200)
        self.assertEqual(len(self.w.said(LAB)), 1)
        self.assertIn("已照你的話寫回 LAB-1：「可以」", self.w.type("可以", LAB))
        self.assertEqual((self.w.ours(), one["comments"][-1]["parent"]), (["可以"], one["comments"][0]["id"]))
        self.w.run(100)                                                         # an agent has begun, and nothing comes back
        self.assertEqual((len(self.w.said(LAB)), self.w.hermes.shown()), (2, {}))
        self.calm()

    def test_an_order_in_review_that_moves_once_more(self):
        """An agent works on after it was told. The same words again are no news, other words are."""
        for words, times in (("Everything is done: https://demo.example.com/page", 1), ("Now with the size: https://demo.example.com/page2", 2)):
            with self.subTest(words), self.world() as w:
                one = self.review(w=w)
                w.run(8)
                one["runs"].append(run(w.now))
                w.run(10)
                w.ask(one, words)
                w.run(4)
                self.assertEqual(len(w.said(LAB)), 1)
                w.run(30)
                self.assertEqual(len(w.said(LAB)), times)
                self.calm(w)

    def test_an_order_in_review_while_something_moves_below_it(self):
        one = self.review()
        below = self.w.multica.rows["i-LAB-2"] = issue("LAB-2", parent=one["id"], since=self.w.now, created=self.w.now, runs=[run(self.w.now)])
        self.w.run(60)
        self.assertEqual(self.w.said(LAB), [])
        self.w.rest(below)
        self.w.run(4)
        self.assertEqual(self.w.said(LAB), [])
        self.w.run(3)
        self.assertEqual(["LAB-1 做好了，等你看" in s for s in self.w.said(LAB)], [True])
        self.calm()

    def test_an_order_in_review_that_the_user_takes_off_the_board(self):
        self.review()
        self.w.run(10)
        mine, = [c for c in self.w.hermes.ours() if c["status"] == "blocked"]
        self.w.hermes("kanban", "--board", BOARD, "archive", mine["id"])
        self.w.run(200)
        self.assertEqual((len(self.w.said(LAB)), self.w.hermes.shown()), (1, {}))
        self.calm()

    def test_an_order_in_review_after_the_word_of_the_user(self):
        """Then nobody has handed anything in. It has stopped, after two hours."""
        one = self.review()
        one["comments"].append(comment(self.w.now, "Please check the size as well", "member"))
        self.w.run(110)
        self.assertEqual(self.w.said(LAB), [])
        self.w.run(30)
        said, = self.w.said(LAB)
        self.assertIn("LAB-1 停住了", said)
        self.calm()


class StewardTest(Case):
    """Matters of a listed profile go to its agent first, on a card of its own."""

    def setUp(self):
        super().setUp()
        self.w.settings["stewards"] = "default:quiet"

    def given(self, w=None):
        """The cards the agents got, the oldest first."""
        return list((w or self.w).hermes.boards.get(HAND, dict(cards={}))["cards"].values())

    def asked(self, w=None, words=ASK):
        """A question that has lasted, and the card with it."""
        w = w or self.w
        one = w.order()
        w.run(2)
        w.ask(one, words)
        w.run(7)
        card, = self.given(w)
        self.assertEqual(w.said(), [])
        return one, card

    def begin(self, card):
        card["status"] = "running"
        card["runs"].append(dict(started_at=int(self.w.now), ended_at=None, summary=None))
        for what in ("claimed", "tip_scratch_workspace", "spawned", "owner_admitted", "worker_bound", "heartbeat"):
            self.w.hermes.event(card, what)

    def end(self, card, status, *whats, **data):
        card["status"] = status
        card["runs"][-1].update(ended_at=int(self.w.now), summary=data.get("summary"))
        for what in whats:
            self.w.hermes.event(card, what, **data)
        if status == "done":
            self.w.hermes.event(card, "worker_result")

    def stop(self, card, reason, kind="needs_input"):
        """The agent blocks its card with the tool. Only the event and the run hold the reason."""
        self.w.hermes.block(card, reason, kind, tool=True)
        card["runs"][-1].update(ended_at=int(self.w.now), summary=reason)

    def answer(self, one, words="Blue"):
        """The agent uses the same sign-in as the user."""
        one["comments"].append(comment(self.w.now, words, "member"))

    def state(self, w=None):
        with (w or self.w).focus.ledger() as led:
            return [(i["state"], i["why"]) for i in led.rows("SELECT * FROM items WHERE code='LAB-1' ORDER BY since")]

    def test_the_agent_gets_a_card_and_the_chat_hears_nothing(self):
        one, card = self.asked()
        self.assertEqual((card["title"], card["assignee"], card["status"]), ("LAB-1 Build part LAB-1", "default", "ready"))
        for words in ("**LAB-1 在等你決定：Build part LAB-1**", "> Which colour?", "https://m.example/LAB-1#comment-", text.HANDOVER):
            self.assertIn(words, card["body"])
        self.assertEqual((self.w.hermes.shown() or {}, self.w.hermes.boards[HAND]["subs"], self.state()), ({}, [], [("handed", None)]))
        self.begin(card)
        self.w.run(25)
        self.assertEqual((self.w.said(), len(self.given()), self.w.hermes.shown() or {}), ([], 1, {}))
        self.calm()

    def test_every_kind_of_matter(self):
        def failed(w, one):
            w.rest(one, "failed", reason="agent_error.provider_quota_limit")

        def halted(w, one):
            w.multica.empty.add("rt-Bob")                                       # nobody can go on by themselves
            w.halt(one)
        for what, title, words in ((lambda w, one: w.ask(one, "[WAIT-HUMAN] Please look https://demo.example.com/page"), "做好了，等你看", "demo.example.com"),
                                   (lambda w, one: w.close(one), "做完了", "打開工單"), (failed, "停住了", "代理的額度用完了"), (halted, "停住了", "代理的額度用完了")):
            with self.subTest(title), self.world() as w:
                w.settings["stewards"] = "default" + (":quiet" if title == "做完了" else "")       # else the end is told directly
                one = w.order()
                w.run(2)
                what(w, one)
                w.run(8)
                card, = self.given(w)
                self.assertIn(f"LAB-1 {title}：", card["body"])
                self.assertIn(words, card["body"])
                self.assertEqual((w.said(), w.ours(), w.hermes.shown() or {}), ([], [], {}))
                self.calm(w)

    def test_a_planned_wait_is_only_listed(self):
        one = self.w.order()
        self.w.run(2)
        self.w.rest(one)
        one["wakeups"].append(wakeup(self.w.now + 5 * HOUR))
        self.w.run(20)
        self.assertEqual((self.w.said(), self.given(), len(self.w.hermes.shown())), ([], [], 1))
        self.calm()

    def test_other_profiles_are_told_as_before(self):
        one = self.w.order("LAB-1", LAB)
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        said, = self.w.said(LAB)
        self.assertIn("LAB-1 在等你決定", said)
        self.assertEqual((self.given(), HAND in self.w.hermes.boards), ([], False))
        self.calm()

    def test_a_finished_card(self):
        """Quiet: not a word. Otherwise one message with what the agent wrote. Neither way does the matter come back."""
        for how, stop in ((":quiet", False), ("", False), (":quiet", True), ("", True)):
            with self.subTest(how, stop=stop), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default" + how
                if stop:                                                        # the end of the card settles it, whatever stands on the issue
                    one = w.order()
                    w.run(2)
                    w.rest(one, "failed", reason="runtime_timeout")
                    w.run(7)
                    card, = self.given(w)
                else:
                    one, card = self.asked(w)
                self.begin(card)
                w.run(3)
                if not stop:                                                    # in the same minute, so the worker has not read it yet
                    self.answer(one)
                self.end(card, "done", "completed", summary="Chose blue. It is live.")
                w.run(180)
                if how:
                    self.assertEqual(w.said(), [])
                else:
                    said, = w.said()
                    for words in (text.NEWS + "**default 處理好了 LAB-1：Build part LAB-1**", "> Chose blue. It is live.", "[打開工單](https://m.example/LAB-1)"):
                        self.assertIn(words, said)
                self.assertEqual((w.hermes.shown() or {}, len(self.given(w)), w.agents_asked), ({}, 1, 0))
                self.assertEqual(self.state(w), [("closed", "steward" if stop else "moved on")])
                self.calm(w)

    def test_a_finished_card_whose_question_still_stands(self):
        """The agent wrote its question into the summary, or did nothing. The user gets the matter, also from a quiet profile."""
        for how, wrote in itertools.product((":quiet", ""), ("Should it be blue?", "")):
            with self.subTest(how, wrote=wrote), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default" + how
                one, card = self.asked(w)
                self.begin(card)
                self.end(card, "done", "completed", summary=wrote)
                w.run(120)
                said, = w.said()
                for words in ("LAB-1 在等你決定", text.LOOKED, "> Which colour?", *(["> " + wrote] if wrote else [])):
                    self.assertIn(words, said)
                self.assertNotIn(text.LEFT, said)
                self.assertEqual((card["status"], len(self.given(w)), list(w.hermes.shown().values())), ("done", 1, ["blocked"]))
                self.assertIn("已照你的話寫回 LAB-1", w.type("可以"))
                self.assertEqual(w.ours(), ["可以"])
                self.calm(w)

    def test_the_agent_answers_and_finishes_in_the_middle_of_a_pass(self):
        """The issue was read a moment before. It is read once more, so that nobody is asked what has just been answered."""
        self.w.settings["stewards"] = "default"
        one, card = self.asked()
        self.begin(card)
        self.w.run(2)
        real = worker.Worker.handed

        def late(me, now):
            worker.Worker.handed = real
            self.answer(one)
            self.end(card, "done", "completed", summary="Blue.")
            real(me, now)
        with patch.object(worker.Worker, "handed", late):
            self.w.run(30)
        self.assertEqual([s.count("處理好了 LAB-1") for s in self.w.said()], [1])
        self.calm()

    def test_a_finished_card_while_multica_cannot_be_read(self):
        """Nobody knows whether the agent has answered there, so it waits."""
        one, card = self.asked()
        self.begin(card)
        self.w.multica.down = True
        self.answer(one)
        self.end(card, "done", "completed", summary="Ready.")
        self.w.run(20)
        self.assertEqual(self.state(), [("handed", None)])
        self.w.multica.down = None
        self.w.run(20)
        self.assertEqual((self.w.said(), self.state()), ([], [("closed", "moved on")]))
        self.calm()

    def test_a_card_that_breaks_off_after_the_agent_has_acted(self):
        """Its matter is closed by then, so there is one message about the card itself, also from a quiet profile."""
        ends = dict(crashed=lambda card: self.end(card, "blocked", "gave_up"), late=lambda card: self.end(card, "blocked", "timed_out", "gave_up"),
                    unable=lambda card: self.stop(card, "No access to the shop", "capability"))
        for how, stop in ends.items():
            with self.subTest(how), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default:quiet"
                one, card = self.asked(w)
                self.begin(card)
                self.answer(one)
                w.run(3)
                self.assertEqual(self.state(w), [("closed", "moved on")])
                w.hermes.comment(card, "Deploying now.", "default")
                stop(card)
                w.run(120)
                said, = w.said()
                for words in ("default 處理 LAB-1 時中斷了：Build part LAB-1", "> No access to the shop" if how == "unable" else "> Deploying now.", "(https://m.example/LAB-1)"):
                    self.assertIn(words, said)
                self.assertEqual((card["status"], w.hermes.shown() or {}, w.agents_asked), ("archived", {}, 0))
                with w.focus.ledger() as led:
                    self.assertEqual([r["state"] for r in led.rows("SELECT * FROM hands")], ["done"])
                self.calm(w)

    def test_one_card_at_a_time_for_an_issue(self):
        """What is asked while the card runs waits for its end, and is then given to the agent as well."""
        for answered in (True, False):                                          # the first question was answered before, or both stand there
            with self.subTest(answered=answered), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default:quiet"
                one, card = self.asked(w)
                self.begin(card)
                if answered:
                    self.answer(one)
                w.run(2)
                one["comments"].append(comment(w.now, "[WAIT-HUMAN] Which size?"))
                w.run(25)
                self.assertEqual((len(self.given(w)), w.said(), w.hermes.shown() or {}), (1, [], {}))
                self.end(card, "done", "completed", summary="Blue.")
                w.run(8)
                _, new = self.given(w)
                self.assertEqual(("Which size?" in new["body"], new["status"], w.said()), (True, "ready", []))
                self.assertEqual(self.state(w)[-1], ("handed", None))
                self.calm(w)

    def test_hermes_wakes_the_chat_for_a_card_that_names_the_issue(self):
        """The agent of the chat reports that card. The question on the issue is not added, as the agent gets it on a card of its own."""
        for how, given in (("default", 1), ("", 0)):
            with self.subTest(how), self.world() as w:
                w.settings["stewards"] = how
                one = w.order()
                w.run(2)
                card = w.hermes.put("default", "Watch LAB-1", "", "running")
                w.subscribe(card, CHAT)
                w.ask(one)
                w.run(2)
                w.hermes("kanban", "complete", card["id"], "--summary=ready")
                w.run(9)
                self.assertEqual((w.agents_asked, len(self.given(w)), sum("Which colour?" in s for s in w.said())), (1, given, 1 - given), w.said())
                self.calm(w)

    def test_a_finished_card_that_was_archived_since(self):
        self.w.settings["stewards"] = "default"
        one, card = self.asked()
        self.begin(card)
        self.answer(one)
        self.end(card, "done", "completed", summary="Ready.")
        self.w.hermes("kanban", "--board", HAND, "archive", card["id"])
        self.w.run(30)
        self.assertEqual([s.count("處理好了 LAB-1") for s in self.w.said()], [1])
        self.calm()

    def test_a_report_does_not_stand_for_the_end_of_the_issue(self):
        self.w.settings["stewards"] = "default"
        one, card = self.asked()
        self.begin(card)
        self.w.close(one)
        self.end(card, "done", "completed", summary="LAB-1 is all right.")
        self.w.run(10)
        first, second = self.w.said()
        self.assertIn("處理好了 LAB-1", first)
        self.assertIn("**LAB-1 做完了", second)
        self.assertEqual(len(self.given()), 1)
        self.calm()

    def test_finished_work_is_told_directly(self):
        """The end is what the user waits for. No card for the agent, and one message."""
        self.w.settings["stewards"] = "default"
        one = self.w.order()
        self.w.run(2)
        self.w.close(one)
        self.w.run(60)
        said, = self.w.said()
        self.assertTrue(said.startswith("Focus · **LAB-1 做完了") and said.endswith(text.DONE), said)
        self.assertEqual(self.given(), [])
        self.calm()

    def test_the_end_of_an_issue_waits_for_the_card_about_it(self):
        self.w.settings["stewards"] = "default"
        one, card = self.asked()
        self.begin(card)
        self.w.close(one)
        self.w.run(15)
        self.assertEqual(self.w.said(), [])
        self.end(card, "done", "completed", summary="Blue.")
        self.w.run(10)
        self.assertCountEqual([[words in s for words in ("**LAB-1 做完了", "處理好了 LAB-1")] for s in self.w.said()], [[True, False], [False, True]])
        self.calm()

    def looked(self, w, how="", words="[WAIT-HUMAN] Please look https://demo.example.com/page", kind="look"):
        """Something to look at, or work that failed, with the card of the agent, which is at work on it."""
        self.w = w
        w.settings["stewards"] = "default" + how
        one = w.order()
        w.run(2)
        if kind == "look":
            w.ask(one, words)
            one.update(status="in_review", since=w.now)
        else:
            w.rest(one, "failed", reason="runtime_timeout")
        w.run(8)
        card, = self.given(w)
        self.begin(card)
        w.run(2)
        return one, card

    def test_the_agent_closes_the_issue(self):
        """It uses the sign-in of the user, so the end of the issue is no news of its own. One message, with what the agent wrote."""
        for how, kind in itertools.product(("", ":quiet"), ("look", "stopped")):
            with self.subTest(how, kind=kind), self.world() as w:
                one, card = self.looked(w, how, kind=kind)
                self.answer(one, "All checked.")
                w.close(one, mover="member")
                self.end(card, "done", "completed", summary="The page is ready.")
                w.run(180)
                if how:
                    self.assertEqual(w.said(), [])
                else:
                    said, = w.said()
                    self.assertIn("default 處理好了 LAB-1", said)
                    self.assertTrue(said.endswith("\n\n" + text.DONE) and said.count(text.DONE) == 1, said)
                self.assertEqual((len(self.given(w)), w.hermes.shown() or {}), (1, {}))
                self.calm(w)

    def test_the_agent_sends_the_work_back(self):
        """Nobody is told. When the work is handed in again, the agent gets it again. A part of the time the worker has seen it before the card ended."""
        for kind, seen in itertools.product(("look", "stopped"), (False, True)):
            with self.subTest(kind, seen=seen), self.world() as w:
                one, card = self.looked(w, kind=kind)
                self.answer(one, "The size is missing.")
                one.update(status="in_progress", since=w.now, mover="member")
                if seen:
                    w.run(2)
                self.end(card, "done", "completed", summary="Sent back.")
                w.run(3)
                one["runs"].append(run(w.now))
                w.run(60)
                self.assertEqual((w.said(), len(self.given(w)), w.hermes.shown() or {}), ([], 1, {}))
                w.ask(one, "[WAIT-HUMAN] Now with the size: https://demo.example.com/page2")
                one.update(status="in_review", since=w.now, mover="agent")
                w.run(8)
                self.assertEqual((w.said(), len(self.given(w))), ([], 2))
                self.calm(w)

    def test_the_agent_sends_the_work_back_while_multica_cannot_be_read(self):
        one, card = self.looked(self.w)
        self.answer(one, "The size is missing.")
        one.update(status="in_progress", since=self.w.now, mover="member")
        self.w.run(2)
        self.w.multica.down = True
        self.end(card, "done", "completed", summary="Sent back.")
        self.w.run(10)
        with self.w.focus.ledger() as led:
            self.assertEqual([r["state"] for r in led.rows("SELECT * FROM hands")], ["open"])
        self.w.multica.down = None
        self.w.run(20)
        self.assertEqual(self.w.said(), [])
        with self.w.focus.ledger() as led:
            self.assertEqual([r["state"] for r in led.rows("SELECT * FROM hands")], ["done"])
        self.calm()

    def test_the_agent_sends_the_work_back_with_the_answer_of_the_user(self):
        """Who has decided something hears what became of it."""
        one, card = self.looked(self.w)
        self.stop(card, "Blue or red?")
        self.w.run(8)
        self.w.type("可以")
        self.assertEqual(card["status"], "ready")
        self.begin(card)
        self.w.run(2)
        self.answer(one, "Make it blue.")
        one.update(status="in_progress", since=self.w.now, mover="member")
        self.end(card, "done", "completed", summary="It will be blue.")
        self.w.run(30)
        self.assertEqual([s.count("處理好了 LAB-1") for s in self.w.said()], [0, 0, 1])
        self.calm()

    def test_the_agent_only_writes_a_summary(self):
        """Something to look at comes back to the user. Work that stands still as before is at least reported."""
        for kind in ("look", "stopped"):
            with self.subTest(kind), self.world() as w:
                _, card = self.looked(w, kind=kind)
                self.end(card, "done", "completed", summary="Looks good.")
                w.run(120)
                said, = w.said()
                for words in ("> Looks good.", *(["**LAB-1 做好了，等你看", text.LOOKED, "demo.example.com/page"] if kind == "look" else ["處理好了 LAB-1"])):
                    self.assertIn(words, said)
                self.calm(w)

    def test_an_order_in_review(self):
        """Nobody is asked outright on it. The agent gets it first, and settles it or sends it back."""
        for closes in (True, False):
            with self.subTest(closes=closes), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default"
                one = w.multica.rows["i-LAB-1"] = issue("LAB-1", url="https://m.example/LAB-1", home=CHAT, lead=LEAD, since=w.now, created=w.now, runs=[run(w.now)])
                w.run(2)
                w.ask(one, "Everything is done.")
                one.update(status="in_review", since=w.now)
                w.run(8)
                card, = self.given(w)
                self.assertIn("> Everything is done.", card["body"])
                self.begin(card)
                self.answer(one, "Checked." if closes else "The size is missing.")
                one.update(status="done" if closes else "in_progress", since=w.now, mover="member")
                self.end(card, "done", "completed", summary="Checked.")
                w.run(100)
                self.assertEqual((["處理好了 LAB-1" in s for s in w.said()], len(self.given(w))), ([True] if closes else [], 1))
                self.calm(w)

    def test_two_finished_cards_are_one_message(self):
        self.w.settings["stewards"] = "default"
        rows = [self.w.order(code) for code in ("LAB-1", "LAB-2")]
        self.w.run(2)
        for one in rows:
            self.w.ask(one)
        self.w.run(8)
        turn = self.w.begin()                                                   # they end one after the other while the chat is busy
        for card in self.given():
            self.begin(card)
            self.answer(next(one for one in rows if one["code"] in card["title"]))
            self.end(card, "done", "completed", summary="Ready.")
            self.w.run(2)
        self.w.finish(turn)
        self.w.run(30)
        _, said = self.w.said()
        for code in ("LAB-1", "LAB-2"):
            self.assertIn("處理好了 " + code, said)
        self.calm()

    def test_a_report_survives_the_end_of_the_process(self):
        self.w.settings["stewards"] = "default"
        one, card = self.asked()
        self.begin(card)
        self.answer(one)
        self.end(card, "done", "completed", summary="Ready.")
        real = board.Boards.wake

        def die(*_, **__):
            board.Boards.wake = real
            raise Crash
        with patch.object(board.Boards, "wake", die):
            self.w.run(3)
            self.assertIsNone(self.w.thread)
        self.w.run(30)
        self.assertEqual([s.count("處理好了 LAB-1") for s in self.w.said()], [1])
        self.calm()

    def test_something_new_is_asked_after_the_card(self):
        one, card = self.asked()
        self.begin(card)
        self.answer(one)
        self.end(card, "done", "completed", summary="Ready.")
        self.w.run(3)
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Which size?"))
        self.w.run(8)
        self.assertEqual([("Which size?" in c["body"]) for c in self.given()], [False, True])
        self.assertEqual(self.w.said(), [])
        self.calm()

    def test_a_card_that_waits_behind_another_one(self):
        """The agent works on one card at a time. The ten minutes begin when it is free."""
        long = self.w.hermes.put("default", "Something long", "", "running", assignee="default")
        long["runs"].append(dict(started_at=NOW, ended_at=None, summary=None))
        _, card = self.asked()
        self.w.run(40)
        self.assertEqual((card["status"], self.w.said()), ("ready", []))
        self.end(long, "done", "completed", summary="Ready.")
        self.w.run(8)
        self.assertEqual((card["status"], self.w.said()), ("ready", []))
        self.w.run(5)
        self.assertEqual(card["status"], "archived")
        self.assertIn(text.LEFT, self.w.said()[0])
        self.calm()

    def test_the_user_takes_the_question_of_the_agent_off_the_board(self):
        _, card = self.asked()
        self.begin(card)
        self.stop(card, "Blue or red?")
        self.w.run(10)
        mine, = [c for c in self.w.hermes.ours() if c["status"] == "blocked"]
        self.w.hermes("kanban", "--board", BOARD, "archive", mine["id"])
        self.w.run(60)
        self.assertEqual((card["status"], len(self.w.said()), self.w.hermes.shown()), ("archived", 1, {}))
        self.assertEqual(self.state(), [("closed", "taken off the board")])
        with self.w.focus.ledger() as led:
            self.assertEqual([r["state"] for r in led.rows("SELECT * FROM hands")], ["over"])
        self.calm()

    def test_the_agent_asks_the_user(self):
        one, card = self.asked()
        self.begin(card)
        self.stop(card, "Blue or red? I would take blue.")
        start = self.w.now
        self.w.run(30)
        (minute, said), = self.w.heard()
        self.assertLess(minute, (start - NOW) / MIN + 6.5)                      # Hermes says nothing about this card, so nobody waits for it
        self.assertEqual(said.splitlines()[0], f"Focus · **看板卡 {card['id']} 在等你決定：LAB-1 Build part LAB-1**")
        self.assertIn("> Blue or red?", said)
        self.assertEqual(said.count("在等你"), 1)
        self.assertEqual(list(self.w.hermes.shown().values()), ["blocked"])
        self.assertEqual(self.state(), [("handed", None)])
        self.assertIn(f"Focus：已照你的話寫回 看板卡 {card['id']}：「可以」。卡片已經放行", self.w.type("LAB-1 可以"))         # the number of the issue means the card
        self.assertEqual((card["status"], "可以" in card["comments"][-1]["body"], self.w.ours()), ("ready", True, []))
        self.begin(card)
        self.w.run(5)
        self.answer(one)
        self.end(card, "done", "completed", summary="Blue it is.")
        self.w.run(60)
        self.assertEqual((len(self.w.said()), self.w.hermes.shown(), self.state()), (3, {}, [("closed", "moved on")]))
        self.assertIn("處理好了 LAB-1", self.w.said()[-1])                       # the profile is quiet, but the user has decided something
        self.assertIn("> Blue it is.", self.w.said()[-1])
        self.calm()

    def forgotten(self):
        """The agent asked, the user answered, and the agent ended its card without a word on the issue."""
        one, card = self.asked()
        self.begin(card)
        self.stop(card, "LAB-1: Which colour, [@Ann](mention://agent/a-1)? I would take blue.")
        self.w.run(8)
        self.w.type("可以")
        self.assertEqual((card["status"], len(self.w.said())), ("ready", 2))
        self.begin(card)
        self.w.run(2)
        self.end(card, "done", "completed", summary="Blue it is.")
        return one, card

    def test_the_agent_forgets_to_write_the_answer_on_the_issue(self):
        """Focus writes it there, with the question behind it. Nobody is asked twice."""
        one, card = self.forgotten()
        self.w.run(60)
        self.assertEqual(self.w.ours(), ["可以\n\n（這是回答代理在看板卡上問的：「LAB-1: Which colour, @Ann? I would take blue.」）"])
        self.assertEqual(one["comments"][-1]["parent"], one["comments"][0]["id"])
        self.assertEqual((len(self.w.said()), len(self.given()), self.state()), (3, 1, [("closed", "answered")]))
        self.assertIn("Focus：已照你的話寫回 LAB-1：「可以", self.w.said()[-1])
        self.calm()

    def test_a_forgotten_answer_that_cannot_be_written(self):
        """It is tried for an hour. Then the user is told so once, and can still answer in the chat."""
        self.forgotten()
        self.w.multica.refuse = Down("server error", False, 500)
        self.w.run(30)
        self.assertEqual((len(self.w.said()), self.state()), (2, [("handed", None)]))
        self.w.run(60)
        self.w.multica.refuse = None
        self.w.run(20)
        self.assertEqual((len(self.w.said()), len(self.given()), self.state()), (3, 1, [("told", None)]))
        self.assertIn("一直寫不進 LAB-1", self.w.said()[-1])
        self.assertIn("已照你的話寫回 LAB-1", self.w.type("LAB-1 可以"))
        self.assertEqual((self.w.ours(), self.state()), (["可以"], [("closed", "answered")]))

    def asked_and_answered(self):
        one, card = self.asked()
        self.begin(card)
        self.stop(card, "Blue or red?")
        self.w.run(8)
        self.w.type("可以")
        self.assertEqual((card["status"], len(self.w.said())), ("ready", 2))
        self.begin(card)
        self.w.run(2)
        return one, card

    def test_the_agent_asks_a_second_time(self):
        """Hermes moves such a card to triage, may rewrite it within a minute and then starts the agent again. So the card goes, and the user gets the matter."""
        # The agent had moved the issue; Hermes was faster than the worker; the kind that the agent named, as Hermes counts only the same one.
        for moved, again, kind in itertools.product((False, True), (False, True), ("needs_input", None, "capability")):
            with self.subTest(moved=moved, again=again, kind=kind), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default:quiet"
                one, card = self.asked_and_answered()
                if moved:
                    self.answer(one)
                    w.run(2)
                self.stop(card, "Light or dark blue?", kind)
                self.assertEqual((card["status"], card["events"][-1]["kind"]), ("triage", "block_loop_detected") if kind == "needs_input" else ("blocked", "blocked"))
                if again:
                    w.hermes.event(card, "specified")
                    w.hermes.event(card, "promoted")
                    self.begin(card)
                w.run(3)
                self.assertEqual((card["status"], card["runs"][-1]["ended_at"] is None), ("archived", False))
                w.run(60)
                self.assertEqual(len(w.said()), 3)
                for words in ("> Light or dark blue?", *(["default 處理 LAB-1 時中斷了"] if moved else ["**LAB-1 在等你決定", text.SECOND, "> Which colour?"])):
                    self.assertIn(words, w.said()[-1])
                self.assertEqual(len(self.given(w)), 1)
                self.calm(w)

    def test_a_second_question_after_a_restart_of_hermes(self):
        """Also when so much has happened on the card since that Hermes does not show the first question any more."""
        for beats in (0, 60):
            with self.subTest(beats=beats), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default:quiet"
                _, card = self.asked_and_answered()
                w.kill()
                for _ in range(beats):
                    w.hermes.event(card, "heartbeat")
                w.advance(20)
                self.stop(card, "Light or dark blue?", None)
                w.run(3)
                self.assertEqual(card["status"], "archived")
                w.run(60)
                self.assertEqual((len(w.said()), text.SECOND in w.said()[-1], "> Light or dark blue?" in w.said()[-1]), (3, True, True), w.said())
                self.calm(w)

    def test_a_first_question_without_a_kind(self):
        """It is a question like any other. The answer of the user is not quoted in it, and neither is it in a later one."""
        one, card = self.asked()
        self.begin(card)
        self.stop(card, "Blue or red?", None)
        self.w.run(30)
        said, = self.w.said()
        self.assertIn("> Blue or red?", said)
        self.assertEqual(card["status"], "blocked")
        self.assertIn("卡片已經放行", self.w.type("可以"))
        self.begin(card)
        self.w.run(5)
        self.assertEqual((card["status"], len(self.w.said())), ("running", 2))
        self.answer(one)
        self.end(card, "done", "completed", summary="Blue.")
        self.w.run(10)
        self.assertIn("> Blue.", self.w.said()[-1])
        self.calm()

    def test_the_agent_asks_a_second_time_while_multica_cannot_be_read(self):
        """The card has to go at once all the same. The user hears of it when the issue can be read."""
        _, card = self.asked_and_answered()
        self.w.multica.down = True
        self.stop(card, "Light or dark blue?")
        self.w.run(3)
        self.assertEqual((card["status"], len(self.w.said())), ("archived", 2))
        self.w.multica.down = None
        self.w.run(30)
        self.assertEqual((len(self.w.said()), text.SECOND in self.w.said()[-1]), (3, True))
        self.calm()

    def test_a_card_that_cannot_be_taken_away(self):
        """It is tried again, and the user is told once."""
        _, card = self.asked()
        self.begin(card)
        self.end(card, "blocked", "timed_out", "gave_up")
        self.w.hermes.broken = [("archive", "no answer")]
        with self.assertLogs("talaria-focus", "ERROR"):
            self.w.run(4)
        self.assertEqual(self.w.said(), [])
        self.w.hermes.broken = []
        self.w.run(60)
        self.assertEqual((card["status"], len(self.w.said())), ("archived", 1))
        self.assertIn(text.LEFT, self.w.said()[0])

    def test_the_process_dies_while_a_card_is_taken_back(self):
        """At every step the user hears of it exactly once: as the matter itself, or as a card that broke off."""
        for moved in (False, True):
            for fuse in itertools.count(1):
                with self.subTest(moved=moved, fuse=fuse), self.world() as w:
                    self.w = w
                    w.settings["stewards"] = "default:quiet"
                    one, card = self.asked(w)
                    self.begin(card)
                    if moved:
                        self.answer(one)
                        w.run(2)
                    self.end(card, "blocked", "timed_out", "gave_up")
                    w.armed, w.fuse = 1, fuse
                    w.run(3)
                    w.armed, steps = 0, len(w.steps)
                    w.run(30)
                    self.assertEqual([("時中斷了" if moved else text.LEFT) in s for s in w.said()], [True], w.said())
                    self.calm(w)
                if steps < fuse:
                    break
            self.assertGreater(fuse, 10)

    def test_a_card_that_is_released_and_not_begun_again(self):
        _, card = self.asked()
        self.begin(card)
        self.stop(card, "Blue or red?")
        self.w.run(8)
        self.w.type("可以")
        self.w.run(9)
        self.assertEqual((card["status"], len(self.w.said())), ("ready", 2))
        self.w.run(5)
        self.assertEqual((card["status"], len(self.w.said())), ("archived", 3))
        self.assertIn(text.LEFT, self.w.said()[-1])
        self.calm()

    def test_an_end_without_words_behind_a_question(self):
        """What it had asked before is not taken for its result."""
        one, card = self.asked_and_answered()
        self.answer(one)
        self.end(card, "done", "completed")
        self.w.run(10)
        self.assertIn("它沒有寫結果。", self.w.said()[-1])
        self.assertNotIn("Blue or red?", self.w.said()[-1])
        self.calm()

    def test_the_agent_asks_while_the_chat_is_busy(self):
        """Hermes has no message of its own for this card behind the turn, so the one of Focus has to wait there."""
        _, card = self.asked()
        self.begin(card)
        turn = self.w.begin()
        self.stop(card, "Blue or red?")
        self.w.run(20)
        self.w.finish(turn)
        self.w.run(0.2)
        self.assertEqual(["Blue or red?" in s for s in self.w.said()], [False, True])
        self.calm()

    def test_a_card_that_came_to_nothing(self):
        """The user gets the matter once, with the words that no agent took it, and it is not given to an agent again."""
        def gone(card):
            del self.w.hermes.boards[HAND]["cards"][card["id"]]
        ends = dict(nobody=lambda card: self.w.at(300, lambda: self.w.hermes.event(card, "skipped_nonspawnable", assignee="default")), crashed=lambda card: self.end(card, "blocked", "gave_up"), late=lambda card: self.end(card, "blocked", "timed_out", "gave_up"),
                    unable=lambda card: self.stop(card, "No access", "capability"), later=lambda card: self.stop(card, "Try later", "transient"),
                    archived=lambda card: self.w.hermes("kanban", "--board", HAND, "archive", card["id"]), gone=gone)
        for how, stop in ends.items():
            with self.subTest(how), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default"
                _, card = self.asked(w)
                if how != "nobody":
                    self.begin(card)
                stop(card)
                start = w.now
                w.run(4)
                self.assertEqual(len(w.said()), how != "nobody")
                w.run(120)
                (minute, said), = w.heard()
                self.assertLess(minute, (start - NOW) / MIN + (12 if how == "nobody" else 3))
                for words in ("LAB-1 在等你決定", text.LEFT, "Which colour?"):
                    self.assertIn(words, said)
                self.assertEqual((len([c for c in self.given(w) if c["status"] != "archived"]), list(w.hermes.shown().values())), (0, ["blocked"]))
                self.assertIn("已照你的話寫回 LAB-1", w.type("可以"))
                self.calm(w)

    def test_the_user_answers_first(self):
        for begun in (False, True):
            with self.subTest(begun=begun), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default:quiet"
                one, card = self.asked(w)
                if begun:
                    self.begin(card)
                one["comments"].append(comment(w.now, "Blue", "member"))
                w.run(60)
                self.assertEqual((card["status"], w.said()), ("running" if begun else "archived", []))
                self.calm(w)

    def test_the_sixth_time_in_a_day_the_user_is_told(self):
        one = self.w.order()
        self.w.run(2)
        for n in range(6):
            one["runs"] += [run(self.w.now)] if n else []
            self.w.ask(one, f"[WAIT-HUMAN] Is version {'abcdef'[n]} all right?")
            self.w.run(8)
            self.assertEqual((len(self.given()), len(self.w.said())), (min(n + 1, 5), n // 5))
            if n < 5:
                self.begin(self.given()[-1])
                one["comments"].append(comment(self.w.now, "Not yet", "member"))
                self.end(self.given()[-1], "done", "completed", summary="Sent back.")
                self.w.run(3)
        self.assertIn("version f", self.w.said()[0])
        self.assertNotIn(text.LEFT, self.w.said()[0])
        self.calm()

    def test_an_issue_that_the_agent_opens(self):
        """It belongs to the chat behind the card, also when it is told there later on."""
        self.w.settings["stewards"] = "default:quiet"
        one, card = self.asked()
        self.begin(card)
        self.w.run(2)
        self.answer(one)
        new = self.w.multica.rows["i-LAB-7"] = issue("LAB-7", url="https://m.example/LAB-7", since=self.w.now, created=self.w.now, runs=[run(self.w.now)])
        self.w.run(2)
        self.end(card, "done", "completed", summary="Opened LAB-7 for the rest.")
        self.w.run(2)
        self.w.settings["stewards"] = ""
        self.w.ask(new, "[WAIT-HUMAN] Which size?")
        self.w.run(10)
        said, = self.w.said()
        self.assertIn("LAB-7 在等你決定", said)
        self.calm()

    def test_the_process_dies_while_a_card_is_opened(self):
        """At every step there is one card in the end, and the chat hears nothing."""
        steps = None
        for fuse in itertools.count(1):
            with self.subTest(fuse=fuse), self.world() as w:
                w.settings["stewards"] = "default:quiet"
                one = w.order()
                w.run(2)
                w.ask(one)
                w.run(4)
                w.armed, w.fuse = 1, fuse
                w.run(3)
                w.armed, steps = 0, len(w.steps)
                w.run(3)
                card, = self.given(w)
                self.assertEqual((w.said(), self.state(w)), ([], [("handed", None)]))
                self.calm(w)
            if steps < fuse:
                break
        self.assertGreater(fuse, 10)

    def test_a_question_that_was_told_before_leaves_the_board(self):
        """The setting is switched on later. The next question on the issue goes to the agent."""
        self.w.settings["stewards"] = ""
        one = self.w.order()
        self.w.run(2)
        self.w.ask(one)
        self.w.run(10)
        self.assertEqual((len(self.w.said()), len(self.w.hermes.shown())), (1, 1))
        self.w.settings["stewards"] = "default"
        one["comments"].append(comment(self.w.now, "[WAIT-HUMAN] Which size?"))
        self.w.run(8)
        card, = self.given()
        self.assertIn("Which size?", card["body"])
        self.assertEqual((len(self.w.said()), self.w.hermes.shown()), (1, {}))
        self.calm()

    def test_what_ends_while_focus_is_off_is_not_reported(self):
        for answered in (True, False):                                          # what still waits then is only listed
            with self.subTest(answered=answered), self.world() as w:
                self.w = w
                w.settings["stewards"] = "default"
                one, card = self.asked(w)
                self.begin(card)
                w.settings["active"] = False
                w.run(2)
                if answered:
                    self.answer(one)
                self.end(card, "done", "completed", summary="Ready.")
                w.run(5)
                w.settings["active"] = True
                w.run(30)
                self.assertEqual((w.said(), len(w.hermes.shown() or {})), ([], int(not answered)))
                self.assertEqual(self.state(w), [("closed", "moved on") if answered else ("listed", None)])
                self.calm(w)

    def test_the_same_question_is_true_again_after_its_card_is_over(self):
        one, card = self.asked()
        one["status"] = "cancelled"
        self.w.run(3)
        self.assertEqual(card["status"], "archived")
        one["status"] = "in_progress"
        self.w.run(10)
        self.assertEqual([c["status"] for c in self.given()], ["archived", "ready"])
        self.assertEqual((self.w.said(), self.state()), ([], [("handed", None)]))
        self.calm()


class WorkerTest(Case):
    def test_only_one_worker_per_folder(self):
        self.w.run(1)
        self.assertIsNone(worker.claim(self.w.focus.folder))
        self.w.kill()
        lock = worker.claim(self.w.focus.folder)
        self.assertIsNotNone(lock)
        os.close(lock)

    def test_two_copies_in_one_process_and_the_end_of_the_first(self):
        """Real threads: the plugin is loaded twice, for instance by a reload."""
        self.w.run(0.1)
        self.w.kill()
        first, second = self.w.copies["default"], core.Focus(self.w.copies["default"].ctx)
        second.multica = first.multica
        with patch.object(sys.modules["gateway.status"], "get_running_pid", lambda cleanup_stale=True: os.getpid()):
            first.start()
            second.start()
            self.assertTrue(first.worker.is_alive())
            self.assertIsNone(second.worker)
            first.unload()
            self.assertFalse(first.worker.is_alive())
            second.start()
            self.assertTrue(second.worker.is_alive())
            second.unload()
            self.assertFalse(second.worker.is_alive())

    def test_only_the_gateway_works(self):
        """The same plugin is loaded by every hermes command and by the workers of the board."""
        self.w.run(0.1)
        self.w.kill()
        self.w.focus.start()
        self.assertIsNone(self.w.focus.worker)

    def test_a_turn_that_outlives_the_removal(self):
        """The check of an answer takes up to half a minute. What it would write down then must not bring the folder back."""
        self.w.run(1)
        self.w.kill()
        shutil.rmtree(self.w.focus.folder)
        with patch.object(core, "__file__", str(self.w.root / "gone" / "core.py")):
            with self.assertRaises(RuntimeError), self.w.focus.ledger():
                pass
            self.assertFalse(self.w.focus.folder.exists())
        with self.w.focus.ledger():
            self.assertTrue(self.w.focus.folder.exists())

    def test_it_notes_when_it_began(self):
        self.w.run(1)
        self.assertEqual(self.w.known("begun"), NOW)

    def test_it_leaves_within_seconds_when_it_is_removed(self):
        def tombstone(w):
            (w.focus.folder / "stopping").touch()
        for sign in (tombstone, lambda w: setattr(core, "__file__", str(w.root / "gone" / "core.py"))):
            with self.world() as w, patch.object(core, "__file__", core.__file__):
                one = w.order()
                w.run(3)
                w.ask(one)
                start = w.now + 7
                w.at(7, lambda: sign(w))
                w.run(30)
                self.assertIsNone(w.thread)
                self.assertLess(w.now - start, 5)
                self.assertEqual(w.said(), [])
                lock = worker.claim(w.focus.folder)
                self.assertIsNotNone(lock)                                      # what uninstall waits for
                os.close(lock)
                self.calm(w)


if __name__ == "__main__":
    unittest.main()
