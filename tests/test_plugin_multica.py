import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests
import json
import tempfile
import time
import unittest
from unittest.mock import patch

from talaria_focus import rules
from talaria_focus.multica import DAY, Down, Missing, Multica, stamp

NOW = 1_800_000_000

# Answers like the real command line, from state.json, and writes each call to calls.log.
FAKE = '''#!%s -IS
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
args = sys.argv[1:]
profile = args[1] if args[0] == "--profile" else ""
if profile:
    args = args[2:]
with open(here + "/state.json") as f:
    state = json.load(f)
line = " ".join(args)
with open(here + "/calls.log", "a") as f:
    f.write(json.dumps([line, profile, sorted(os.environ), os.getcwd()]) + "\\n")

def opt(name, default=""):
    return args[args.index(name) + 1] if name in args else default

def end(code, message, status=None, body="", before=""):
    print(before + message, file=sys.stderr)
    print("[debug] something: " + body, file=sys.stderr)
    if status:
        print("[debug] http: GET /api/x status=%%d body=%%s" %% (status, body), file=sys.stderr)
    sys.exit(code)

def missing():
    end(4, "The requested resource was not found.", 404)

def out(value):
    print(json.dumps(value))
    sys.exit(0)

for rule in state["fail"]:
    if rule["on"] in line:
        end(rule["code"], rule.get("say", "Could not reach the Multica server"), rule.get("status"), "private words status=200", rule.get("before", ""))

issues = {i["id"]: i for i in state["issues"]}
if args[:2] == ["issue", "list"]:
    rows = [i for i in state["issues"] if i["id"] not in state["hidden"]]
    if "--status" in args:
        rows = [i for i in rows if i["status"] in opt("--status").split(",")]
    if "--updated-since" in args:
        rows = [i for i in rows if opt("--updated-since") <= i["updated_at"] < opt("--updated-until")]
    limit, offset = int(opt("--limit", "50")), int(opt("--offset", "0"))
    if limit > 100:
        end(1, "--limit must be between 1 and 100")
    page = [{k: i[k] for k in opt("--fields").split(",") if k in i} for i in rows[offset:offset + limit]]
    out({"issues": page or None, "total": len(rows), "limit": limit, "offset": offset, "has_more": offset + len(page) < len(rows)})
if args[:3] == ["issue", "comment", "add"]:
    text, key = sys.stdin.read(), opt("--idempotency-key")
    old = state["posted"].get(key)
    if args[3] not in issues:
        missing()
    if not old:
        old = state["posted"][key] = {"id": "new-%%d" %% len(state["posted"]), "content": text, "parent_id": opt("--parent") or None}
        with open(here + "/state.json", "w") as f:
            json.dump(state, f)
        print("Comment added to issue X.", file=sys.stderr)
    else:
        print("Comment was already posted to issue X by an earlier attempt; not posted again.", file=sys.stderr)
    if state["slow"]:
        time.sleep(state["slow"])
    out(old)
if args[0] == "issue":
    what = args[1]
    id = args[3] if what == "wakeup" else args[2]
    if id not in issues:
        missing()
    if what == "get":
        out(issues[id])
    if what == "children":
        below = [i for i in state["issues"] if i["parent_issue_id"] == id]
        out({"total": len(below), "stages": [{"stage": 1, "issues": below[:1]}] if below else [], "unstaged": below[1:]})
    out(state[what].get(id))
if args[:2] == ["config", "show"]:
    print("Config file: x\\nserver_url:     https://api.example\\napp_url:        " + state["app_url"])
    sys.exit(0)
out(state[args[0] + " " + args[1]])
''' % sys.executable


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.program = self.home / "multica"
        self.program.write_text(FAKE)
        self.program.chmod(0o755)
        self.state = {
            "issues": [], "timeline": {}, "runs": {}, "wakeup": {}, "fail": [], "hidden": [], "posted": {}, "slow": 0, "app_url": "https://app.example/",
            "user profile": {"id": "u1", "name": "Ann", "email": "ann@example.org"}, "workspace get": {"id": "w1", "slug": "team"},
            "issue-status list": [{"key": k, "category": k} for k in ("backlog", "todo", "in_progress", "in_review", "blocked", "done", "cancelled")]
            + [{"key": "spec_review", "category": "in_progress"}, {"key": "shipped", "category": "done"}, {"key": "parked_2", "category": "unstarted"}],
            "agent list": [{"id": "a1", "name": "Bea", "runtime_id": "m1", "archived_at": None, "mcp_config": {"x": "HUSH"}, "custom_args": ["HUSH"],
                            "instructions": "HUSH"},
                           {"id": "a2", "name": "Cy", "runtime_id": None, "archived_at": stamp(NOW), "runtime_config": "HUSH"}],
            "project list": [{"id": "p1", "title": "Shop", "lead_agent_id": "a2"}, {"id": "p2", "title": "Old"}],
            "squad list": [{"id": "s1", "name": "Lab", "leader_id": "a1", "handoff_mode": "direct"}, {"id": "s2", "name": "Ops", "leader_id": "a2", "handoff_mode": "leader"}],
            "runtime list": [{"id": "m1", "name": "raw", "custom_name": "Desk", "status": "online"}, {"id": "m2", "name": "Mini", "custom_name": None, "status": "offline"}],
        }
        self.m = self.fresh()

    def fresh(self):
        return Multica(str(self.program), home=self.home)

    def save(self):
        (self.home / "state.json").write_text(json.dumps(self.state))

    def issue(self, n, status="in_progress", at=NOW - 5 * DAY, **more):
        row = dict(id=f"i{n}", identifier=f"T-{n}", title=f"Title {n}", status=status, assignee_type="agent", assignee_id="a1", parent_issue_id=None,
                   blocked_by=[], blocked_count=0, created_at=stamp(at), updated_at=stamp(at), revision=1, description="long") | more
        self.state["issues"].append(row)
        return row

    def touch(self, row, at, **more):
        row.update(more, revision=row["revision"] + 1, updated_at=stamp(at))

    def says(self, row, id, at, text="hello", who="agent", by="a1", **more):
        self.state["timeline"].setdefault(row["id"], []).append(
            dict(type="comment", id=id, actor_type=who, actor_id=by, created_at=stamp(at), content=text) | more)
        self.touch(row, at)

    def act(self, row, id, at, action, who="agent", by="", **details):
        by = by or ("u1" if who == "member" else "a1")
        self.state["timeline"].setdefault(row["id"], []).append(
            dict(type="activity", id=id, actor_type=who, actor_id=by, created_at=stamp(at), action=action, details=details))

    def move(self, row, at, to, who="agent", by=""):
        self.act(row, f"m{at}", at, "status_changed", who, by, **{"from": row["status"], "to": to})
        self.touch(row, at, status=to)

    def run_row(self, row, id, status, at, ended=None, **more):
        run = dict(id=id, agent_id="a1", runtime_id="m1", status=status, created_at=stamp(at), completed_at=ended and stamp(ended)) | more
        self.state["runs"].setdefault(row["id"], []).insert(0, run)
        return run

    def wake(self, row, id, kind="at", at=None, enabled=True):
        self.state["wakeup"].setdefault(row["id"], []).append(dict(id=id, kind=kind, next_fire_at=at and stamp(at), expires_at=None, enabled=enabled))

    def read(self, now=NOW, last=None, m=None):
        """The changed ids and the commands of this pass."""
        self.save()
        self.log()
        return (m or self.m).read(now, last), self.log()

    def log(self):
        path = self.home / "calls.log"
        calls = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
        path.write_text("")
        self.calls = calls
        return [c[0] for c in calls]

    def of(self, calls, what):
        return sorted(c.split(" --output")[0].split()[-1] for c in calls if c.startswith("issue " + what))


