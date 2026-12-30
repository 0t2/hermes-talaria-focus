import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests
import argparse
import contextlib
import fcntl
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import types
import unittest
from unittest.mock import patch

from talaria_focus import board, chats, cli, core, ledger, text, worker
from talaria_focus.board import BOARD, Refused

NOW = 1_800_000_000
CHAT = {"profile": "default", "chat_id": "chat-a"}
PLUGIN = "talaria-focus"
TELLS = ("completed", "blocked", "gave_up", "crashed", "timed_out", "review_requested", "changes_requested", "block_loop_detected")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("hermes: error: " + message)


def commands():
    """The part of Hermes' own command line that Focus uses, with the same options and positions (hermes_cli/kanban_parser.py)."""
    def group(parser):
        return parser.add_subparsers(dest="verb", required=True, parser_class=Parser)

    def verb(parent, name, *places, flags=(), choices=None, need=(), **options):
        one = parent.add_parser(name)
        for place in places:
            one.add_argument(place.rstrip("*+?"), **({"nargs": place[-1]} if place[-1] in "*+?" else {}))
        for flag in flags:
            one.add_argument("--" + flag, action="store_true")
        for option in options.pop("values", ()):
            one.add_argument("--" + option, choices=(choices or {}).get(option), required=option in need)
    top = group(Parser(prog="hermes"))
    kanban = top.add_parser("kanban")
    kanban.add_argument("--board")
    kanban = group(kanban)
    boards = kanban.add_parser("boards").add_subparsers(dest="what", required=True, parser_class=Parser)
    verb(boards, "list", flags=("json", "all"))
    verb(boards, "create", "slug", values=("name", "description"))
    verb(boards, "rm", "slug", flags=("delete",))
    verb(kanban, "create", "title", flags=("json",), values=("body", "assignee", "initial-status", "idempotency-key", "created-by", "max-runtime", "max-retries"),
         choices={"initial-status": ("blocked", "running")})
    verb(kanban, "list", flags=("json", "archived"), values=("sort",), choices={"sort": ("created", "created-desc", "priority")})
    verb(kanban, "edit", "id", values=("title", "body"))
    verb(kanban, "complete", "ids+", values=("summary", "result"))
    verb(kanban, "block", "id", "reason*", values=("kind",), choices={"kind": ("capability", "dependency", "needs_input", "transient")})
    verb(kanban, "archive", "ids*")
    target = dict(need=("platform", "chat-id"))
    verb(kanban, "notify-subscribe", "id", values=("platform", "chat-id", "thread-id", "user-id", "chat-type", "notifier-profile", "delivery-mode"),
         choices={"chat-type": ("dm", "group", "channel", "thread"), "delivery-mode": ("notify", "notify+wake", "wake")}, **target)
    verb(kanban, "notify-list", "id?", flags=("json",))
    verb(kanban, "notify-unsubscribe", "id", values=("platform", "chat-id", "thread-id"), **target)
    plugins = group(top.add_parser("plugins"))
    verb(plugins, "list", flags=("user", "json"))
    for name in ("enable", "disable", "remove"):
        verb(plugins, name, "name")
    verb(group(top.add_parser("sessions")), "discard", "session", flags=("yes",))
    return top.choices


COMMANDS = commands()