class ReadTest(Case):
    def test_first_pass_and_records(self):
        one = self.issue(1)
        self.says(one, "c1", NOW - 900, "ask", actor_name=None)
        self.says(one, "c2", NOW - 800, "yes", "member", "u1", actor_name="Ann", parent_id="c1")
        self.says(one, "c3", NOW - 790, "gone", deleted_at=stamp(NOW - 700))
        self.act(one, "h1", NOW - 780, "squad_handoff", squad_id="s1", comment_id="c1", kind="leader", to_type="agent", to_id="a2", reason="round_limit")
        self.run_row(one, "r1", "failed", NOW - 700, NOW - 650, failure_reason="agent_error.provider_quota_limit", trigger_comment_id="c2", is_leader_task=True)
        self.run_row(one, "r2", "deferred", NOW - 640, trigger_comment_id="c2", coalesced_comment_ids=["c1"], parent_task_id="r1")
        self.wake(one, "w1", at=NOW + 500)
        self.wake(one, "w2", enabled=False)
        self.issue(2, "done", NOW - 3600)
        self.issue(3, "done", NOW - 3 * DAY)
        changed, calls = self.read()
        self.assertEqual(changed, {"i1"})
        self.assertEqual(set(self.m.issues), {"i1", "i2"})
        self.assertEqual(self.of(calls, "timeline"), ["i1"])
        r = self.m.issues["i1"]
        self.assertEqual((r["code"], r["url"], r["status"], r["since"], r["mover"], r["parent"]), ("T-1", "https://app.example/team/issues/T-1", "in_progress", r["created"], "", ""))
        self.assertEqual([(c["id"], c["name"], c["who"], c["by"], c["parent"]) for c in r["comments"]], [("c1", "Bea", "agent", "a1", ""), ("c2", "Ann", "member", "u1", "c1")])
        self.assertEqual(r["handoffs"], [dict(id="h1", at=NOW - 780, by="a1", kind="leader", reason="round_limit", to="a2", comment="c1")])
        self.assertEqual([(x["id"], x["state"], x["ended"], x["trigger"], x["parent"], x["leader"]) for x in r["runs"]],
                         [("r1", "failed", NOW - 650, ["c2"], "", True), ("r2", "live", None, ["c2", "c1"], "r1", False)])
        self.assertEqual(r["wakeups"], [dict(id="w1", kind="at", next=NOW + 500, expires=None)])
        self.assertIsNone(rules.judge(r, NOW, self.m.me()))
        self.assertEqual(self.m.issues["i2"]["comments"], [])

    def test_quiet_pass_reads_no_timeline_and_a_tenth_of_the_runs(self):
        for n in range(1, 13):
            self.issue(n)
        self.read()
        seen = []
        for step in range(1, 7):
            changed, calls = self.read(NOW + 60 * step)
            self.assertEqual((changed, self.of(calls, "timeline")), (set(), []))
            self.assertEqual(len(self.of(calls, "runs")), 2)
            self.assertEqual(self.of(calls, "runs"), self.of(calls, "wakeup"))
            seen += self.of(calls, "runs")
        self.assertEqual(len(set(seen)), 12)

    def test_question_card_that_is_dismissed(self):
        one, two = self.issue(1), self.issue(2)
        for row in (one, two):
            self.says(row, "q" + row["id"], NOW - DAY, "**Which colour**", question={"questions": []})
        self.says(two, "c2", NOW - DAY + 60, "Red", "member", "u1")
        self.read()
        self.assertEqual([c.get("card") for c in self.m.issues["i2"]["comments"]], ["open", None])
        self.assertEqual(rules.judge(self.m.issues["i1"], NOW, self.m.me())["kind"], "ask")
        self.assertEqual(self.of(self.read(NOW + 60)[1], "timeline"), ["i1"])
        self.state["timeline"]["i1"][0]["question_answered_at"] = stamp(NOW + 90)                   # and the issue keeps its revision
        self.assertEqual(self.read(NOW + 120)[0], {"i1"})
        self.assertIsNone(rules.judge(self.m.issues["i1"], NOW, self.m.me()))
        self.assertEqual(self.of(self.read(NOW + 180)[1], "timeline"), [])

    def test_home_and_the_leader_of_a_squad(self):
        self.issue(1, metadata={"hermes_chat": "default/local-1"}, assignee_type="squad", assignee_id="s1")
        self.issue(2, metadata={"hermes_chat": "nonsense"})
        self.read()
        self.assertEqual([(self.m.issues[i]["home"], self.m.issues[i]["leader"]) for i in ("i1", "i2")], [(dict(profile="default", chat_id="local-1"), "a1"), (None, "")])

    def test_lead_and_creator(self):
        self.issue(1, project_id="p1", creator_type="member", creator_id="u2")
        self.issue(2, project_id="p2", creator_type="agent", creator_id="a1")
        self.issue(3)
        _, calls = self.read()
        got = lambda m: [(m.issues[i]["lead"], m.issues[i]["creator"]) for i in ("i1", "i2", "i3")]
        self.assertEqual(got(self.m), [("a2", "u2"), ("", ""), ("", None)])                         # nobody said who opened the last one
        self.assertEqual(len([c for c in calls if c.startswith("project list")]), 1)
        self.state["fail"] = [{"on": "project list", "code": 1}]                                    # no reason to stop reading issues
        other = self.fresh()
        _, calls = self.read(m=other)
        self.assertEqual(got(other), [("", "u2"), ("", ""), ("", None)])
        self.assertEqual(len([c for c in calls if c.startswith("project list")]), 1)

    def test_who_opened_it_is_known_in_every_record(self):
        """In the lists, for an issue whose runs alone were read, and when one issue is read by itself. An answer that leaves it out changes nothing."""
        one = self.issue(1, creator_type="agent", creator_id="a1")
        self.run_row(one, "r1", "running", NOW - 60)
        two = self.issue(2, creator_type="member", creator_id="u1")
        got = lambda: [self.m.issues[i]["creator"] for i in ("i1", "i2")]
        for at in (NOW, NOW + 60):
            self.read(at)
            self.assertEqual(got(), ["", "u1"])
        for row in (one, two):
            del row["creator_type"], row["creator_id"]
        self.save()
        for one in ("i1", "i2"):
            self.m.reread(one, NOW + 90)
        self.assertEqual(got(), ["", "u1"])

    def test_comment_is_read_twice(self):
        one, _ = self.issue(1), self.issue(2)
        self.read()
        self.says(one, "c1", NOW + 50)
        changed, calls = self.read(NOW + 60)
        self.assertEqual((changed, self.of(calls, "timeline")), ({"i1"}, ["i1"]))
        self.act(one, "h1", NOW + 50, "squad_handoff", comment_id="c1", kind="member", to_id="a2")      # late, no new revision
        changed, calls = self.read(NOW + 120)
        self.assertEqual((changed, self.of(calls, "timeline")), ({"i1"}, ["i1"]))
        self.assertEqual(len(self.m.issues["i1"]["handoffs"]), 1)
        self.assertEqual(self.of(self.read(NOW + 180)[1], "timeline"), [])

    def test_status_change_and_custom_status(self):
        one = self.issue(1)
        self.read()
        self.move(one, NOW + 10, "blocked")
        self.assertEqual(self.read(NOW + 60)[0], {"i1"})
        r = self.m.issues["i1"]
        self.assertEqual((r["status"], r["since"], r["mover"]), ("blocked", NOW + 10, "agent"))
        self.move(one, NOW + 70, "spec_review", "member")
        self.read(NOW + 120)
        r = self.m.issues["i1"]
        self.assertEqual((r["status"], r["since"], r["mover"]), ("in_progress", NOW + 70, "member"))
        self.move(one, NOW + 90, "done", "member", "u2")
        self.save()
        self.assertEqual(self.m.reread("i1", NOW + 100)["mover"], "other")            # a colleague closed it, so the user still hears of it
        self.move(one, NOW + 130, "shipped")
        self.assertEqual(self.read(NOW + 180)[0], {"i1"})
        self.assertEqual((self.m.issues["i1"]["status"], self.m.issues["i1"]["since"]), ("done", NOW + 130))
        self.assertEqual([(m["at"] - NOW, m["by"], m["name"], m["to"]) for m in self.m.issues["i1"]["moves"]],
                         [(10, "a1", "Bea", "blocked"), (70, "u1", "", "in_progress"), (90, "u2", "", "done"), (130, "a1", "Bea", "done")])
        self.issue(2, "parked_2")
        changed, calls = self.read(NOW + 240)
        self.assertEqual((changed, self.m.issues["i2"]["status"]), ({"i2"}, "todo"))
        self.assertIn("--status backlog,todo,in_progress,in_review,blocked,spec_review,parked_2 ", next(c for c in calls if "--status" in c))

    def test_run_ends_without_a_new_revision(self):
        one = self.issue(1)
        for n in range(2, 30):
            self.issue(n, "backlog")
        run = self.run_row(one, "r1", "running", NOW - 100)
        self.read()
        changed, calls = self.read(NOW + 60)
        self.assertEqual(changed, set())
        self.assertIn("i1", self.of(calls, "runs"))
        run.update(status="completed", completed_at=stamp(NOW + 70))
        changed, calls = self.read(NOW + 120)
        self.assertEqual((changed, self.of(calls, "timeline")), ({"i1"}, []))
        self.assertEqual(self.m.issues["i1"]["runs"][0]["ended"], NOW + 70)

    def test_wakeup_fires(self):
        rows = [self.issue(n) for n in range(1, 31)]
        self.wake(rows[28], "w1", at=NOW + 100)
        self.wake(rows[29], "w2", "event")
        self.read()
        runs = self.of(self.read(NOW + 60)[1], "runs")
        self.assertNotIn("i29", runs)
        self.assertIn("i30", runs)
        self.state["wakeup"]["i29"][0]["enabled"] = False
        self.run_row(rows[28], "r1", "queued", NOW + 101)
        self.assertEqual(self.read(NOW + 120)[0], {"i29"})
        self.assertEqual((self.m.issues["i29"]["wakeups"], len(self.m.issues["i29"]["runs"])), ([], 1))

    def test_blockers_and_children(self):
        self.issue(1)
        down = self.issue(2, parent_issue_id="i1", blocked_count=1, blocked_by=[dict(id="i3", identifier="T-3", closed=False), dict(id="i9", identifier="T-9", closed=True)])
        self.issue(3)
        self.issue(4, blocked_count=1)
        self.read()
        got = self.m.issues
        self.assertEqual((got["i1"]["children"], got["i2"]["blockers"], got["i2"]["parent"], got["i4"]["blockers"]), (["T-2"], ["T-3"], "i1", ["?"]))
        self.assertEqual(self.m.reread("i1", NOW)["children"], ["T-2"])
        self.assertEqual(self.m.reread("i2", NOW), got["i2"])
        down.update(blocked_count=0, blocked_by=[])         # the blocker closed, the revision stays
        self.assertEqual(self.read(NOW + 60)[0], {"i2"})
        self.move(down, NOW + 70, "done")
        self.assertEqual(self.read(NOW + 120)[0], {"i1", "i2"})
        self.assertEqual(self.m.issues["i1"]["children"], [])

    def test_closed_between_passes(self):
        one, two = self.issue(1), self.issue(2)
        self.read()
        self.move(one, NOW + 10, "done", "member")
        self.move(two, NOW - 5000, "cancelled")             # not in the window of changes: asked for by itself
        changed, calls = self.read(NOW + 60)
        self.assertEqual((changed, self.of(calls, "get"), self.m.gone), ({"i1", "i2"}, ["i2"], set()))
        self.assertEqual((self.m.issues["i1"]["status"], self.m.issues["i1"]["mover"], self.m.issues["i2"]["status"]), ("done", "member", "cancelled"))
        self.read(NOW + 2 * DAY)
        self.read(NOW + 2 * DAY + 60)
        self.assertEqual((self.m.issues, self.m.gone), ({}, set()))

    def test_restart_with_last(self):
        self.issue(1)
        for n, at in ((2, NOW - 1000), (3, NOW - 5000), (4, NOW - 3 * DAY)):
            self.move(self.issue(n), at, "done")
        self.assertEqual(self.read(last=NOW - 900)[0], {"i1", "i2"})
        self.assertEqual(set(self.m.issues), {"i1", "i2", "i3"})
        self.assertEqual(self.m.issues["i2"]["since"], NOW - 1000)
        self.assertEqual(self.read(last=NOW - 4 * DAY, m=self.fresh())[0], {"i1", "i2", "i3", "i4"})

    def test_deleted(self):
        self.issue(1), self.issue(2), self.issue(3)
        self.read()
        del self.state["issues"][0]
        self.assertEqual((self.read(NOW + 60)[0], self.m.gone, set(self.m.issues)), (set(), {"i1"}, {"i2", "i3"}))
        self.read(NOW + 120)
        self.assertEqual(self.m.gone, set())
        # Deleted between the list and its timeline.
        self.touch(self.state["issues"][0], NOW + 130)
        self.state["fail"] = [dict(on=f"issue {what} i2", code=4, say="not found", status=404) for what in ("timeline", "get")]
        self.read(NOW + 180)
        self.assertEqual((self.m.gone, set(self.m.issues)), ({"i2"}, {"i3"}))
        # Found by a single look: the next pass still tells.
        self.state["issues"], self.state["fail"] = [], []
        self.save()
        self.assertIsNone(self.m.reread("i3", NOW + 190))
        self.assertEqual(self.m.issues, {})
        self.read(NOW + 240)
        self.assertEqual(self.m.gone, {"i3"})

    def test_pages(self):
        for n in range(1, 104):
            self.issue(n)
        for n in range(200, 405):
            self.issue(n, "done", NOW - 3600)
        changed, calls = self.read()
        self.assertEqual((len(changed), len(self.m.issues)), (103, 308))
        self.assertEqual(sum(c.startswith("issue list") for c in calls), 5)

    def test_lagging_list(self):
        one = self.issue(1)
        self.read()
        self.move(one, NOW + 10, "blocked")
        self.save()
        self.assertEqual(self.m.reread("i1", NOW + 20)["status"], "blocked")
        behind = dict(one, status="in_progress", revision=1)
        self.state["issues"] = [behind]
        self.assertEqual(self.read(NOW + 60)[0], {"i1"})    # reported once, though the list knows nothing of it yet
        self.assertEqual(self.m.issues["i1"]["status"], "blocked")

    def test_failure_keeps_the_old_state(self):
        one, two, three = self.issue(1), self.issue(2), self.issue(3)
        self.read()
        before = json.dumps(self.m.issues)
        self.says(one, "c1", NOW + 10)
        self.move(two, NOW + 20, "done")
        self.state["issues"].remove(three)
        for rule in (dict(on="issue runs", code=2), dict(on="issue timeline", code=2), dict(on="issue list --include-closed", code=1, status=429),
                     dict(on="issue-status", code=2)):
            self.state["fail"] = [rule]
            with self.assertRaises(Down) as caught:
                self.read(NOW + 60)
            self.assertEqual((caught.exception.http, caught.exception.sent, json.dumps(self.m.issues), self.m.gone), (rule.get("status"), False, before, set()))
        self.state["fail"] = []
        # Much later than the overlap: nothing in between is lost.
        self.assertEqual((self.read(NOW + 9000)[0], self.m.gone), ({"i1", "i2"}, {"i3"}))
        self.assertEqual(self.m.issues["i2"]["since"], NOW + 20)

    FAULTS = (dict(code=1, status=500, say="server error"), dict(code=2), dict(code=4, status=404, say="not found"))        # the last but one: no answer in time

    def test_one_issue_with_a_broken_history(self):
        """It keeps its old state and is asked for again, and the others go on."""
        for n, fault in enumerate(self.FAULTS):
            with self.subTest(fault):
                self.state.update(issues=[], timeline={}, fail=[])
                self.m = self.fresh()
                one, two = self.issue(1), self.issue(2)
                self.read(NOW)
                self.says(one, "c1", NOW + 50)
                self.says(two, "c2", NOW + 50)
                self.state["fail"] = [dict(fault, on="issue timeline i2")]
                with self.assertLogs("talaria-focus", "WARNING") as logged:
                    for n in range(1, 4):                                       # after the second pass nothing else moves any more
                        self.read(NOW + n * 60)
                        self.assertEqual([len(self.m.issues[i]["comments"]) for i in ("i1", "i2")], [1, 0])
                self.assertEqual(sum("history of an issue" in line for line in logged.output), 1)               # and not a line for every minute
                self.state["fail"] = []
                self.assertIn("i2", self.read(NOW + 240)[0])
                self.assertEqual(self.m.issues["i2"]["comments"][0]["id"], "c2")

    def test_an_issue_that_left_the_lists_and_cannot_be_asked_for(self):
        one, two = self.issue(1), self.issue(2)
        self.read(NOW)
        self.says(one, "c1", NOW + 50)
        self.state["hidden"] = ["i2"]
        self.state["fail"] = [dict(on="issue get i2", code=2)]
        for n in (1, 2):
            self.read(NOW + n * 60)
            self.assertEqual((set(self.m.issues), self.m.gone, len(self.m.issues["i1"]["comments"])), ({"i1", "i2"}, set(), 1))
        self.state["fail"], self.state["issues"] = [], [one]
        self.read(NOW + 180)
        self.assertEqual((set(self.m.issues), self.m.gone), ({"i1"}, {"i2"}))

    def test_a_new_issue_with_a_broken_history(self):
        """Nothing is concluded about it, but it is known to be there, open and below its parent."""
        for fault in self.FAULTS:
            with self.subTest(fault):
                self.state.update(issues=[], timeline={}, fail=[])
                self.m = self.fresh()
                self.issue(1)
                self.read(NOW)
                two = self.issue(2, at=NOW + 50, parent_issue_id="i1")
                self.says(two, "c2", NOW + 50)
                self.state["fail"] = [dict(fault, on="issue timeline i2")]
                for n in (1, 2):
                    self.read(NOW + n * 60)
                    self.assertEqual((list(self.m.issues), self.m.gone, self.m.unread["i2"]["status"], self.m.issues["i1"]["children"]), (["i1"], set(), "in_progress", ["T-2"]))
                self.move(two, NOW + 130, "done")
                self.read(NOW + 3 * 60)
                self.read(NOW + 60 * 60)                                        # no list shows it any more
                self.assertEqual(self.m.unread["i2"]["status"], "done")
                self.state["fail"] = []
                self.assertIn("i2", self.read(NOW + 61 * 60)[0])
                self.assertEqual((self.m.issues["i2"]["since"], self.m.unread), (NOW + 130, {}))

    def test_a_few_silent_histories_and_then_multica_is_away(self):
        rows = [self.issue(n) for n in range(1, 9)]
        self.read(NOW)
        for row in rows:
            self.says(row, "c" + row["id"], NOW + 50)
        self.state["fail"] = [dict(on=f"issue timeline i{n}", code=2) for n in (1, 2, 3)]
        self.read(NOW + 60)
        self.assertEqual([len(self.m.issues[f"i{n}"]["comments"]) for n in range(1, 9)], [0] * 3 + [1] * 5)
        for row in rows:
            self.says(row, "d" + row["id"], NOW + 70)
        self.state["fail"].append(dict(on="issue timeline i4", code=2))
        with self.assertRaises(Down):
            self.read(NOW + 120)

    def test_every_history_is_broken(self):
        one, two = self.issue(1), self.issue(2)
        self.read(NOW)
        for row in (one, two):
            self.says(row, "c" + row["id"], NOW + 50)
        self.state["fail"] = [dict(on="issue timeline", code=1, status=500, say="server error"), dict(on="issue runs", code=1, status=500, say="server error")]
        with self.assertRaises(Down):
            self.read(NOW + 60)

    def test_a_question_the_server_does_not_know(self):
        """One part answers 404 for every issue, though the issues are there."""
        for n in (1, 2):
            self.wake(self.issue(n), f"w{n}", "event")
        self.read()
        self.state["fail"] = [dict(on="issue wakeup list", code=4, say="not found", status=404)]
        with self.assertRaises(Down):
            self.read(NOW + 60)
        with self.assertRaises(Down):
            self.m.reread("i1", NOW + 70)
        self.assertEqual((set(self.m.issues), self.m.gone), ({"i1", "i2"}, set()))
        self.state["issues"].pop()
        self.m = self.fresh()
        with self.assertRaises(Down):                                           # from the start, with a single issue
            self.read()

    def test_duplicate_mark_taken_off(self):
        one = self.issue(1, "in_review")
        self.act(one, "d1", NOW - 900, "duplicate_marked", "member", original_id="i2")
        self.act(one, "d2", NOW - 700, "duplicate_unmarked", "member", original_id="i2", to="done")
        self.act(one, "d3", NOW - 600, "duplicate_unmarked", "member", original_id="i2", reason="original_deleted")
        self.touch(one, NOW - 700, status="done")
        self.read(last=NOW - 800)
        r = self.m.issues["i1"]
        self.assertEqual((r["since"], r["mover"], rules.judge(r, NOW, self.m.me())), (NOW - 700, "member", None))

    def test_single_look_reads_the_status_before_its_history(self):
        one, found = self.issue(1), self.m._found
        self.read()

        def slow(*args):
            if args[1] == "get":
                time.sleep(0.5)
                self.move(one, NOW + 10, "done", "member")
                self.save()
            return found(*args)
        with patch.object(self.m, "_found", slow):
            r = self.m.reread("i1", NOW + 20)
        self.assertEqual((r["status"], r["since"], r["mover"]), ("done", NOW + 10, "member"))

    def test_single_look_during_a_pass(self):
        one, two = self.issue(1), self.issue(2)
        self.read()
        fill, before = self.m._fill, self.m.issues

        def late(*args):
            """The lists are read. Now a chat turn looks at three issues."""
            self.m._fill = fill
            self.move(one, NOW + 50, "blocked")
            self.state["issues"].remove(two)
            self.issue(3)
            self.save()
            for i in ("i1", "i2", "i3"):
                self.m.reread(i, NOW + 55)
            fill(*args)
        self.m._fill = late
        self.assertEqual(self.read(NOW + 60)[0], {"i1", "i3"})
        self.assertEqual((self.m.issues["i1"]["status"], set(self.m.issues), self.m.gone), ("blocked", {"i1", "i3"}, {"i2"}))
        self.assertEqual((set(before), before["i1"]["status"]), ({"i1", "i2"}, "in_progress"))      # safe to walk through meanwhile
        changed, calls = self.read(NOW + 120)
        self.assertEqual((changed, self.of(calls, "timeline")), (set(), ["i1", "i3"]))

    def test_first_pass_fails(self):
        self.issue(1)
        self.move(self.issue(2), NOW - 5000, "done")
        self.state["fail"] = [dict(on="issue runs", code=2)]
        with self.assertRaises(Down):
            self.read(last=NOW - 6000)
        self.state["fail"] = []
        self.assertEqual(self.read(NOW + 60, NOW - 6000)[0], {"i1", "i2"})