class Hermes:
    """Boards, cards, subscriptions and installed plugins in memory. Commands and tools answer like the real ones.
    `wakes` is what the notifier would deliver to the chats."""

    def __init__(self, clock=lambda: NOW, root=None):
        self.clock, self.root = clock, root
        self.boards = {"default": dict(name="Default", archived=False, cards={}, subs=[])}
        self.installed = {"default": "enabled"}         # profile -> what `plugins list` says about Focus there
        self.asleep, self.gone = set(), set()           # profiles that Hermes does not deliver to yet; chats that do not exist
        self.calls, self.broken, self.mark, self.last = [], [], lambda what: None, 0

    # Commands

    def __call__(self, *args, profile="default", timeout=60):
        self.calls.append((args, profile))
        for part, reason in self.broken:
            if part in " ".join(("-p", profile, *args)):
                raise Refused(reason)
        assert all(isinstance(a, str) and "\0" not in a for a in args), args
        given = COMMANDS[args[0]].parse_args(list(args[1:]))
        self.mark("before " + " ".join(args[:4]))
        out = getattr(self, args[0])(given, profile)
        self.mark("after " + " ".join(args[:4]))
        return out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, indent=2) + "\n"

    def kanban(self, a, profile):
        if a.verb == "boards":
            return self.manage(a)
        here = self.at(a.board or "default")
        cards = here["cards"]
        if a.verb == "create":
            old = next((c for c in reversed(cards.values()) if a.idempotency_key and c["key"] == a.idempotency_key and c["status"] != "archived"), None)
            card = old or self.put(a.board or "default", a.title.strip(), a.body, "blocked" if a.initial_status == "blocked" else "ready",
                                   assignee=a.assignee, key=a.idempotency_key, by=a.created_by)
            if not old and card["status"] == "blocked":
                self.event(card, "blocked", reason="initial_status", status="blocked", actor=a.created_by)
            return self.row(card)
        if a.verb == "list":
            return [self.row(c) for c in reversed(cards.values()) if a.archived or c["status"] != "archived"]
        if a.verb == "notify-list":
            return [dict(s) for s in here["subs"] if a.id in (None, s["task_id"])]
        same = [s for s in here["subs"] if a.verb.startswith("notify") and (s["task_id"], s["platform"], s["chat_id"]) == (a.id, a.platform, a.chat_id)]
        if a.verb == "notify-unsubscribe":
            here["subs"] = [s for s in here["subs"] if s not in same]
            return "Unsubscribed" if same else self.refuse("(no such subscription)")
        if a.verb == "notify-subscribe":
            if a.id not in cards:
                self.refuse("no such task: " + a.id)
            if not same:
                here["subs"].append(dict(task_id=a.id, platform=a.platform, chat_id=a.chat_id, thread_id="", user_id=a.user_id, chat_type=a.chat_type or "dm",
                                         notifier_profile=a.notifier_profile or profile, delivery_mode=a.delivery_mode or "notify",
                                         last_event_id=cards[a.id]["events"][-1]["id"]))
            return "Subscribed"
        for one in [a.id] if a.verb in ("block", "edit") else a.ids:
            card = cards.get(one)
            if a.verb == "edit":
                if not card:
                    self.refuse(f"cannot edit {one} (unknown id, or --result used on a task that is not done)")
                card.update({k: v for k, v in dict(title=a.title, body=a.body).items() if v is not None})
                self.event(card, "edited", fields=[k for k in ("title", "body") if getattr(a, k) is not None])
            elif a.verb == "archive":
                if not card or card["status"] == "archived":
                    self.refuse("cannot archive " + one)
                card["status"] = "archived"
                for run in card["runs"]:                # a live worker is terminated
                    run["ended_at"] = run["ended_at"] or int(self.clock())
                self.event(card, "archived")
            elif a.verb == "complete":
                if not card or card["status"] not in ("running", "ready", "blocked", "review") or not (a.summary or a.result or "").strip():
                    self.refuse(f"cannot complete {one} (unknown id or terminal state)")
                card.update(status="done", block_kind=None)
                self.event(card, "completed", summary=a.summary)
            elif not card or not self.block(card, " ".join(a.reason).strip(), a.kind):
                self.refuse("cannot block " + one)
        return "ok"

    def manage(self, a):
        if a.what == "list":
            return [dict(slug=s, name=b["name"], archived=b["archived"]) for s, b in self.boards.items() if a.all or not b["archived"]]
        if a.what == "create":
            if a.slug not in self.boards:
                self.boards[a.slug] = dict(name=a.name, archived=False, cards={}, subs=[])
            return "Board created."
        if not self.boards.pop(a.slug, None):
            self.refuse("kanban boards rm: board does not exist")
        return "Board deleted."

    def plugins(self, a, profile):
        if a.verb == "list":
            return [dict(name=n, status=s) for n, s in (("something-else", "enabled"), (PLUGIN, self.installed.get(profile))) if s]
        if profile not in self.installed:
            self.refuse(f"Plugin '{a.name}' is not installed")
        if a.verb == "remove":
            shutil.rmtree(self.home(profile) / "plugins" / a.name)
            del self.installed[profile]
            return "removed"
        self.installed[profile] = {"enable": "enabled", "disable": "disabled"}[a.verb]
        return self.installed[profile]

    def sessions(self, a, profile):
        if (profile, a.session) in self.gone:
            self.refuse("Error: No session found matching " + a.session)
        self.asleep.discard(profile)
        return "Nothing to discard"

    def refuse(self, why):
        raise Refused(why)

    def home(self, profile):
        return self.root if profile == "default" else self.root / "profiles" / profile

    # Tools

    def tool(self, name, args):
        try:
            for part, reason in self.broken:
                if part == name:
                    raise Refused(reason)
            self.mark("before " + name)
            out = getattr(self, name)(self.at(args.get("board") or "default"), **{k: v for k, v in args.items() if k != "board"})
            self.mark("after " + name)
            return json.dumps(out)
        except Refused as e:
            return json.dumps(dict(error=str(e)))

    def kanban_list(self, here, status=None, limit=50):
        if not 1 <= limit <= 200:
            self.refuse("limit must be <= 200")
        rows = [c for c in here["cards"].values() if c["status"] == status or not status and c["status"] != "archived"]
        return dict(tasks=[dict(id=c["id"], title=c["title"], status=c["status"]) for c in rows[:limit]], truncated=len(rows) > limit)

    def kanban_show(self, here, task_id):
        card = here["cards"].get(task_id) or self.refuse(f"task {task_id} not found")
        return dict(task={k: card[k] for k in ("id", "title", "body", "status", "created_at", "result")}, runs=card["runs"][:], comments=card["comments"][:],
                    events=[{k: e[k] for k in ("kind", "payload", "created_at")} for e in card["events"][-50:]])

    def kanban_comment(self, here, task_id, body):
        self.comment(here["cards"].get(task_id) or self.refuse(f"task {task_id} not found"), body)
        return dict(ok=True)

    def kanban_unblock(self, here, task_id):
        card = here["cards"].get(task_id)
        if not card or card["status"] not in ("blocked", "scheduled"):
            self.refuse(f"could not unblock {task_id}")
        card["status"] = "ready"
        self.event(card, "unblocked")
        return dict(ok=True)

    # What others do on the boards

    def at(self, slug):
        here = self.boards.get(slug)
        if not here or here["archived"]:
            self.refuse(f"kanban board '{slug}' does not exist")
        return here

    def put(self, slug, title, body="", status="ready", **more):
        self.last += 1
        card = dict(id="t_%08x" % self.last, title=title, body=body, status=status, created_at=int(self.clock()), result=None, session_id=None, assignee=None,
                    key=None, by="user", block_kind=None, comments=[], runs=[], events=[]) | more
        self.at(slug)["cards"][card["id"]] = card
        self.event(card, "created")
        return card

    def event(self, card, what, /, **data):
        self.last += 1
        card["events"].append(dict(id=self.last, kind=what, payload=data or None, created_at=int(self.clock())))

    def comment(self, card, words, by="user"):
        card["comments"].append(dict(author=by, body=words, created_at=int(self.clock())))

    def block(self, card, reason, kind, tool=False):
        """block_task in hermes_cli/kanban_db.py, without dependencies. The command leaves the reason as a comment first, the tool of an agent does not."""
        if reason and not tool:
            self.comment(card, "BLOCKED: " + reason)
        if card["status"] == "blocked":
            if not kind or card["block_kind"]:
                return False
            card["block_kind"] = kind
            self.event(card, "blocked", kind=kind, reason=reason, classified_in_place=True)
            return True
        if card["status"] not in ("running", "ready"):
            return False
        again = bool(kind) and card["block_kind"] == kind
        card.update(status="triage" if again else "blocked", block_kind=kind)
        self.event(card, "block_loop_detected" if again else "blocked", kind=kind, reason=reason, recurrences=1 + again)
        return True

    def row(self, card):
        return {k: card[k] for k in ("id", "title", "body", "status", "assignee", "created_at", "session_id")}

    def shown(self, slug=BOARD):
        """What a person sees on a board: {title: status}, or None without that board. Not the cards that only the apps read."""
        here = self.boards.get(slug)
        return {c["title"]: c["status"] for c in here["cards"].values() if c["status"] != "archived" and c not in self.data()} if here else None

    def ours(self):
        """Every card about a matter that Focus ever made."""
        return [c for c in self.boards[BOARD]["cards"].values() if not (c["key"] or "").startswith("focus:recent:")]

    def data(self):
        """The cards that only the apps read, in the order of their pages."""
        found = [c for c in self.boards.get(BOARD, dict(cards={}))["cards"].values() if (c["key"] or "").startswith("focus:recent:") and c["status"] != "archived"]
        return sorted(found, key=lambda c: c["key"])

    def wakes(self):
        """One wake for all news of a card, for every subscription that wants it. What is handed out counts as delivered."""
        out = []
        for slug, here in self.boards.items():
            for sub in here["subs"]:
                card = here["cards"][sub["task_id"]]
                if "wake" not in sub["delivery_mode"] or sub["notifier_profile"] in self.asleep:
                    continue
                kinds = [e["kind"] for e in card["events"] if e["id"] > sub["last_event_id"] and e["kind"] in TELLS]
                sub["last_event_id"] = card["events"][-1]["id"]
                if kinds:
                    out.append((slug, card, kinds, dict(profile=sub["notifier_profile"], chat_id=sub["chat_id"])))
        return out


def constants(root):
    """hermes_constants, as far as the plugin uses it."""
    module = types.ModuleType("hermes_constants")
    module.get_default_hermes_root = lambda: Path(root)
    return {"hermes_constants": module}


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.now, self.chats = Path(folder.name).resolve(), NOW, {}
        self.hermes = Hermes(lambda: self.now, self.root)
        self.ledger = ledger.Ledger(self.root / "test.db")
        self.addCleanup(self.ledger.close)
        for one in (patch.object(board, "hermes", self.hermes), patch("time.time", lambda: self.now), patch("time.sleep", self.sleep),
                    patch.dict(sys.modules, constants(self.root))):
            one.start()
            self.addCleanup(one.stop)
        self.boards = self.fresh()

    def sleep(self, seconds):
        self.now += seconds

    def fresh(self):
        return board.Boards(self.hermes.tool, self.ledger, self.chats.get)

    def own(self, one):
        return self.hermes.boards[BOARD]["cards"][one]

    def states(self):
        return {one: row["status"] for one, row in self.boards.own_cards().items()}

    def asked(self, start):
        """The commands that begin like this, without the board."""
        lines = [args[3:] if args[1] == "--board" else args[1:] for args, _ in self.hermes.calls if args[0] == "kanban"]
        return [a for a in lines if a[:len(start)] == start]


class CommandTest(unittest.TestCase):
    """The real `hermes` starter, with the process replaced."""

    def start(self, *args, code=0, out="", err="", **more):
        seen = {}

        def run(argv, **given):
            seen.update(given, argv=argv)
            if code is None:
                raise subprocess.TimeoutExpired(argv, given["timeout"])
            return subprocess.CompletedProcess(argv, code, out, err)
        with patch.object(subprocess, "run", run):
            try:
                seen["said"] = board.hermes(*args, **more)
            except Refused as e:
                seen["refused"] = str(e)
        return seen

    def test_same_installation_and_the_profile_in_front(self):
        got = self.start("kanban", "boards", "list", "--json", out="[]")
        self.assertEqual(got["argv"], [sys.executable, "-m", "hermes_cli.main", "-p", "default", "kanban", "boards", "list", "--json"])
        self.assertEqual((got["said"], got["stdin"]), ("[]", subprocess.DEVNULL))
        self.assertEqual(self.start("plugins", "list", profile="lab")["argv"][3:], ["-p", "lab", "plugins", "list"])

    def test_every_word_is_one_argument_and_no_shell_sees_it(self):
        words = ["-rf", "--json", "\"quoted\" 'and' `more`", "one\ntwo\n\nthree", "$HOME; ls | cat", "字" * 100_000, ""]
        got = self.start("kanban", *words)
        self.assertEqual(got["argv"][6:], words)
        self.assertFalse(got.get("shell"))

    def test_the_marks_of_a_worker_or_a_chat_do_not_go_along(self):
        plain = {k: v for k, v in os.environ.items() if not k.startswith("HERMES_")}
        with patch.dict(os.environ, plain | {"HERMES_KANBAN_BOARD": "x", "HERMES_KANBAN_TASK": "x", "HERMES_SESSION_CHAT_ID": "x", "HERMES_DELEGATED_CHILD": "x", "HERMES_HOME": "/here"}, clear=True):
            env = self.start("kanban")["env"]
        self.assertEqual([k for k in env if k.startswith("HERMES_")], ["HERMES_HOME"])
        self.assertIn("PATH", env)

    def test_a_refusal_is_told_by_its_last_line(self):
        self.assertEqual(self.start("kanban", code=1, out="noise", err="Traceback\n  file\ncannot block t_1\n")["refused"], "cannot block t_1")
        self.assertEqual(self.start("kanban", code=1, out="only here\n")["refused"], "only here")
        self.assertEqual(self.start("kanban", code=3)["refused"], "exit 3")
        self.assertEqual(len(self.start("kanban", code=1, err="x" * 900)["refused"]), 200)

    def test_a_command_that_hangs(self):
        got = self.start("kanban", "--board", "b", "create", "private words", code=None, timeout=7)
        self.assertEqual((got["timeout"], got["refused"]), (7, "hermes kanban --board b create took too long"))

    def test_json_after_other_lines(self):
        self.assertEqual(board.rows('Note: something\n[{"slug": "a"}]\n'), [{"slug": "a"}])
        self.assertEqual(board.rows('{"id": "t_1", "tags": []}'), {"id": "t_1", "tags": []})
        self.assertEqual(board.rows("(no boards)"), [])