class WriteTest(Case):
    def test_comment_and_replay(self):
        self.issue(1)
        self.save()
        text = "第一行 `x`\n\n[@Bea](mention://agent/a1) go\n"
        first = self.m.comment("i1", text, "c1", "k1")
        self.assertEqual(first, dict(id="new-0"))
        self.assertEqual(self.m.comment("i1", text, "c1", "k1"), dict(id="new-0"))
        self.m.comment("i1", "top", "", "k2")
        posted = json.loads((self.home / "state.json").read_text())["posted"]
        self.assertEqual((posted["k1"]["content"], posted["k1"]["parent_id"], posted["k2"]["parent_id"]), (text, "c1", None))
        self.assertNotIn("第一行", "".join(self.log()))

    def test_unknown_after_a_time_out(self):
        self.issue(1)
        self.state["slow"] = 20
        self.save()
        self.m.wait = 2
        with self.assertRaises(Down) as caught:
            self.m.comment("i1", "private words", "", "k1")
        self.assertIsNone(caught.exception.sent)
        self.state = json.loads((self.home / "state.json").read_text()) | {"slow": 0}
        self.save()
        self.m.wait = 40
        self.assertEqual(self.m.comment("i1", "private words", "", "k1"), dict(id="new-0"))

    def test_what_is_known_after_a_failure(self):
        self.issue(1)
        hint = "The comment may have been posted. Rerunning with the same --idempotency-key is safe\n"
        for code, status, before, sent in ((2, None, "", False), (2, None, hint, None), (1, 503, hint, None), (1, 429, "", False), (1, 409, "", None),
                                           (5, 422, "Warning: @private words\n", False), (3, 401, "", False), (1, None, "", None)):
            self.state["fail"] = [dict(on="comment add", code=code, status=status, before=before, say="Plain reason")]
            self.save()
            with self.assertRaises(Down) as caught:
                self.m.comment("i1", "x", "", "k")
            self.assertEqual((caught.exception.sent, caught.exception.http, str(caught.exception)), (sent, status, "Plain reason"))
        self.state["fail"] = []
        self.save()
        with self.assertRaises(Missing) as caught:
            self.m.comment("i7", "x", "", "k")
        self.assertIs(caught.exception.sent, False)

    def test_started(self):
        one = self.issue(1)
        self.save()
        self.assertEqual(self.m.started("i1", "c1"), dict(count=0, state="none", agent="", run="", failed=""))
        first = self.run_row(one, "r1", "queued", NOW, trigger_comment_id="c1")
        self.save()
        self.assertEqual(self.m.started("i1", "c1"), dict(count=1, state="waiting", agent="Bea", run="r1", failed=""))
        first.update(status="failed", completed_at=stamp(NOW + 5), failure_reason="runtime_offline")
        self.save()
        self.assertEqual(self.m.started("i1", "c1"), dict(count=1, state="ended", agent="Bea", run="r1", failed="runtime_offline"))
        self.run_row(one, "r2", "running", NOW, trigger_comment_id="c1", parent_task_id="r1")          # the automatic retry
        self.run_row(one, "r3", "completed", NOW + 9, NOW + 10, trigger_comment_id="c9", coalesced_comment_ids=["c8"])
        self.save()
        self.assertEqual(self.m.started("i1", "c1"), dict(count=1, state="running", agent="Bea", run="r2", failed=""))
        self.assertEqual(self.m.started("i1", "c8"), dict(count=1, state="ended", agent="Bea", run="r3", failed=""))
        self.run_row(one, "r4", "queued", NOW + 20, trigger_comment_id="c8")
        self.save()
        self.assertEqual(self.m.started("i1", "c8")["count"], 2)