class OwnBoardTest(Case):
    def test_exact_command_lines_of_a_notice(self):
        one = self.boards.add("focus:ask:i1:c1", "LAB-1 在等你決定：Colour", "> Which colour?")
        self.boards.wake(one, CHAT, reason="LAB-1 在等你決定：Colour")
        kanban = ("kanban", "--board", BOARD)
        self.assertEqual([args for args, _ in self.hermes.calls], [
            ("kanban", "boards", "list", "--json"),
            ("kanban", "boards", "create", BOARD, "--name", "Focus 等你處理", "--description", "Talaria Focus"),
            (*kanban, "create", "LAB-1 在等你決定：Colour", "--body=> Which colour?", "--assignee", "你", "--initial-status", "blocked",
             "--idempotency-key", "focus:ask:i1:c1", "--created-by", BOARD, "--json"),
            (*kanban, "notify-subscribe", "--platform", "local", "--chat-id", "chat-a", "--chat-type", "dm", "--notifier-profile", "default",
             "--delivery-mode", "notify+wake", one),
            (*kanban, "block", one, "LAB-1 在等你決定：Colour", "--kind", "needs_input")])

    def test_exact_command_lines_of_a_card_for_an_agent(self):
        """It is ready to be worked on, on a board of its own, and no chat is subscribed to it."""
        chat, hand = dict(profile="work", chat_id="chat-b"), ("kanban", "--board", board.HAND)
        self.boards.everything(NOW)
        self.hermes.calls.clear()
        one = self.boards.hand("focus:hand:ask:i1:c1", "LAB-1 在等你決定：Colour", "> Which colour?", chat)
        self.assertEqual(self.boards.hand("focus:hand:ask:i1:c1", "Other", "words", chat), one)
        made = (*hand, "create", "LAB-1 在等你決定：Colour", "--body=> Which colour?", "--assignee", "work", "--idempotency-key", "focus:hand:ask:i1:c1",
                "--created-by", BOARD, "--max-runtime", "30m", "--max-retries", "1", "--json")
        self.assertEqual([args for args, _ in self.hermes.calls][:2], [
            ("kanban", "boards", "create", board.HAND, "--name", "Focus 交給代理", "--description", "Talaria Focus"), made])
        self.assertEqual((len(self.hermes.calls), self.hermes.boards[board.HAND]["subs"]), (3, []))
        self.boards.read(NOW)
        card = self.boards.cards[one]
        self.assertEqual((card["hand"], card["chat"], card["status"]), (True, chat, "ready"))
        self.boards.drop(one, board=board.HAND)
        self.boards.drop(one, board=board.HAND)
        self.assertEqual(self.hermes.boards[board.HAND]["cards"][one]["status"], "archived")

    def test_exact_command_lines_of_the_rest(self):
        one, two = self.boards.add("k1", "One", ""), self.boards.add("k2", "Two", "")
        self.hermes.calls.clear()
        self.boards.wake(one, dict(profile="lab", chat_id="chat-b", user_id="u-7"), finished="LAB-1 做完了：One")
        self.boards.finish(two, "Two")
        self.boards.drop(one, dict(profile="lab", chat_id="chat-b"))
        kanban = ("kanban", "--board", BOARD)
        self.assertEqual([args for args, _ in self.hermes.calls], [
            (*kanban, "notify-subscribe", "--platform", "local", "--chat-id", "chat-b", "--chat-type", "dm", "--notifier-profile", "lab",
             "--delivery-mode", "notify+wake", "--user-id", "u-7", one),
            (*kanban, "complete", one, "--summary=LAB-1 做完了：One"),
            (*kanban, "complete", two, "--summary=Two"),
            (*kanban, "notify-unsubscribe", "--platform", "local", "--chat-id", "chat-b", one),
            (*kanban, "archive", one)])

    def test_difficult_words_arrive_unchanged(self):
        for n, body in enumerate(("-1 度\n--json\n- a list", "--body", "-", "\"double\" 'single' `tick` $HOME \\n %s", "一\n\n二\n", "字" * 50_000, "--idempotency-key=x")):
            one = self.boards.add(f"k{n}", f"LAB-{n} 在等你決定：--done \"now\"", body)
            self.boards.wake(one, CHAT, reason=f"LAB-{n} 在等你決定：--kind 'x'")
            card = self.own(one)
            self.assertEqual((card["title"], card["body"]), (f"LAB-{n} 在等你決定：--done \"now\"", body))
            self.assertEqual(card["events"][-1]["payload"]["reason"], f"LAB-{n} 在等你決定：--kind 'x'")
            self.boards.wake(self.boards.add(f"done{n}", "Done", ""), CHAT, finished="-" + body)

    def test_very_long_titles_and_reasons_are_cut(self):
        one = self.boards.add("k", "LAB-1 " + "長" * 900, "")
        self.boards.wake(one, CHAT, reason="LAB-1 " + "長" * 900)
        two = self.boards.add("k2", "x", "")
        self.boards.finish(two, "字" * 9000)
        self.assertEqual(len(self.own(one)["title"]), 200)
        self.assertEqual(len(self.own(one)["events"][-1]["payload"]["reason"]), 500)
        self.assertEqual(len(self.own(two)["events"][-1]["payload"]["summary"]), 500)

    def test_a_new_card_wakes_nobody_and_a_wake_comes_once(self):
        one = self.boards.add("k", "One", "")
        self.assertEqual(self.hermes.wakes(), [])
        self.assertFalse(self.boards.rang(one))
        self.boards.wake(one, CHAT, reason="One")
        self.assertTrue(self.boards.rang(one))
        self.assertEqual([(slug, card["id"], kinds, chat) for slug, card, kinds, chat in self.hermes.wakes()], [(BOARD, one, ["blocked"], CHAT)])
        self.assertEqual(self.hermes.wakes(), [])
        self.boards.drop(one, CHAT)
        self.assertEqual(self.hermes.wakes(), [])

    def test_a_card_taken_away_before_the_chat_woke_stays_silent(self):
        one = self.boards.add("k", "One", "")
        self.boards.wake(one, CHAT, reason="One")
        self.boards.drop(one, CHAT)
        self.assertEqual((self.hermes.wakes(), self.hermes.shown()), ([], {}))

    def test_finished_work_wakes_once_too(self):
        one = self.boards.add("k", "One", "")
        self.boards.wake(one, CHAT, finished="One")
        self.assertTrue(self.boards.rang(one))
        self.assertEqual([kinds for _, _, kinds, _ in self.hermes.wakes()], [["completed"]])

    def test_the_same_key_gives_the_same_card(self):
        one = self.boards.add("k", "One", "")
        self.assertEqual(self.fresh().add("k", "One", ""), one)
        self.assertEqual(len(self.hermes.shown()), 1)

    def test_nobody_is_named_who_could_work_on_the_card(self):
        self.assertNotIn(self.own(self.boards.add("k", "One", ""))["assignee"], ("default", "lab", None, ""))

    def test_board_is_made_again_after_it_was_deleted(self):
        self.boards.add("k", "One", "")
        del self.hermes.boards[BOARD]
        self.assertEqual(self.states(), {})
        self.boards.add("k", "One", "")
        self.assertEqual(self.hermes.shown(), {"One": "blocked"})

    def test_own_board_that_cannot_be_read_is_not_a_deleted_board(self):
        """Otherwise a passing fault would throw away what is known about every card."""
        self.boards.add("k", "One", "")
        self.hermes.broken = [("kanban_list", "database is locked"), (f"--board {BOARD} list", "database is locked")]
        with self.assertRaises(Refused):
            self.states()

    def test_status_of_the_own_cards(self):
        one, two, three = (self.boards.add(k, k, "") for k in "abc")
        self.boards.finish(two, "b")
        self.boards.drop(three)
        self.assertEqual(self.states(), {one: "blocked", two: "done"})

    def test_own_board_with_more_cards_than_one_answer_holds(self):
        """The tool returns at most 200 cards of one status. The rest would count as taken off the board by the user."""
        ids = {self.boards.add(f"k{n}", f"LAB-{n}", "") for n in range(250)}
        self.assertEqual(set(self.states()), ids)

    def test_other_words_on_a_card_ring_nowhere(self):
        one = self.boards.add("k", "One", "Which colour?")
        self.boards.wake(one, CHAT, reason="One")
        self.hermes.wakes()
        self.boards.rewrite(one, "Two", "Which size?\n\n--no option")
        card = self.boards.own_cards()[one]
        self.assertEqual((card["title"], card["body"], self.hermes.wakes(), self.states()), ("Two", "Which size?\n\n--no option", [], {one: "blocked"}))

    def test_finishing_and_dropping_twice_is_quiet(self):
        """A crash may come right after the command, and the user may have been there first."""
        one, two = self.boards.add("a", "a", ""), self.boards.add("b", "b", "")
        for _ in range(2):
            self.boards.finish(one, "a")
        for _ in range(2):
            self.boards.drop(one, CHAT)
        self.boards.finish(one, "a")                                            # archived
        self.boards.finish("t_0000ffff", "a")                                   # never there
        self.boards.drop("t_0000ffff", CHAT)
        self.assertEqual(self.states(), {two: "blocked"})

    def test_a_real_refusal_is_not_quiet(self):
        one = self.boards.add("a", "a", "")
        self.hermes.broken = [(" complete ", "database is locked"), (" archive ", "database is locked")]
        for call in (lambda: self.boards.finish(one, "a"), lambda: self.boards.drop(one)):
            with self.assertRaises(Refused):
                call()

    def test_a_card_that_is_gone_neither_rang_nor_did_not(self):
        one = self.boards.add("a", "a", "")
        self.boards.drop(one)
        self.assertEqual((self.boards.rang(one), self.boards.rang("t_0000ffff")), (None, None))
        self.hermes.broken = [("kanban_show", "database is locked")]
        with self.assertRaises(Refused):
            self.boards.rang(one)

    def test_a_board_made_again_forgets_the_old_cards(self):
        card = self.boards.add("k", "One", "")
        self.ledger.save("items", key="k", card=card, state="sent")
        self.ledger.save("notices", id=1, card=card, old="t_1", state="sending")
        self.ledger.set("sign", "t_2")
        del self.hermes.boards[BOARD]
        self.now += board.AGAIN + 1
        self.boards.ensure()
        note = self.ledger.one("SELECT * FROM notices")
        self.assertEqual((self.ledger.one("SELECT card FROM items")["card"], note["card"], note["old"], self.ledger.get("sign")), (None, None, "t_1 " + card, None))

    def test_opening_a_chat(self):
        self.assertTrue(self.boards.open(CHAT))
        self.assertEqual(self.hermes.calls[-1], (("sessions", "discard", "chat-a"), "default"))        # never with --yes
        self.hermes.broken = [("discard", "Refusing to discard without confirmation on a non-interactive stdin; pass --yes.")]
        self.assertTrue(self.boards.open(CHAT))
        self.hermes.broken = [("discard", "Error: No session found matching")]
        self.assertFalse(self.boards.open(CHAT))


class ReadTest(Case):
    def order(self, title="Work", chat="chat-a", **more):
        """A card that a chat opened, with its subscription."""
        card = self.hermes.put("default", title, **more)
        self.hermes.kanban(COMMANDS["kanban"].parse_args(["notify-subscribe", "--platform", "local", "--chat-id", chat, "--notifier-profile", "default",
                                                         "--delivery-mode", "notify+wake", card["id"]]), "default")
        return card

    def test_what_is_known_of_a_card(self):
        card = self.order("Work", body="See LAB-1", status="running")
        card["runs"].append(dict(started_at=NOW - 60, ended_at=None, summary=None))
        self.hermes.block(card, "Which colour?", "needs_input")
        self.boards.read(NOW)
        got = self.boards.cards[card["id"]]
        self.assertEqual((got["board"], got["title"], got["body"], got["status"], got["result"]), ("default", "Work", "See LAB-1", "blocked", ""))
        self.assertEqual((got["chat"]["profile"], got["chat"]["chat_id"]), ("default", "chat-a"))
        self.assertEqual([c["text"] for c in got["comments"]], ["BLOCKED: Which colour?"])
        self.assertEqual(got["runs"], [dict(started=NOW - 60, ended=None, summary="")])
        self.assertEqual((got["events"][-1]["kind"], got["events"][-1]["data"]["kind"]), ("blocked", "needs_input"))

    def test_a_card_that_disappears(self):
        one, two = self.order("One"), self.order("Two")
        self.boards.read(NOW)
        del self.hermes.boards["default"]["cards"][one["id"]]
        self.hermes.boards["default"]["subs"].pop(0)
        self.assertIsNone(self.boards.show("default", one["id"]))
        self.boards.read(NOW + 60)
        self.assertEqual(set(self.boards.cards), {two["id"]})

    def test_a_card_that_disappears_between_the_list_and_the_look(self):
        one, two = self.order("One"), self.order("Two")
        look = self.hermes.kanban_show

        def gone(here, task_id):
            here["cards"].pop(one["id"], None)
            here["subs"] = [s for s in here["subs"] if s["task_id"] != one["id"]]
            return look(here, task_id)
        with patch.object(self.hermes, "kanban_show", gone):
            self.boards.read(NOW)
        self.assertEqual(set(self.boards.cards), {two["id"]})

    def test_a_card_that_was_finished_or_archived_since(self):
        one, two = self.order("One"), self.order("Two")
        self.boards.read(NOW)
        self.hermes("kanban", "complete", one["id"], "--summary=ready")
        self.hermes("kanban", "archive", two["id"])
        self.boards.read(NOW + 60)
        self.assertEqual({c["title"]: c["status"] for c in self.boards.cards.values()}, {"One": "done", "Two": "archived"})

    def test_an_archived_card_still_tells_the_chat_after_a_restart(self):
        """Somebody tidied the board while the issue that this card opened goes on."""
        card = self.order("One")
        self.boards.read(NOW)
        self.hermes("kanban", "archive", card["id"])
        again = self.fresh()
        again.read(NOW + 60)
        self.assertEqual((again.cards[card["id"]]["status"], again.cards[card["id"]]["chat"]["chat_id"]), ("archived", "chat-a"))

    def test_a_board_that_disappears(self):
        self.hermes.boards["shop"] = dict(name="Shop", archived=False, cards={}, subs=[])
        self.hermes.put("shop", "Shelf")
        kept = self.order("One")
        self.boards.read(NOW)
        self.assertEqual(len(self.boards.cards), 2)
        late = self.order("Two")
        for how in ("deleted", "archived"):
            with self.subTest(how):
                self.hermes.boards.pop("shop") if how == "deleted" else self.hermes.boards["shop"].update(archived=True)
                self.boards.read(NOW + 60)                                      # the others in the same pass, and no fault
                self.assertEqual(set(self.boards.cards), {kept["id"], late["id"]})
                self.hermes.boards["shop"] = dict(name="Shop", archived=False, cards={}, subs=[])
                self.hermes.put("shop", "Shelf")
                self.boards.read(NOW + 60 + board.AGAIN + 1)

    def test_a_board_that_cannot_be_read(self):
        self.hermes.boards["a-shop"] = dict(name="Shop", archived=False, cards={}, subs=[])
        shelf, first = self.hermes.put("a-shop", "Shelf"), self.order("One")
        self.boards.read(NOW)
        self.hermes.broken = [("--board a-shop", "file is not a database")]
        at = self.hermes.at
        self.hermes.at = lambda slug: self.hermes.refuse("file is not a database") if slug == "a-shop" else at(slug)
        late = self.order("Late")
        with self.assertRaises(Refused):
            self.boards.read(NOW + 60)
        self.assertEqual(set(self.boards.cards), {shelf["id"], first["id"], late["id"]})      # nothing is thrown away for a passing fault
        self.assertEqual(self.boards.cards[late["id"]]["chat"]["chat_id"], "chat-a")

    def test_a_card_that_cannot_be_read(self):
        one, two = self.order("One"), self.order("Two")
        show = self.hermes.kanban_show
        with patch.object(self.hermes, "kanban_show", lambda here, task_id: self.hermes.refuse("odd card") if task_id == one["id"] else show(here, task_id)):
            with self.assertRaises(Refused):
                self.boards.read(NOW)
        self.assertEqual(set(self.boards.cards), {two["id"]})

    def test_the_own_board_and_archived_boards_are_not_work(self):
        self.boards.add("k", "Notice", "")
        self.hermes.boards["old"] = dict(name="Old", archived=True, cards={}, subs=[])
        self.boards.read(NOW)
        self.assertEqual((self.boards.lists, self.boards.cards), (["default"], {}))

    def test_a_new_card_finds_its_chat_in_the_same_pass(self):
        self.boards.read(NOW)
        late = self.order("Late")
        self.boards.read(NOW + 60)
        self.assertEqual(self.boards.cards[late["id"]]["chat"]["chat_id"], "chat-a")

    def test_the_chat_stays_known_after_hermes_dropped_the_subscription(self):
        card = self.order("One")
        self.boards.read(NOW)
        self.hermes.boards["default"]["subs"].clear()
        again = self.fresh()
        again.read(NOW + 60)
        self.assertEqual(again.cards[card["id"]]["chat"]["chat_id"], "chat-a")

    def test_without_a_subscription_the_session_tells_the_chat(self):
        card, odd = self.hermes.put("default", "One", session_id="s-1"), self.hermes.put("default", "Two", session_id="s-2")
        self.chats["s-1"] = CHAT
        self.boards.read(NOW)
        self.assertEqual((self.boards.cards[card["id"]]["chat"], self.boards.cards[odd["id"]]["chat"]), (CHAT, None))

    def shared(self, session):
        """A card behind one of another chat: Hermes copies that chat's subscription first and adds the one of the chat that opened it."""
        card = self.order("Late", chat="chat-a")
        card["session_id"] = session
        self.hermes.kanban(COMMANDS["kanban"].parse_args(["notify-subscribe", "--platform", "local", "--chat-id", "chat-b", "--notifier-profile", "default",
                                                          "--delivery-mode", "notify+wake", card["id"]]), "default")
        return card["id"]

    def test_of_several_chats_the_one_that_opened_the_card_counts(self):
        self.chats["s-b"] = dict(profile="default", chat_id="chat-b")
        one = self.shared("s-b")
        self.boards.read(NOW)
        self.assertEqual(self.boards.cards[one]["chat"]["chat_id"], "chat-b")

    def test_of_several_chats_the_first_counts_when_nobody_knows_who_opened_the_card(self):
        self.chats["s-c"] = dict(profile="default", chat_id="chat-c")
        lost, other = self.shared("s-gone"), self.shared("s-c")
        self.boards.read(NOW)
        self.assertEqual([self.boards.cards[one]["chat"]["chat_id"] for one in (lost, other)], ["chat-a", "chat-a"])

    def test_a_subscription_that_wakes_nobody_is_no_chat(self):
        card = self.order("One")
        self.hermes.boards["default"]["subs"][0]["delivery_mode"] = "notify"
        self.boards.read(NOW)
        self.assertIsNone(self.boards.cards[card["id"]]["chat"])

    def test_planned_time_counts_only_while_it_waits(self):
        card = self.order("One", status="scheduled")
        self.hermes.event(card, "scheduled", scheduled_until=NOW + 9000, reason="Shop opens")
        self.boards.read(NOW)
        self.assertEqual(self.boards.cards[card["id"]]["until"], NOW + 9000)
        card["status"] = "ready"
        self.boards.read(NOW + 60)
        self.assertIsNone(self.boards.cards[card["id"]]["until"])