class AccountTest(Case):
    def test_only_the_needed_keys_stay(self):
        self.issue(1)
        self.read()
        self.assertEqual(self.m.agents(), {"a1": dict(name="Bea", runtime="m1", archived=False), "a2": dict(name="Cy", runtime="", archived=True)})
        self.assertEqual(self.m.machines(), {"m1": dict(name="Desk", online=True), "m2": dict(name="Mini", online=False)})
        self.assertEqual(self.m.me(), dict(id="u1", name="Ann"))
        self.assertNotIn("HUSH", repr(vars(self.m)))
        self.log()
        self.m.agents(), self.m.machines(), self.m.me()
        self.assertEqual(self.log(), [])
        self.m.agents(fresh=True)
        self.assertEqual(len(self.log()), 1)

    def test_spent(self):
        one, two = self.issue(1), self.issue(2)
        self.run_row(one, "r1", "failed", NOW - 90, NOW - 80, failure_reason="agent_error.provider_quota_limit")
        self.run_row(two, "r2", "completed", NOW - 90, NOW - 85)
        self.run_row(two, "r3", "cancelled", NOW - 70, NOW - 60)
        self.read()
        self.assertTrue(self.m.spent("m1"))
        self.assertFalse(self.m.spent("m2"))
        self.run_row(two, "r4", "completed", NOW - 50, NOW - 40)
        self.touch(two, NOW)
        self.read(NOW + 60)
        self.assertFalse(self.m.spent("m1"))

    def test_ready_makes_no_call(self):
        self.save()
        self.assertFalse(self.m.ready())
        (self.home / ".multica/profiles/lab").mkdir(parents=True)
        (self.home / ".multica/profiles/lab/config.json").write_text("not read")
        self.assertFalse(self.m.ready())
        self.assertTrue(Multica(str(self.program), "lab", self.home).ready())
        self.assertFalse(Multica(str(self.home / "nothing"), "lab", self.home).ready())
        self.assertEqual(self.log(), [])

    def test_clean_surroundings(self):
        self.save()
        with patch.dict("os.environ", {"MULTICA_AGENT_ID": "x", "MULTICA_SERVER_URL": "x"}):
            Multica(str(self.program), "lab", self.home).me()
        self.log()
        _, profile, names, folder = self.calls[0]
        self.assertEqual((profile, folder), ("lab", str(self.home)))
        self.assertEqual([n for n in names if n.startswith("MULTICA")], ["MULTICA_DEBUG", "MULTICA_HTTP_TIMEOUT"])
        with self.assertRaises(Down) as caught:
            Multica(str(self.home / "nothing"), home=self.home).comment("i1", "x", "", "k")
        self.assertIs(caught.exception.sent, False)

    def test_no_web_address(self):
        self.issue(1)
        self.state["app_url"] = "(not set)"
        self.read()
        self.assertEqual(self.m.issues["i1"]["url"], "")


if __name__ == "__main__":
    unittest.main()