class Context:
    """What Hermes gives a plugin, as far as the commands use it."""

    def __init__(self, hermes, profile="default"):
        self.profile_name, self.settings, self.dispatch_tool = profile, {}, hermes.tool
        self.state = types.SimpleNamespace(data_dir=hermes.home(profile) / "plugin-data" / "agent-plugin-talaria-focus-1")

    def get_config(self, key, default=None):
        return self.settings.get(key, default)

    def set_config(self, key, value):
        self.settings[key] = value


class CliCase(Case):
    def setUp(self):
        super().setUp()
        self.focus = core.Focus(Context(self.hermes))
        self.focus.multica = lambda: types.SimpleNamespace(ready=lambda: self.signed_in)
        self.signed_in = True

    def run_cli(self, *words):
        """(exit code, what was printed, complaints)"""
        parser = argparse.ArgumentParser()
        cli.arguments(parser)
        out, err, files, start = io.StringIO(), io.StringIO(), [], os.open

        def opened(*args, **more):
            file = start(*args, **more)
            files.extend([file] if str(args[0]).endswith("worker.lock") else [])
            return file
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), patch.object(os, "open", opened):
                code = cli.run(self.focus, parser.parse_args(words))
        finally:                                        # each command is a process of its own, and its lock ends with it
            for file in files:
                with contextlib.suppress(OSError):
                    os.close(file)
        return code, out.getvalue(), err.getvalue()

    def remember(self, **meta):
        with self.focus.ledger() as led:
            for key, value in meta.items():
                led.set(key, value)


class StatusTest(CliCase):
    def test_before_the_first_pass(self):
        code, said, _ = self.run_cli()
        self.assertEqual(code, 0)
        for words in ("沒有在跑", "還沒有", "還沒讀過", "自動接續：開", "0 件"):
            self.assertIn(words, said)

    def hold(self):
        """The worker of a running gateway has the lock."""
        lock = worker.claim(self.focus.folder)
        self.addCleanup(os.close, lock)

    def test_running(self):
        self.hold()
        self.remember(**{"pass": NOW - 30, "read": NOW - 30})
        with self.focus.ledger() as led:
            for n, (kind, state) in enumerate((("ask", "sent"), ("look", "listed"), ("stopped", "told"), ("ask", "new"), ("done", "sent"), ("ask", "closed"), ("stopped", "restarted"))):
                led.save("items", key=f"k{n}", ref=f"i{n}", kind=kind, state=state, since=NOW)
        _, said, _ = self.run_cli("status")
        self.assertIn("執行中", said)
        self.assertIn("Multica ：讀得到", said)
        self.assertIn("等你處理：3 件（看板「Focus 等你處理」）", said)
        self.assertNotIn("上次錯誤", said)

    def test_worker_stopped_and_multica_unread(self):
        self.remember(**{"pass": NOW - 200, "read": NOW - 900, "error": dict(at=NOW, what="Refused: cannot archive t_1")})
        _, said, _ = self.run_cli("status")
        self.assertIn("沒有在跑。剛裝好的話等一分鐘再試，不然請確認 hermes gateway 已啟動", said)
        self.assertIn("Multica ：上次讀到 " + text.clock(NOW - 900, NOW) + "\n", said)          # nobody has tried since, so nothing is wrong there
        self.assertIn("上次錯誤：Refused: cannot archive t_1", said)

    def test_multica_cannot_be_read(self):
        self.hold()
        self.remember(**{"pass": NOW - 20, "read": NOW - 900})
        self.assertIn(f"Multica ：讀不到，停在 {text.clock(NOW - 900, NOW)}（連不上，或登入過期了）", self.run_cli("status")[1])

    def test_the_first_pass_after_a_pause(self):
        """Nobody has tried to read yet, so nothing is wrong there. Some minutes later there is."""
        self.hold()
        for begun, said in ((NOW - 20, "上次讀到"), (NOW - 200, "讀不到，停在")):
            self.remember(begun=begun, **{"pass": NOW - 28800, "read": NOW - 28800})
            self.assertIn(f"Multica ：{said} {text.clock(NOW - 28800, NOW)}", self.run_cli("status")[1])

    def test_a_long_first_pass_counts_as_running(self):
        self.hold()
        self.assertIn("執行中", self.run_cli("status")[1])

    def test_a_removal_that_was_broken_off(self):
        """The mark keeps every copy silent, also after somebody has switched the plugin on again."""
        self.remember(**{"pass": NOW - 200, "read": NOW - 200})
        (self.focus.folder / "stopping").touch()
        _, said, _ = self.run_cli("status")
        self.assertIn("移除到一半", said)
        self.assertIn(cli.AGAIN.format("default"), said)
        self.assertNotIn("gateway", said)
        self.hold()                                                             # nobody would send a test notice either
        code, said, _ = self.run_cli("test")
        self.assertEqual((code, "移除到一半" in said, "gateway" in said), (1, True, False))
        self.focus = core.Focus(Context(self.hermes, "lab"))                    # default may have been switched off already
        self.focus.multica = lambda: types.SimpleNamespace(ready=lambda: True)
        self.assertIn(cli.AGAIN.format("lab"), self.run_cli("status")[1])

    def test_a_mark_that_was_left_behind(self):
        """The window was closed in the last second of a removal, and later the plugin was installed again."""
        mark = self.focus.folder / "stopping"
        self.focus.folder.mkdir(parents=True, exist_ok=True)
        mark.touch()
        self.assertTrue(self.focus.stopped())
        os.utime(mark, (1, 1))
        self.assertFalse(self.focus.stopped())
        self.assertNotIn("移除到一半", self.run_cli("status")[1])

    def test_an_old_mark_goes_when_the_work_begins(self):
        """The other profile may still have an older copy, and that one would go by the mark."""
        mark = self.focus.folder / "stopping"
        self.focus.folder.mkdir(parents=True, exist_ok=True)
        mark.touch()
        gateway = {"gateway": types.ModuleType("gateway"), "gateway.status": types.SimpleNamespace(get_running_pid=lambda **_: os.getpid())}
        with patch.dict(sys.modules, gateway), patch("talaria_focus.worker.Worker.start"):
            self.focus.start()
            self.assertTrue(mark.exists())                                      # a removal is going on
            os.utime(mark, (1, 1))
            self.focus.start()
        self.assertFalse(mark.exists())
        os.close(self.focus.worker.lock)

    def test_an_empty_or_missing_database(self):
        for empty in (False, True):
            shutil.rmtree(self.focus.folder, ignore_errors=True)
            if empty:
                self.focus.folder.mkdir(parents=True)
                (self.focus.folder / "focus.db").touch()
            code, said, _ = self.run_cli("status")
            self.assertEqual((code, "還沒讀過" in said, "沒有在跑" in said), (0, True, True))

    def test_the_settings_belong_to_the_default_profile(self):
        self.remember(settings=dict(auto_restart=False))
        self.focus = core.Focus(Context(self.hermes, "lab"))
        self.focus.multica = lambda: types.SimpleNamespace(ready=lambda: True)
        self.assertIn("自動接續：關", self.run_cli("status")[1])
        code, said, err = self.run_cli("restart", "on")
        self.assertEqual((code, said, self.focus.ctx.settings), (1, "", {}))
        self.assertEqual(err.count("\n"), 1)
        self.assertIn("hermes -p default talaria-focus restart on", err)

    def test_the_switch(self):
        self.hold()
        code, said, _ = self.run_cli("off")
        self.assertEqual((code, self.focus.ctx.settings), (0, dict(active=False)))
        self.assertIn("已關閉", said)
        said = self.run_cli("status")[1]
        self.assertIn("狀態　　：關著", said)
        self.assertIn("hermes -p default talaria-focus on", said)
        code, said, _ = self.run_cli("test")                                    # nobody would send it
        self.assertEqual((code, "talaria-focus on" in said), (1, True))
        self.assertIn("已打開", self.run_cli("on")[1])
        self.assertIs(self.focus.ctx.settings["active"], True)
        self.assertIn("執行中", self.run_cli("status")[1])

    def test_the_switch_belongs_to_the_default_profile(self):
        self.focus = core.Focus(Context(self.hermes, "lab"))
        self.focus.multica = lambda: types.SimpleNamespace(ready=lambda: True)
        code, said, err = self.run_cli("off")
        self.assertEqual((code, said, self.focus.ctx.settings), (1, "", {}))
        self.assertIn("hermes -p default talaria-focus off", err)

    def test_the_manifest_names_the_switches(self):
        """Hermes and its clients show these. A name or a default that differs from the code would make a dead switch."""
        words = (Path(core.__file__).parent / "plugin.yaml").read_text(encoding="utf-8")
        found = re.findall(r"(?m)^  (\w+):\n    type: bool\n    default: true\n    label: \S+\n    description: \S", words.partition("config_schema:\n")[2])
        self.assertEqual(found, ["active", "auto_restart"])
        for name in found:
            self.assertIn(f'"{name}", True', "".join((Path(core.__file__).parent / f).read_text(encoding="utf-8") for f in ("core.py",)))

    def test_without_a_sign_in(self):
        self.signed_in = False
        self.assertIn("這台機器沒有登入 multica", self.run_cli("status")[1])

    def test_restart_switch(self):
        self.assertIn("已關閉", self.run_cli("restart", "off")[1])
        self.assertIs(self.focus.ctx.settings["auto_restart"], False)
        self.assertIn("自動接續：關", self.run_cli("status")[1])
        self.assertIn("已開啟", self.run_cli("restart", "on")[1])
        self.assertIs(self.focus.ctx.settings["auto_restart"], True)

    def test_who_gets_matters_first(self):
        """One setting for every profile, with a mark for those that do not report what they have finished."""
        (self.root / "profiles/work").mkdir(parents=True)
        self.assertIn("先交給代理：沒有\n", self.run_cli("status")[1])
        self.assertEqual(self.run_cli("hand")[1], "default：關\nwork：關\n")
        said = self.run_cli("hand", "work", "on")[1]                            # saved, although Focus is not there yet
        self.assertIn("處理完會回報", said)
        self.assertIn("注意：work 沒有啟用 Focus", said)
        self.hermes.installed["work"] = "enabled"
        for how in ("on", "quiet", "on"):
            self.assertNotIn("注意", self.run_cli("hand", "work", how)[1])
        self.assertEqual(self.focus.ctx.settings["stewards"], "work")
        self.assertIn("處理完不回報", self.run_cli("hand", "default", "quiet")[1])
        self.assertEqual(self.focus.ctx.settings["stewards"], "work, default:quiet")
        self.assertEqual(self.run_cli("hand")[1], "default：開，處理完不回報\nwork：開，處理完會回報\n")
        with self.focus.ledger() as led:
            led.save("items", key="k", ref="i", kind="ask", state="handed", since=NOW)
        said = self.run_cli("status")[1]
        self.assertIn("先交給代理：work（處理完會回報）、default（處理完不回報），處理中 1 件", said)
        self.assertIn("等你處理：0 件", said)
        self.run_cli("hand", "work", "quiet")
        self.assertIn("會直接告訴你", self.run_cli("hand", "default", "off")[1])
        self.assertEqual(self.focus.ctx.settings["stewards"], "work:quiet")
        code, _, err = self.run_cli("hand", "nobody", "on")
        self.assertEqual((code, "nobody" in err, self.focus.ctx.settings["stewards"]), (1, True, "work:quiet"))

    def test_the_words_of_that_setting(self):
        for said, meant in (("", {}), (None, {}), (" work ,, ops:quiet", dict(work=True, ops=False)), ("work： Quiet，ops", dict(work=False, ops=True))):
            self.focus.ctx.settings["stewards"] = said
            self.assertEqual(self.focus.stewards(), meant)
        self.remember(settings=dict(stewards="work:quiet"))
        self.focus = core.Focus(Context(self.hermes, "work"))
        self.assertEqual(self.focus.stewards(), dict(work=False))
        (self.root / "profiles/work").mkdir(parents=True)
        code, _, err = self.run_cli("hand", "work", "on")
        self.assertEqual((code, self.focus.ctx.settings), (1, {}))
        self.assertIn("hermes -p default talaria-focus hand work on", err)

    def test_test_notice_needs_a_chat(self):
        self.hold()
        code, said, _ = self.run_cli("test")
        self.assertEqual(code, 1)
        self.assertIn("請先在任一對話說一句話", said)
        self.remember(recent=CHAT)
        for rows, name in ((None, "default"), ([], "gone")):                    # the chat was deleted, or its profile
            self.remember(recent=dict(CHAT, profile=name))
            with patch.object(chats, "rows", lambda *_: rows):
                code, said, _ = self.run_cli("test")
            self.assertEqual((code, "請先在任一對話說一句話" in said), (1, True))
        self.remember(recent=CHAT)
        with patch.object(chats, "rows", lambda *_: []):
            code, said, _ = self.run_cli("test")
        self.assertEqual(code, 0)
        self.assertIn("兩分鐘內", said)
        with self.focus.ledger() as led:
            self.assertEqual(led.get("test"), NOW)

    def test_test_notice_without_a_worker(self):
        """Nobody would send it, and hours later nobody would know why it comes."""
        self.remember(recent=CHAT)
        code, said, _ = self.run_cli("test")
        self.assertEqual(code, 1)
        self.assertIn("沒有在跑", said)
        with self.focus.ledger() as led:
            self.assertIsNone(led.get("test"))


class UninstallTest(CliCase):
    def setUp(self):
        super().setUp()
        self.hermes.installed = {}
        for profile in ("default", "lab"):
            self.install(profile)
        (self.root / "profiles/plain/plugins").mkdir(parents=True)              # a profile that never had it
        self.boards.wake(self.boards.add("k1", "LAB-1", ""), CHAT, reason="LAB-1")
        self.boards.wake(self.boards.add("k2", "LAB-2", ""), dict(profile="lab", chat_id="chat-b"), reason="LAB-2")
        self.work = self.hermes.put("default", "The user's own card")
        self.remember(recent=CHAT)
        self.hermes.calls.clear()

    def install(self, profile):
        home = self.hermes.home(profile)
        (home / "plugins" / PLUGIN).mkdir(parents=True)
        (home / "plugins" / PLUGIN / "plugin.yaml").write_text("name: talaria-focus")
        (home / "cache/plugin-update-locks").mkdir(parents=True)
        (home / "cache/plugin-update-locks" / (PLUGIN + ".lock")).touch()
        (home / "plugin-data/agent-plugin-talaria-focus-1").mkdir(parents=True)
        self.hermes.installed[profile] = "enabled"

    def left(self):
        """Files of Focus anywhere under the Hermes folder."""
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*talaria-focus*"))

    def steps(self):
        return [(args[:2] if args[0] == "plugins" else args[3:4] if args[1] == "--board" else args[1:3], profile) for args, profile in self.hermes.calls]

    def test_nothing_is_left_and_the_users_own_things_stay(self):
        code, said, err = self.run_cli("uninstall")
        self.assertEqual((code, err, self.left(), self.hermes.installed), (0, "", [], {}))
        self.assertEqual(self.hermes.shown("default"), {"The user's own card": "ready"})
        self.assertNotIn(BOARD, self.hermes.boards)
        self.assertEqual(self.hermes.wakes(), [])
        for words in ("已移除：default、lab 的外掛", "Multica 的留言會留著"):
            self.assertIn(words, said)

    def test_the_board_for_agents_goes_too(self):
        self.boards.everything(NOW)
        self.boards.hand("k", "LAB-1", "", CHAT)
        self.assertEqual(self.run_cli("uninstall")[0], 0)
        self.assertEqual(set(self.hermes.boards), {"default"})

    def test_order_of_the_steps(self):
        """Switched off everywhere before anything is taken away, and only then removed."""
        self.run_cli("uninstall")
        self.assertEqual(self.steps(), [
            (("plugins", "disable"), "default"), (("plugins", "disable"), "lab"), (("boards", "list"), "default"), (("notify-list",), "default"),
            (("notify-unsubscribe",), "default"), (("notify-unsubscribe",), "default"), (("boards", "rm"), "default"),
            (("plugins", "remove"), "lab"), (("plugins", "remove"), "default")])
        self.assertEqual(self.hermes.calls[6][0], ("kanban", "boards", "rm", BOARD, "--delete"))

    def test_running_copies_step_aside_before_the_first_command(self):
        seen = []
        self.hermes.mark = lambda what: seen.append(self.focus.stopped())
        self.run_cli("uninstall")
        self.assertTrue(seen and all(seen))

    def test_a_profile_without_the_plugin_is_left_alone(self):
        shutil.rmtree(self.root / "profiles/lab/plugins" / PLUGIN)
        del self.hermes.installed["lab"]
        code, said, _ = self.run_cli("uninstall")
        self.assertEqual((code, {profile for _, profile in self.hermes.calls}), (0, {"default"}))
        self.assertIn("已移除：default 的外掛", said)

    def test_only_another_profile_has_it(self):
        shutil.rmtree(self.root / "plugins" / PLUGIN)
        del self.hermes.installed["default"]
        self.assertEqual(self.run_cli("uninstall")[0], 0)
        self.assertEqual([p for args, p in self.hermes.calls if args[0] == "plugins"], ["lab", "lab"])

    def test_before_there_was_a_board(self):
        del self.hermes.boards[BOARD]
        self.assertEqual((self.run_cli("uninstall")[0], self.left()), (0, []))
        self.assertNotIn(("boards", "rm"), [what for what, _ in self.steps()])

    def test_twice(self):
        self.run_cli("uninstall")
        code, _, err = self.run_cli("uninstall")
        self.assertEqual((code, err, self.left()), (0, "", []))

    def hold(self):
        """The worker of a running gateway: an open file with the lock. Closing it is the end of that worker."""
        worker = open(self.focus.folder / "worker.lock", "w")
        self.addCleanup(worker.close)
        fcntl.flock(worker, fcntl.LOCK_EX)
        return worker

    def test_it_waits_for_the_worker(self):
        worker = self.hold()

        def later(seconds):
            self.now += seconds
            if self.now >= NOW + 20:
                worker.close()
        with patch("time.sleep", later):
            self.assertEqual((self.run_cli("uninstall")[0], self.left()), (0, []))
        self.assertLess(self.now, NOW + 25)

    def test_a_worker_that_does_not_stop(self):
        """Nothing is taken away under a running worker, and the message leads out of it."""
        worker = self.hold()
        code, said, err = self.run_cli("uninstall")
        self.assertEqual((code, "已移除" in said), (1, False))
        self.assertLessEqual(self.now - NOW, 90)
        self.assertIn("hermes gateway restart", err)
        self.assertIn(BOARD, self.hermes.boards)
        self.assertEqual(set(self.hermes.installed), {"default", "lab"})
        # The way it says: restart the gateway, enable, uninstall again.
        worker.close()
        line = err.strip().splitlines()[-1]
        self.assertEqual(line, f"hermes -p default plugins enable {PLUGIN} && hermes -p default {PLUGIN} uninstall")
        self.assertEqual(said.splitlines()[1:], [line])                         # it also stood there from the start, for a removal that is broken off
        self.hermes("plugins", "enable", PLUGIN, profile="default")
        self.assertEqual((self.run_cli("uninstall")[0], self.left(), self.hermes.installed), (0, [], {}))
        self.assertNotIn(BOARD, self.hermes.boards)

    def broken_off(self, part):
        """Uninstall breaks at one command, and is run again."""
        self.hermes.broken = [(part, "no answer")]
        code, said, err = self.run_cli("uninstall")
        self.assertEqual((code, "已移除" in said), (1, False))
        self.assertIn("no answer", err)
        self.assertIn(f"plugins enable {PLUGIN} && hermes -p {next(iter(self.hermes.installed))} {PLUGIN} uninstall", err)   # where the command still exists
        self.hermes.broken = []
        self.assertEqual(self.run_cli("uninstall")[0], 0)

    def test_again_after_it_broke_off(self):
        self.broken_off("boards rm")
        self.assertEqual((self.left(), self.hermes.installed, BOARD in self.hermes.boards), ([], {}, False))

    def test_the_last_command_takes_too_long(self):
        """The files are gone by then, and with them the command that could finish the rest."""
        real = self.hermes.plugins

        def slow(a, profile):
            out = real(a, profile)
            if a.verb == "remove" and not self.hermes.installed:
                raise Refused("hermes plugins remove talaria-focus took too long")
            return out
        with patch.object(self.hermes, "plugins", slow):
            code, said, err = self.run_cli("uninstall")
        self.assertEqual((code, err, self.left()), (0, "", []))
        self.assertIn("已移除", said)

    def test_the_ledger_goes_before_the_last_copy(self):
        seen = {}
        self.hermes.mark = lambda what: seen.update({str(what): sorted(p.name for p in self.focus.folder.glob("*"))})
        self.run_cli("uninstall")
        last = [names for what, names in seen.items() if "remove" in what][-1]
        self.assertEqual([n for n in last if n.startswith("focus.db")], [])
        self.assertIn("stopping", last)

    def test_again_after_it_broke_off_between_two_profiles(self):
        """The first profile no longer has the plugin then, but still a lock file."""
        self.broken_off("-p lab plugins remove")
        self.assertEqual((self.hermes.installed, BOARD in self.hermes.boards), ({}, False))
        self.assertEqual(self.left(), [])


if __name__ == "__main__":
    unittest.main()
