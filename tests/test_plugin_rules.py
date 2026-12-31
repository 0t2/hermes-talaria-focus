import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import tests
import itertools
import tempfile
import unittest

from talaria_focus import engine, ledger, links, rules, text

T = 1_800_000_000       # when the invented work starts
MIN, HOUR = 60, 3600
ME = {"id": "m-robin", "name": "Robin"}
CHAT = {"profile": "default", "chat_id": "chat-a"}
OTHER = {"profile": "default", "chat_id": "chat-b"}
SITE = "https://demo.example.com/page"
ids = itertools.count(1)


def new(prefix):
    return f"{prefix}{next(ids)}"


def issue(code="LAB-1", status="in_progress", **more):
    row = dict(id="i-" + code, code=code, title=f"Build part {code}", url="", status=status, since=T, mover="agent", created=T,
               assignee={"type": "agent", "id": "a-1"}, parent="", blockers=[], children=[], comments=[], handoffs=[], runs=[], wakeups=[])
    return row | more


def comment(at, text, who="agent", **more):
    return dict(id=new("c"), at=at, who=who, by=ME["id"] if who == "member" else "a-1", name="Robin" if who == "member" else "Worker", text=text, parent="") | more


def run(at, ended=None, state="completed", **more):
    return dict(id=new("r"), agent="a-1", runtime="rt-1", at=at, ended=ended, state=state if ended else "live", reason="", leader=False, trigger=[]) | more


def handoff(at, kind="agent", reason="", to="a-2", comment=""):
    return dict(id=new("h"), at=at, by="a-1", kind=kind, reason=reason, to=to, comment=comment)


def wakeup(next=None, kind="time", **more):
    return dict(id=new("w"), kind=kind, next=next, expires=None) | more


def event(at, kind, **data):
    return dict(id=next(ids), at=at, kind=kind, data=data)


def card(code="LAB-1", chat=CHAT, start=T - 10, end=T + 10, status="done", **more):
    return dict(id=new("t"), board="main", title="Open the work", body=f"See {code}.", status=status, created=start, chat=chat,
                runs=[dict(started=start, ended=end, summary="")], comments=[], events=[], result="", until=None) | more


def asked(words, *before, title="Shop 首頁", preview=""):
    """The question that is open on LAB-1, as it stands on the list. `before`: what was asked there earlier."""
    rows = [comment(T + n * MIN, "[WAIT-HUMAN] " + t) for n, t in enumerate([*before, words])]
    found = dict(kind="ask", code="LAB-1", comment=rows[-1]["id"], preview=preview)
    return dict(code="LAB-1", title=title, detail=dict(found, ends=links.ends(issue(status="blocked", title=title, comments=rows), found, ME)))


def stopped(reason="round_limit", at=T + HOUR, **more):
    """An issue whose last hand-off was refused."""
    return issue(runs=[run(T, at + 5)], handoffs=[handoff(at, reason=reason, comment="c-stop")], **more)


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "focus.db"
        self.ledger = ledger.Ledger(self.path)
        self.addCleanup(lambda: self.ledger.close())
        self.engine = engine.Engine(self.ledger, ME)
        self.cards = [card()]

    def see(self, now, *issues):
        """A pass of the worker up to the point where something would be done."""
        for one in issues:
            self.engine.follow(one["id"], one, rules.judge(one, now, ME), now)

    def act(self, now, *issues):
        """The rest of the pass: decide what is due and remember it as a worker does. Returns [(what, kind, code)]."""
        known, out = {i["id"]: i for i in issues}, []
        for item in self.engine.due(now):
            what, chat, how = self.engine.decide(item, known[item["ref"]], known, self.cards, now)
            state = dict(say="sent", list="listed", told="told", restart="restarted", drop="closed", wait="new")[what]
            note = self.ledger.db.execute("INSERT INTO notices(made,woken) VALUES(?,?)", (now, now)).lastrowid if what == "say" else None
            self.ledger.save("items", key=item["key"], state=state, chat=chat, how=how, notice=note)
            if what == "restart":
                self.ledger.save("restarts", key=item["key"], ref=item["ref"], at=now, comment=new("ours"), state="sent")
            out.append((what, item["kind"], item["code"]))
        return out

    def later(self, now, *issues):
        """Seen now, and seen and decided five minutes later."""
        self.see(now, *issues)
        self.assertEqual(self.act(now, *issues), [])
        self.see(now + rules.HOLD, *issues)
        return self.act(now + rules.HOLD, *issues)

    def quiet(self, now, *issues):
        self.assertEqual(self.later(now, *issues), [])


class Silence(Case):
    def test_recovers_by_itself(self):
        one = issue(runs=[run(T, T + MIN, "failed", reason="timeout")])
        self.see(T + MIN, one)
        self.assertEqual(len(self.ledger.open_items()), 1)
        one["runs"].append(run(T + 4 * MIN))
        self.see(T + 5 * MIN, one)
        self.assertEqual(self.act(T + 20 * MIN, one), [])
        self.assertEqual(self.ledger.open_items(), [])

    def test_child_still_open(self):
        for one in (issue(children=["LAB-2"], runs=[run(T, T + MIN, "failed", reason="timeout")]),
                    issue(children=["LAB-2"], runs=[run(T, T + MIN)], wakeups=[wakeup(T + 5 * HOUR)]),
                    stopped(at=T + MIN, children=["LAB-2"])):
            self.quiet(T + MIN + 5, one)

    def test_blocker_still_open(self):
        for one in (issue(blockers=["LAB-2"], runs=[run(T, T + MIN, "failed", reason="timeout")]),
                    issue(blockers=["LAB-2"], runs=[run(T, T + MIN)], wakeups=[wakeup(T + 5 * HOUR)]),
                    issue(status="blocked", blockers=["LAB-2"], comments=[comment(T, "Waiting for the other part.")])):
            self.quiet(T + MIN, one)

    def test_assigned_to_a_person(self):
        self.quiet(T + MIN, issue(assignee={"type": "member", "id": ME["id"]}, runs=[run(T, T + MIN, "failed", reason="timeout")]))

    def test_only_the_status_changed(self):
        self.quiet(T + MIN, issue(status="in_review", since=T + MIN, comments=[comment(T + MIN, f"Finished, see {SITE}")], runs=[run(T, T + MIN)]))

    def test_one_of_a_batch(self):
        batch = [issue(f"LAB-{n}", title=f"[Shop] Check page {n}", created=T + n) for n in range(1, 5)]
        batch[0].update(status="done", since=T + HOUR)
        self.assertEqual(self.later(T + HOUR, *batch), [("wait", "done", "LAB-1")])
        for one in batch[1:]:
            one.update(status="done", since=T + 2 * HOUR, mover="member")
        batch[3].update(mover="agent", since=T + 3 * HOUR)                            # only the end of the whole list is news
        self.cards = [card(f"LAB-{n}") for n in range(1, 5)]
        self.see(T + 3 * HOUR, *batch)
        self.assertEqual(self.act(T + 3 * HOUR + 5 * MIN, *batch), [("drop", "done", "LAB-1"), ("say", "done", "LAB-4")])

    def test_the_last_one_of_a_batch_is_cancelled(self):
        batch = [issue(f"LAB-{n}", title=f"[Shop] Check page {n}", created=T + n, status="done", since=T + n * MIN) for n in range(1, 5)]
        batch[3].update(status="in_progress")
        self.cards = [card(f"LAB-{n}") for n in range(1, 5)]
        self.assertEqual({what for what, _, _ in self.later(T + 3 * MIN, *batch)}, {"wait"})
        def told(now):
            self.see(now, *batch)
            return [self.engine.decide(i, next(b for b in batch if b["id"] == i["ref"]), {b["id"]: b for b in batch}, self.cards, now)[0] for i in self.engine.due(now)]
        for mover, status, last in (("agent", "cancelled", "say"), ("member", "cancelled", "drop"), ("member", "done", "drop")):      # the user knows what the user ended
            batch[3].update(since=T + HOUR, status=status, mover=mover)
            self.assertEqual(told(T + HOUR + MIN), ["wait"] * 3)                                # the last one may be opened again
            self.assertEqual(told(T + HOUR + rules.HOLD), ["drop", "drop", last])
        # The user cancelled one earlier, and an agent ended the batch.
        batch[3].update(since=T + HOUR, status="cancelled", mover="agent")
        batch[2].update(since=T + 30 * MIN, status="cancelled", mover="member")
        self.assertEqual(told(T + HOUR + rules.HOLD), ["drop", "say"])

    def test_a_batch_is_remembered_while_its_first_issues_leave_the_lists(self):
        batch = [issue(f"LAB-{n}", title=f"[Shop] Check page {n}", created=T + n, status="done", since=T + n * MIN) for n in range(1, 5)]
        batch[3].update(status="in_progress")
        self.see(T + 3 * MIN, *batch)
        item = self.ledger.one("SELECT * FROM items WHERE code='LAB-3'")
        others = self.engine.waits(item, {b["id"]: b for b in batch})
        self.assertEqual(others, ["i-LAB-1", "i-LAB-2", "i-LAB-4"])
        self.ledger.save("items", key=item["key"], detail=dict(item["detail"], batch=others))
        self.see(T + 30 * HOUR, batch[2], batch[3])                                     # looked at again, and the mark stays
        item = self.ledger.one("SELECT * FROM items WHERE code='LAB-3'")
        self.assertTrue(self.engine.waits(item, {b["id"]: b for b in batch[2:]}))
        batch[3].update(status="done", since=T + 31 * HOUR)
        self.assertFalse(self.engine.waits(item, {b["id"]: b for b in batch[2:]}))

    def test_three_alike_are_no_batch(self):
        few = [issue(f"LAB-{n}", title=f"[Shop] Check page {n}", created=T + n) for n in range(1, 4)]
        few[0].update(status="done", since=T + HOUR)
        self.assertEqual(self.later(T + HOUR, *few), [("say", "done", "LAB-1")])

    def test_same_preview_again(self):
        one = issue(status="in_review", since=T + MIN, comments=[comment(T + MIN, f"[WAIT-HUMAN] Please look: {SITE}")])
        self.assertEqual(self.later(T + MIN, one), [("say", "look", "LAB-1")])
        one["comments"].append(comment(T + HOUR, f"[WAIT-HUMAN] Smaller images now: {SITE}"))
        self.quiet(T + HOUR, one)
        # Also when it left review in between, so that the question itself is a new one.
        one.update(status="in_review", since=T + 3 * HOUR)
        one["comments"].append(comment(T + 3 * HOUR, f"[WAIT-HUMAN] Again: {SITE}"))
        self.quiet(T + 3 * HOUR, one)
        self.assertEqual([i["state"] for i in self.ledger.open_items()], ["sent"])

    def test_same_preview_after_an_answer_is_news(self):
        one = issue(status="in_review", since=T, comments=[comment(T, f"[WAIT-HUMAN] {SITE}")])
        self.assertEqual(self.later(T, one), [("say", "look", "LAB-1")])
        one["comments"] += [comment(T + HOUR, "Make it blue", "member"), comment(T + 2 * HOUR, f"[WAIT-HUMAN] Blue now: {SITE}")]
        self.assertEqual(self.later(T + 2 * HOUR, one), [("say", "look", "LAB-1")])


class Limits(Case):
    def test_both_limits_restart(self):
        for reason in rules.LIMITS:
            one = stopped(reason)
            self.assertEqual(rules.judge(one, T + 2 * HOUR, ME)["cause"], reason)
        self.assertEqual(self.later(T + HOUR + 5, one), [("restart", "stopped", "LAB-1")])

    def test_plain_reply_to_the_leader_afterwards(self):
        for reason in rules.LIMITS:
            one = stopped(reason)
            stop = one["handoffs"][0]
            one["handoffs"].append(handoff(T + HOUR + MIN, "leader", to="a-lead"))
            one["runs"].append(run(T + HOUR + MIN, T + HOUR + 2 * MIN, leader=True))
            found = rules.judge(one, T + 2 * HOUR, ME)
            self.assertEqual((found["kind"], found["cause"], found["source"]), ("stopped", reason, stop["id"]))
            self.assertEqual(found["since"], T + HOUR + 2 * MIN)

    def test_work_went_on_after_the_limit(self):
        one = stopped()
        one["runs"].append(run(T + HOUR + MIN, T + HOUR + 2 * MIN))
        self.assertIsNone(rules.judge(one, T + 2 * HOUR, ME))

    def test_a_run_that_was_already_in_line(self):
        one = stopped(comments=[comment(T + MIN, "step 1", id="c-1"), comment(T + HOUR - 1, "step 4", id="c-stop")])
        one["runs"].append(run(T + HOUR + 1, T + HOUR + 2, trigger=["c-1"]))                # it was started by an older comment
        self.assertEqual(rules.judge(one, T + 2 * HOUR, ME)["cause"], "round_limit")
        one["comments"].append(comment(T + HOUR + 5, "go on"))
        one["runs"].append(run(T + HOUR + 6, T + HOUR + 7, trigger=["c-1", one["comments"][-1]["id"]]))
        self.assertIsNone(rules.judge(one, T + 2 * HOUR, ME))

    def test_later_hand_off_that_went_through(self):
        one = stopped()
        one["handoffs"].append(handoff(T + HOUR + MIN))
        self.assertIsNone(rules.judge(one, T + 2 * HOUR, ME))

    def test_stop_comes_before_the_mention_in_the_same_comment(self):
        one = stopped(comments=[comment(T + HOUR, "[WAIT-HUMAN] over to the next one", id="c-stop")])
        self.assertEqual(rules.judge(one, T + 2 * HOUR, ME)["kind"], "stopped")
        one["comments"].append(comment(T + HOUR + 1, "[WAIT-HUMAN] Which colour?"))
        self.assertEqual(rules.judge(one, T + 2 * HOUR, ME)["kind"], "ask")

    def looked(self, words="[WAIT-HUMAN] Please look " + SITE, kind="member", **more):
        """The user may look at something, the agents went on, and an hour later a hand-off was refused."""
        one = stopped(comments=[comment(T, words, id="c-look"), comment(T + MIN, "Check it", id="c-on"), comment(T + HOUR, "Go on", id="c-stop")], **more)
        one["handoffs"].insert(0, handoff(T + MIN, kind, comment="c-on"))
        return one

    def test_a_stop_behind_something_to_look_at(self):
        found = rules.judge(self.looked(), T + 2 * HOUR, ME)
        self.assertEqual([(f["kind"], f["comment"]) for f in rules.parts(found)], [("stopped", "c-stop"), ("look", "c-look")])
        # A question holds the work, and so does a status that waits for a person.
        for one in (self.looked("[WAIT-HUMAN] Which colour?"), self.looked(status="in_review", since=T)):
            self.assertEqual([f["comment"] for f in rules.parts(rules.judge(one, T + 2 * HOUR, ME))], ["c-look"])
        # The refused hand-off alone shows that the work was to go on.
        one = self.looked()
        one["handoffs"] = one["handoffs"][-1:]
        self.assertEqual([f["comment"] for f in rules.parts(rules.judge(one, T + 2 * HOUR, ME))], ["c-stop", "c-look"])
        one["comments"].append(comment(T + 2 * HOUR, "[WAIT-HUMAN] Please look: " + SITE + "/new", id="c-new"))         # behind the stop: that is what the agents wait for
        self.assertEqual([f["comment"] for f in rules.parts(rules.judge(one, T + 3 * HOUR, ME))], ["c-new"])
        self.assertEqual(rules.parts(None), [])

    def test_two_matters_of_one_issue(self):
        one = self.looked()
        before = one | dict(comments=one["comments"][:2], handoffs=one["handoffs"][:1], runs=[run(T)])
        self.quiet(T + 2 * MIN, before)                                         # somebody works on it
        self.see(T + 40 * MIN, before)
        self.assertEqual(self.act(T + 40 * MIN, before), [("say", "look", "LAB-1")])
        self.assertEqual(self.later(T + HOUR + 5, one), [("restart", "stopped", "LAB-1")])
        self.assertEqual([(i["kind"], i["state"]) for i in self.ledger.open_items()], [("look", "sent"), ("stopped", "restarted")])
        one["runs"].append(run(T + HOUR + 6 * MIN))
        self.see(T + HOUR + 7 * MIN, one)
        self.assertEqual([(i["kind"], i["state"]) for i in self.ledger.open_items()], [("look", "sent")])

    def test_fourth_stop_in_a_day_is_told(self):
        one, got = stopped(), []
        for n in range(4):
            at = T + (n + 1) * HOUR
            one["runs"] = [run(at - 10 * MIN)]
            self.see(at - 10 * MIN, one)
            one["runs"] = [run(at - 10 * MIN, at)]
            one["handoffs"].append(handoff(at, reason="round_limit"))
            got += self.later(at, one)
        self.assertEqual([what for what, *_ in got], ["restart"] * 3 + ["say"])
        # A day after the first ones it may be restarted again.
        at = T + 30 * HOUR
        one["runs"] = [run(at - MIN, at)]
        one["handoffs"].append(handoff(at, reason="round_limit"))
        self.assertEqual(self.later(at, one), [("restart", "stopped", "LAB-1")])

    def test_restarts_are_counted_per_issue(self):
        for n in range(3):
            self.ledger.save("restarts", key=f"k{n}", ref="i-LAB-9", at=T + HOUR, comment=f"o{n}")
        self.assertEqual(self.later(T + HOUR + 5, stopped()), [("restart", "stopped", "LAB-1")])

    def test_the_leader_finished_it_alone(self):
        for status in rules.HELD:
            self.assertIsNone(rules.judge(stopped() | dict(status=status, since=T + HOUR + MIN), T + 2 * HOUR, ME))
            self.assertEqual(rules.judge(stopped() | dict(status=status, since=T + MIN), T + 2 * HOUR, ME)["cause"], "round_limit")

    def test_a_failed_member_that_the_leader_left_there(self):
        one = issue(runs=[run(T, T + MIN, "failed", agent="a-1", reason="agent_error.provider_quota_limit"), run(T + MIN, T + 2 * MIN, agent="a-lead", leader=True)],
                    handoffs=[handoff(T + MIN, "leader", "run_failed", to="a-lead")])
        found = rules.judge(one, T + HOUR, ME)
        self.assertEqual((found["kind"], found["cause"], found["since"], found["run"]["agent"]), ("stopped", "quota", T + 2 * MIN, "a-1"))
        one["runs"].append(run(T + 3 * MIN, T + 4 * MIN, agent="a-1"))
        self.assertIsNone(rules.judge(one, T + HOUR, ME))

    def test_a_person_spoke_after_the_stop(self):
        self.quiet(T + HOUR + MIN, stopped(comments=[comment(T + HOUR + MIN, "Go on", "member")]))

    def test_a_person_spoke_before_the_stop(self):
        one = stopped(comments=[comment(T + MIN, "Start", "member")])
        self.assertEqual(self.later(T + HOUR + 5, one), [("restart", "stopped", "LAB-1")])

    def test_a_wakeup_is_planned(self):
        self.quiet(T + HOUR + 5, stopped(wakeups=[wakeup(T + HOUR + 30 * MIN)]))
        self.assertEqual(self.later(T + HOUR + 5, stopped(wakeups=[wakeup(T + 9 * HOUR)])), [("list", "parked", "LAB-1")])

    def test_quota_and_failures_are_told(self):
        for code, reason, cause in (("LAB-1", "provider_quota_limit", "quota"), ("LAB-2", "timeout", "failed"), ("LAB-3", "runtime_offline", "offline")):
            self.cards = [card(code)]
            one = issue(code, runs=[run(T, T + MIN, "failed", reason=reason, trigger=["c-9"])])
            found = rules.judge(one, T + MIN, ME)
            self.assertEqual((found["cause"], found["comment"]), (cause, "c-9"))
            self.assertEqual(self.later(T + MIN, one), [("say", "stopped", code)])

    def test_a_later_good_run_settles_a_failure(self):
        self.quiet(T + HOUR, issue(runs=[run(T, T + MIN, "failed", reason="timeout"), run(T + 2 * MIN, T + 3 * MIN)]))

    def test_restart_switched_off(self):
        self.engine = engine.Engine(self.ledger, ME, restart=False)
        self.assertEqual(self.later(T + HOUR + 5, stopped()), [("say", "stopped", "LAB-1")])


class Requests(Case):
    def kind(self, one, now=T + HOUR):
        found = rules.judge(one, now, ME)
        return found and now >= found.get("wait", 0) and found["kind"] or None

    def test_wait_human(self):
        for text in ("[WAIT-HUMAN] Which colour?", "**[WAIT-HUMAN]** Which colour?", "[Shop] [WAIT-HUMAN] Which colour?"):
            self.assertEqual(self.kind(issue(comments=[comment(T, text)])), "ask", text)
        self.assertIsNone(self.kind(issue(comments=[comment(T, "The tag\n\n[WAIT-HUMAN] is used for questions.")])))
        self.assertEqual(self.later(T, issue(comments=[comment(T, "[WAIT-HUMAN] Which colour?")])), [("say", "ask", "LAB-1")])

    def test_mention(self):
        text = "[@Robin](mention://member/%s) which colour?"
        self.assertEqual(self.kind(issue(comments=[comment(T, text % ME["id"])])), "ask")
        self.assertIsNone(self.kind(issue(comments=[comment(T, text % "m-somebody")])))
        self.assertIsNone(self.kind(issue(comments=[comment(T, text % ME["id"], "member")])))

    def test_question_card(self):
        words = "**Which orders go into the export**\n- Current filter (recommended)\n- All orders\n- Other (write your own answer)"
        for status in ("in_progress", "in_review", "blocked"):
            one = issue(status=status, comments=[comment(T, words, card="open")])
            self.assertEqual(self.kind(one), "ask", status)
            self.assertEqual(self.kind(one | dict(runs=[run(T)])), "ask", status)                   # no run can click it
            one["comments"][0]["card"] = "closed"
            self.assertIsNone(self.kind(one), status)
        one = issue(comments=[comment(T, words + "\n" + SITE, card="open")])
        self.assertTrue(rules.judge(one, T, ME)["asks"])
        self.assertEqual(self.kind(one), "ask")
        self.assertIsNone(self.kind(issue(comments=[comment(T, "[@Robin](mention://member/%s) " % ME["id"] + words, card="closed")])))

    def test_question_card_is_settled(self):
        one = issue(comments=[comment(T, "**Which colour**\n- Red\n- Blue", card="open")])
        self.assertEqual(self.later(T, one), [("say", "ask", "LAB-1")])
        self.see(T + HOUR, one | dict(comments=[dict(one["comments"][0], card="closed")]))          # dismissed, without a word
        self.assertEqual(self.ledger.open_items(), [])
        one["comments"].append(comment(T + HOUR, "Red", "member"))                                  # a plain reply leaves the card open
        self.assertIsNone(self.kind(one))

    def test_question_card_for_somebody_else(self):
        ask, there = "**Which colour**\n- Red\n- Blue", "[@Kim](mention://member/m-kim) "
        above = comment(T - MIN, "Please start.", "member", by="m-kim")
        self.assertIsNone(self.kind(issue(comments=[comment(T, there + ask, card="open")])))
        self.assertIsNone(self.kind(issue(comments=[above, comment(T, ask, card="open", parent=above["id"])])))
        self.assertIsNone(self.kind(issue(creator="m-kim", comments=[comment(T, ask, card="open")])))
        self.assertIsNone(self.kind(issue(assignee=dict(type="member", id="m-kim"), comments=[comment(T, ask, card="open")])))
        self.assertEqual(self.kind(issue(creator="m-kim", comments=[comment(T, there + "[@Robin](mention://member/%s) " % ME["id"] + ask, card="open")])), "ask")
        above["by"] = ME["id"]
        self.assertEqual(self.kind(issue(creator="m-kim", comments=[above, comment(T, ask, card="open", parent=above["id"])])), "ask")

    def test_decision_passed_on_by_the_lead(self):
        move = lambda at, to: dict(at=at, by="a-1", name="Worker", to=to)
        ask, says = comment(T, "[WAIT-HUMAN] Which colour?"), comment(T + HOUR, "Robin wants red.", by="a-lead")
        held = dict(status="blocked", moves=[move(T, "blocked")], lead="a-lead")
        on = dict(status="in_progress", since=T + HOUR + 5, moves=[move(T, "blocked"), move(T + HOUR + 5, "in_progress")], lead="a-lead")
        late = T + 3 * HOUR
        self.assertIsNone(self.kind(issue(comments=[ask, says], **on), late))
        self.assertEqual(self.kind(issue(comments=[ask, says], **held), late), "ask")               # it may only ask how it goes
        self.assertEqual(self.kind(issue(comments=[ask], **on), late), "ask")
        self.assertEqual(self.kind(issue(comments=[ask, says], **on | dict(lead="")), late), "ask")
        self.assertEqual(self.kind(issue(comments=[ask, says], **on | dict(moves=[move(T + 5, "in_progress")])), late), "ask")
        self.assertEqual(self.kind(issue(comments=[dict(ask, by="a-lead"), says], **on), late), "ask")          # the lead's own question
        again = comment(T + 2 * HOUR, "[WAIT-HUMAN] And which size?")
        found = rules.judge(issue(comments=[ask, says, again], **on), late, ME)
        self.assertEqual((found["source"], found["comment"]), (again["id"], again["id"]))

    def test_hand_off_to_a_person(self):
        said = comment(T, "Over to you.")
        self.assertEqual(self.kind(issue(comments=[said], handoffs=[handoff(T, "human", to=ME["id"], comment=said["id"])])), "ask")
        self.assertIsNone(self.kind(issue(comments=[said], handoffs=[handoff(T, "human", to="m-somebody", comment=said["id"])])))

    def test_owner_named_in_a_blocked_issue(self):
        said = [comment(T, "The page is ready. 等 Robin 確認。")]
        self.assertEqual(self.kind(issue(status="blocked", comments=said)), "ask")
        self.assertIsNone(self.kind(issue(comments=said)))
        self.assertIsNone(self.kind(issue(status="blocked", comments=said, runs=[run(T)])))

    def test_comment_and_status_land_in_either_order(self):
        early = lambda gap: issue(status="blocked", since=T + gap, comments=[comment(T, "[WAIT-HUMAN] Which colour?")])
        self.assertEqual(rules.judge(early(10 * MIN), T + HOUR, ME)["since"], T + 10 * MIN)
        self.assertEqual(rules.judge(early(-10 * MIN), T + HOUR, ME)["since"], T)

    def test_look_or_ask(self):
        look = issue(status="in_review", comments=[comment(T, f"[WAIT-HUMAN] See {SITE}.")])
        self.assertEqual(rules.judge(look, T, ME)["preview"], SITE)
        self.assertEqual(self.kind(look), "look")
        look["comments"][0]["text"] += "\n- Reply A: keep it\n- Reply B: change it"
        self.assertEqual(self.kind(look), "ask")
        self.assertEqual(rules.preview("https://git.example.com/x/y/pull/3 and " + SITE), SITE)

    def test_question_while_still_working(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] Which colour?")], runs=[run(T)])
        self.assertIsNone(self.kind(one))
        for text, kind in (("[WAIT-HUMAN] Which colour? " + SITE, "ask"), ("[WAIT-HUMAN] Ready: " + SITE, "look")):
            one["comments"][0]["text"] = text                                           # who still works on it may change it, but the user sees it in the end
            self.assertEqual([self.kind(one, T + n * MIN) for n in (6, 29, 30, 60)], [None, None, kind, kind])
            self.assertEqual(self.kind(one | dict(status="in_review", since=T), T + 6 * MIN), "look")
            self.assertEqual(self.kind(one | dict(runs=[run(T, T + MIN)]), T + 6 * MIN), kind)

    def test_a_short_run_does_not_settle_it(self):
        one = issue(status="blocked", comments=[comment(T, "The page is ready. 等 Robin 確認。")])
        self.assertEqual(self.later(T, one), [("say", "ask", "LAB-1")])
        one["runs"].append(run(T + HOUR))
        self.quiet(T + HOUR, one)
        self.assertEqual([i["state"] for i in self.ledger.open_items()], ["sent"])
        one["runs"] = [run(T + HOUR, T + HOUR + MIN)]
        self.quiet(T + 2 * HOUR, one)
        self.assertEqual([i["state"] for i in self.ledger.open_items()], ["sent"])

    def test_not_asked_while_a_run_may_settle_it(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] Which colour?")], runs=[run(T)])
        self.quiet(T, one)
        one["runs"] = [run(T, T + HOUR)]
        self.see(T + HOUR, one)
        self.assertEqual(self.act(T + HOUR, one), [("say", "ask", "LAB-1")])

    def test_back_on_the_list_without_a_word(self):
        one = issue(status="in_review", since=T, comments=[comment(T, "Done. 請 Robin 確認。")])
        self.assertEqual(self.later(T, one), [("say", "look", "LAB-1")])
        one.update(status="in_progress", since=T + 6 * MIN)
        self.see(T + 6 * MIN, one)
        self.assertEqual(self.ledger.open_items(), [])
        one.update(status="in_review", since=T + 8 * MIN)
        self.quiet(T + 8 * MIN, one)
        self.assertEqual([i["state"] for i in self.ledger.open_items()], ["sent"])

    def test_back_again_before_anybody_heard_of_it(self):
        one = issue(status="in_review", since=T, comments=[comment(T, "Done. 請 Robin 確認。")])
        self.assertEqual(self.later(T, one), [("say", "look", "LAB-1")])
        self.ledger.db.execute("UPDATE notices SET woken=NULL")                         # the wake was lost
        one.update(status="in_progress", since=T + 6 * MIN)
        self.see(T + 6 * MIN, one)
        one.update(status="in_review", since=T + 8 * MIN)
        self.assertEqual(self.later(T + 8 * MIN, one), [("say", "look", "LAB-1")])

    def test_the_same_question_again(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] Which colour, red or blue?")])
        self.assertEqual(self.later(T, one), [("say", "ask", "LAB-1")])
        first = self.ledger.open_items()[0]
        self.ledger.save("items", key=first["key"], shown=text.seen(first["detail"]))
        one["comments"].append(comment(T + HOUR, "[WAIT-HUMAN]  Which colour — red or blue ?"))
        self.quiet(T + HOUR, one)
        one["comments"].append(comment(T + 2 * HOUR, "[WAIT-HUMAN] Which colour, red or green?"))
        self.assertEqual(self.later(T + 2 * HOUR, one), [("say", "ask", "LAB-1")])

    def test_since_when_it_is_asked(self):
        """The same words or another message about the same preview: since the first time. Something else begins anew."""
        for first, then, since in (("Which colour?", "Which colour?", T), ("Ready: " + SITE, "Smaller images now: " + SITE, T), ("Which colour?", "Which size?", T + HOUR),
                                   ("Ready: " + SITE, f"Still at {SITE} . May I delete the old data?", T + HOUR)):
            with self.subTest(then):
                one = issue(comments=[comment(T, "[WAIT-HUMAN] " + first), comment(T + HOUR, "[WAIT-HUMAN] " + then)])
                found = rules.judge(one, T + 2 * HOUR, ME)
                self.assertEqual((found["at"], found["comment"]), (since, one["comments"][1]["id"]))

    def test_a_remark_behind_the_question(self):
        one = issue(status="blocked", since=T, comments=[comment(T, "Which colour, red or blue? 請 Robin 決定。"), comment(T + MIN, "已問過，目前等 Robin 回覆。")])
        found = rules.judge(one, T + HOUR, ME)
        self.assertEqual((found["source"], found["comment"]), (one["comments"][0]["id"],) * 2)
        one["comments"].append(comment(T + 2 * MIN, "還要等 Robin 給一組帳號，要用哪一個？"))      # this one asks for more
        self.assertEqual(rules.judge(one, T + HOUR, ME)["comment"], one["comments"][2]["id"])

    def test_the_status_follows_a_second_question(self):
        one = issue(status="blocked", since=T, comments=[comment(T, "[WAIT-HUMAN] Which colour?")])
        def told():
            item = self.ledger.open_items()[0]
            self.ledger.save("items", key=item["key"], shown=text.seen(item["detail"]))
            return item
        self.assertEqual(self.later(T, one), [("say", "ask", "LAB-1")])
        told()
        one["comments"].append(comment(T + 40 * MIN, "[WAIT-HUMAN] And which size?"))
        self.assertEqual(self.later(T + 40 * MIN, one), [("say", "ask", "LAB-1")])
        item = told()
        one.update(status="in_review", since=T + 48 * MIN)                              # the first question is now too old to belong to this status
        self.quiet(T + 48 * MIN, one)
        self.assertEqual([i["key"] for i in self.ledger.open_items()], [item["key"]])

    def test_a_newer_question_is_said_as_well(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] Which colour?")])
        self.assertEqual(self.later(T, one), [("say", "ask", "LAB-1")])
        first = self.ledger.open_items()[0]
        self.ledger.save("items", key=first["key"], shown=dict(comment=first["detail"]["comment"], preview=""))
        self.quiet(T + 10 * MIN, one)
        one["comments"].append(comment(T + HOUR, "[WAIT-HUMAN] May I delete the old data?"))
        self.assertEqual(self.later(T + HOUR, one), [("say", "ask", "LAB-1")])
        self.assertEqual(len(self.ledger.open_items()), 1)

    def test_settled_by_moving_the_issue(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] Go live?")], since=T + MIN, mover="member")
        self.assertIsNone(self.kind(one))
        self.assertEqual(self.kind(one | dict(mover="agent")), "ask")
        self.assertEqual(self.kind(one | dict(since=T - MIN)), "ask")

    def test_a_colleague_is_not_the_user(self):
        said = [comment(T, "[WAIT-HUMAN] Which colour?"), comment(T + MIN, "I would like to know, too", "member", by="m-kim")]
        self.assertEqual(self.kind(issue(comments=said)), "ask")
        self.assertIsNone(rules.judge(stopped(comments=[comment(T + HOUR + MIN, "I take over", "member", by="m-kim")]), T + 2 * HOUR, ME))

    def test_words_in_passing(self):
        for text, more in (("方向已由 Robin 確認，現在等供應商回信。", {}), ("不必等 Robin，等 API 開通就繼續。", {}), ("不需要 Robin 決定。", {}),
                           ("等 LAB-2 完成後，再請 Robin 驗收。", dict(blockers=["LAB-2"])), ("做完再請 Robin 驗收。", dict(children=["LAB-3"]))):
            self.assertIsNone(self.kind(issue(status="blocked", comments=[comment(T, text)], **more)), text)
        for text in ("已照 [@Robin](mention://member/m-robin) 的決定改成藍色。", "請你把第二步接著做完。"):
            self.assertIsNone(self.kind(issue(comments=[comment(T, text)])), text)
        for text in ("必須等 Robin 決定。", "已請 Robin 確認。", "請你選一個。"):
            self.assertEqual(self.kind(issue(status="blocked", comments=[comment(T, text)])), "ask", text)

    def test_words_in_passing_on_a_part_that_an_agent_handed_in(self):
        """The agent above it weighs them. Whoever is asked outright is asked, and so is the user on an issue of their own."""
        passing, part = "都驗過了。之後若要登入或換一批照片，先停在上一張工單請 Robin 授權。", dict(status="in_review", parent="i-LAB-9", creator="")
        self.assertIsNone(self.kind(issue(comments=[comment(T, passing)], **part)))
        for more in (dict(creator="m-robin"), dict(creator="m-kim"), dict(creator=None), dict(parent=""), dict(status="blocked")):
            with self.subTest(more):
                self.assertIsNotNone(self.kind(issue(comments=[comment(T, passing)], **part | more)))
        self.assertIsNotNone(self.kind({k: v for k, v in issue(comments=[comment(T, passing)], **part).items() if k != "creator"}))
        for plain in ("[WAIT-HUMAN] 哪個顏色？", "請 Robin 授權。", "[@Robin](mention://member/m-robin) 哪個顏色？"):
            with self.subTest(plain):
                self.assertIsNotNone(self.kind(issue(comments=[comment(T, plain)], **part)))

    def test_marker_further_down(self):
        text = "三頁都做好了。\n\n**[WAIT-HUMAN]** 標題要哪一個？"
        self.assertEqual(self.kind(issue(status="blocked", comments=[comment(T, text)])), "ask")
        self.assertIsNone(self.kind(issue(comments=[comment(T, text)])))

    def test_answered(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] Which colour?")])
        self.see(T, one)
        one["comments"].append(comment(T + MIN, "/note remember this", "member"))
        self.assertEqual(self.kind(one), "ask")
        one["comments"].append(comment(T + 2 * MIN, "Blue", "member"))
        self.quiet(T + 2 * MIN, one)
        self.assertEqual(self.ledger.open_items(), [])

    def test_own_comment_is_no_answer(self):
        """It is known by its words. So nothing has to be remembered that a crash or a new installation could lose."""
        go = "[@Bob](mention://agent/a-2) " + rules.GO_ON
        for text, who, kind in (("Please go on", "member", None), (go, "member", "ask"), ("[@Ann](mention://agent/a-1) " + go + "\n", "member", "ask"), (go, "agent", "ask"),
                                (go + " And make it blue.", "member", None), ("Blue. " + go, "member", None), (rules.GO_ON, "member", None)):
            self.assertEqual(self.kind(issue(comments=[comment(T, "[WAIT-HUMAN] Which colour?"), comment(T + MIN, text, who)])), kind, (text, who))
        one = stopped()
        one["comments"].append(comment(T + HOUR + MIN, go, "member"))
        self.assertEqual(rules.judge(one, T + 2 * HOUR, ME)["kind"], "stopped")             # nobody has started yet
        one["comments"][-1]["text"] = "I take it from here."
        self.assertIsNone(rules.judge(one, T + 2 * HOUR, ME))

    def test_new_question_after_an_answer(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] Which colour?")])
        self.assertEqual(self.later(T, one), [("say", "ask", "LAB-1")])
        one["comments"].append(comment(T + 10 * MIN, "[WAIT-HUMAN] Still waiting for the colour."))
        self.quiet(T + 10 * MIN, one)
        one["comments"] += [comment(T + HOUR, "Blue", "member"), comment(T + 2 * HOUR, "[WAIT-HUMAN] Which size?")]
        self.assertEqual(self.later(T + 2 * HOUR, one), [("say", "ask", "LAB-1")])
        self.assertEqual([i["detail"]["source"] for i in self.ledger.open_items()], [one["comments"][-1]["id"]])


class Done(Case):
    def test_closed_by_an_agent(self):
        self.assertEqual(self.later(T + HOUR, issue(status="done", since=T + HOUR)), [("say", "done", "LAB-1")])

    def test_closed_with_the_owners_sign_in(self):
        self.quiet(T + HOUR, issue(status="done", since=T + HOUR, mover="member"))

    def test_cancelled(self):
        self.quiet(T + HOUR, issue(status="cancelled", since=T + HOUR))

    def test_child(self):
        up, down = issue("LAB-1"), issue("LAB-2", status="done", since=T + HOUR, parent="i-LAB-1")
        self.assertEqual(self.later(T + HOUR, up, down), [("drop", "done", "LAB-2")])

    def test_open_card_will_report_it(self):
        one = issue(status="done", since=T + HOUR)
        for state, until, what in (("running", None, "drop"), ("scheduled", T + 80 * MIN, "drop"), ("scheduled", T + 9 * HOUR, "say"), ("done", None, "say"),
                                   ("blocked", None, "say"), ("triage", None, "say"), ("todo", None, "say")):
            self.cards = [card(status=state, until=until)]
            self.ledger.db.execute("DELETE FROM items")
            self.assertEqual(self.later(T + HOUR, one), [(what, "done", "LAB-1")], (state, until))

    def test_hermes_already_said_it(self):
        self.cards = [card(events=[event(T + HOUR + MIN, "completed")])]
        self.assertEqual(self.later(T + HOUR, issue(status="done", since=T + HOUR)), [("told", "done", "LAB-1")])
        asked = issue("LAB-1", id="i-2", comments=[comment(T + HOUR, "[WAIT-HUMAN] Which colour?")])
        self.assertEqual(self.later(T + HOUR, asked), [("told", "ask", "LAB-1")])

    def test_two_chats_and_a_card_that_just_spoke(self):
        self.cards = [card(), card(chat=OTHER, events=[event(T + HOUR + MIN, "completed")])]
        one = issue(status="in_review", since=T + HOUR, comments=[comment(T + HOUR, f"[WAIT-HUMAN] {SITE}")])
        self.assertEqual(self.later(T + HOUR, one), [("list", "look", "LAB-1")])


class Chats(Case):
    def test_card_that_was_running(self):
        cards = [card(), card(chat=OTHER, start=T + HOUR, end=T + 2 * HOUR)]
        self.assertEqual(links.opener(issue(), cards, T + 9 * HOUR), (CHAT, "opened"))

    def test_two_cards_in_two_chats(self):
        self.assertEqual(links.opener(issue(), [card(), card(chat=OTHER)], T + HOUR), (None, "several"))
        self.assertEqual(links.opener(issue(), [card(), card()], T + HOUR), (CHAT, "opened"))
        self.cards = [card(), card(chat=OTHER)]
        self.assertEqual(self.later(T + HOUR, issue(status="done", since=T + HOUR)), [("list", "done", "LAB-1")])

    def test_only_card_that_names_it(self):
        late = card(start=T + HOUR, end=T + 2 * HOUR)
        self.assertEqual(links.opener(issue(), [late], T + 3 * HOUR), (CHAT, "only"))
        self.assertEqual(links.opener(issue("LAB-7"), [late], T + 3 * HOUR), (None, "none"))
        self.assertEqual(links.opener(issue(), [card(chat=None), late], T + 3 * HOUR), (None, "none"))        # ordered by a timer

    def test_chat_of_the_parent(self):
        up = issue("LAB-1")
        down = issue("LAB-2", parent=up["id"], created=T + HOUR, comments=[comment(T + HOUR, "[WAIT-HUMAN] Which colour?")])
        self.assertEqual(links.opener(down, self.cards, T + 2 * HOUR, [up]), (CHAT, "parent"))
        self.assertEqual(self.later(T + HOUR, up, down), [("say", "ask", "LAB-2")])
        self.assertEqual(self.ledger.open_items(down["id"])[0]["chat"], CHAT)

    def test_numbers(self):
        for text, code, found in (("LAB-12～20", "LAB-12", True), ("LAB-12～20", "LAB-16", True), ("LAB-12～20", "LAB-20", True),
                                  ("LAB-12-LAB-20", "LAB-15", True), ("LAB-12～20", "LAB-21", False), ("LAB-12～20", "LAB-11", False),
                                  ("LAB-12", "LAB-1", False), ("LAB-1", "LAB-12", False), ("MYLAB-1", "LAB-1", False),
                                  ("see lab-1.", "LAB-1", True)):
            self.assertEqual(links.written(text, code), found, (text, code))

    def test_an_answer_that_tells_the_question(self):
        ask = "三頁都做好了。要先上線首頁，還是等三頁一起？"
        for said, told in (("LAB-1 的代理問：要先上線首頁，還是等三頁一起？", True), ("LAB-1 還在等前置，晚點再看。", False), ("LAB-1 三頁都做好了", False),
                           ("要先上線首頁，還是等三頁一起？", False), (f"做好了：{SITE}", True), (f"LAB-2 也用這個：{SITE}", False), (f"LAB-1 和 LAB-2 都在 {SITE}", True), (f"說明在 {SITE}docs/start", False), ("LAB-10：要先上線首頁，還是等三頁一起？", False),
                           ("LAB-1 Shop 首頁", False)):
            self.assertEqual(links.tells(said, asked(ask, preview=SITE)), told, said)
        self.assertTrue(links.tells("LAB-1: go on with the blue one?", asked("Shall I go on with the blue one?")))
        self.assertFalse(links.tells("LAB-1: please wait", asked("Shall I go on with the blue one?")))
        self.assertTrue(links.tells("LAB-1 上線？", asked("上線？")))                            # a short question counts as a whole
        self.assertTrue(links.tells("LAB-1", asked("![圖](https://demo.example.com/1.png)", title="圖")))        # nothing to compare
        self.assertFalse(links.tells("LAB-1 還在進行中。", dict(code="LAB-1", title="", detail=dict(preview=SITE, ends=[]))))      # there is a preview to show
        self.assertFalse(links.tells("LAB-1", dict(code="LAB-1", title="", detail={})))                          # no question at all
        self.assertEqual([links.end(x) for x in ("一二三四五六七", "短", "", "abcdefghijklmn")], ["二三四五六七", "短", "", "cdefghijklmn"])

    def test_what_stands_in_front_of_a_question_does_not_tell_it(self):
        """Often it is what the user decided before, and the chat's agent talks about that."""
        for ask in ("收到，標題用深藍色。那按鈕也要一起換成新的樣式嗎？", "標題用深藍色，那按鈕也要一起換成新的樣式嗎？", "標題用深藍色，已經改好。\n\n- 回覆 A：按鈕也換成新的樣式\n- 回覆 B：按鈕先留著不要動",
                    "[WAIT-HUMAN] 標題用深藍色，已經改好。請確認按鈕也換成新的樣式"):
            self.assertFalse(links.tells("LAB-1 正在做，標題用深藍色。", asked(ask)), ask)
            self.assertTrue(links.tells("LAB-1 在問：按鈕也要一起換成新的樣式嗎？還是按鈕也換成新的樣式", asked(ask)), ask)

    def test_two_questions_that_end_alike(self):
        """The chat's agent may still talk about the first one when the second is open already."""
        for old, new, told, not_told in (
                ("標題要用哪個顏色？", "按鈕要用哪個顏色？", "LAB-1 在問：按鈕要用哪個顏色？", "LAB-1 在問：標題要用哪個顏色？"),
                ("標題改成藍色。這樣可以嗎？", "按鈕改成綠色。這樣可以嗎？", "LAB-1 想把按鈕改成綠色，這樣可以嗎？", "LAB-1 想把標題改成藍色，這樣可以嗎？"),
                ("標題要用哪個顏色？", "標題要用哪個顏色？另外頁尾要不要拿掉？", "LAB-1 還有：頁尾要不要拿掉？", "LAB-1 在問：標題要用哪個顏色？"),
                ("- 回覆 A：標題換成新的樣式\n- 回覆 B：先不動", "- 回覆 A：按鈕換成新的樣式\n- 回覆 B：先不動", "LAB-1：按鈕換成新的樣式，還是先不動？", "LAB-1：標題換成新的樣式，還是先不動？")):
            one = asked(new, old)
            self.assertEqual([links.tells(said, one) for said in (told, not_told)], [True, False], new)
            self.assertTrue(links.tells(told, asked(new)), new)                                  # there it has only to be the question itself

    def test_the_same_question_once_more(self):
        said = "LAB-1 在問：標題改成藍色，這樣可以嗎？"
        for new in ("標題改成藍色，這樣可以嗎？", "提醒一下：標題改成藍色，這樣可以嗎？"):
            self.assertTrue(links.tells(said, asked(new, "標題改成藍色，這樣可以嗎？")), new)
        self.assertTrue(links.tells("LAB-1：可以嗎？", asked("可以嗎？", "可以嗎？")))

    def test_only_what_the_user_was_asked_counts_as_older(self):
        """A member asks its leader, and the leader asks the user something else or passes the question on."""
        for first, then, end in (("按鈕要用哪個顏色？", "標題要用哪個顏色？", "要用哪個顏色"), ("首頁先上線，還是三頁一起？", "請決定：首頁先上線，還是三頁一起？", "還是三頁一起")):
            one = issue(status="blocked", comments=[comment(T, first), comment(T + MIN, "[WAIT-HUMAN] " + then)])
            self.assertEqual(links.ends(one, rules.judge(one, T + HOUR, ME), ME), [end])

    def test_two_questions_on_one_card(self):
        one = card(status="blocked", events=[event(T, "blocked", reason="標題要用哪個顏色？"), event(T + 9, "unblocked"),
                                             event(T + HOUR, "blocked", reason="按鈕要用哪個顏色？")])
        found = rules.judge_card(one, T + HOUR)
        self.assertEqual(links.ends(one, found, None), ["鈕要用哪個顏色"])
        one["comments"] = [dict(at=T + HOUR - MIN, author="worker", text="頁尾要不要一起改？")]
        self.assertEqual(links.ends(one, found, None), ["鈕要用哪個顏色", "要不要一起改"])

    def test_an_answer_that_tells_the_end(self):
        for said, told in (("LAB-1 做完了", True), ("LAB-1 已經上線，網址在工單裡。", True), ("LAB-1 done. LAB-2 is still running.", True), ("LAB-2 完成了，LAB-1 還在進行。", False),
                           ("LAB-1 還沒完成，我會繼續看。", False), ("LAB-1 和 LAB-2 都開單完成，代理開始做了。", False), ("LAB-1 開好了，代理已經開始做。", False), ("LAB-1 is not done yet.", False),
                           ("I opened LAB-1.", False), ("新的頁面上線了。", True)):
            self.assertEqual(links.reports([said], "LAB-1"), told, said)
        self.assertFalse(links.reports([], "LAB-1"))

    def test_an_answer_that_tells_a_stop(self):
        for said, told in (("LAB-1 停住了：最後一次執行失敗，要我再接一次嗎？", True), ("LAB-1 failed.", True), ("LAB-1 正在做。上次的測試失敗了。", False),
                           ("LAB-1 目前沒有失敗的紀錄，還在跑。", False), ("LAB-1 上次測試失敗的地方已經修好了。", False), ("LAB-1 has not failed.", False), ("LAB-1 沒有人接手，停住了。", True), ("LAB-1 的字數上限改成 200。", False),
                           ("LAB-10 停住了", False)):
            self.assertEqual(links.halted(said, "LAB-1"), told, said)

    def test_what_an_agent_did_is_told_apart_with_the_mark_in_front(self):
        item = dict(code="LAB-1", title="Shop", url="")
        for done in (True, False):
            said = text.handled([("work", item, "It is live.", done)])
            self.assertTrue(text.reported(said) and text.reported(text.news(said)))
        self.assertFalse(text.reported(text.news("LAB-1 停住了")))

    def test_words_from_later_do_not_count(self):
        one = card("nothing", comments=[dict(at=T + HOUR, text="Opened LAB-1")])
        self.assertFalse(links.names(one, "LAB-1", T))
        self.assertTrue(links.names(one, "LAB-1", T + HOUR))

    def test_a_card_for_an_agent(self):
        """It belongs to its chat, so an issue that is opened in it does too. That it names an issue means neither that the chat was told nor who ordered it."""
        for status, hand, told in (("running", False, True), ("running", True, False)):
            one = card(status=status, hand=hand, events=[event(T + HOUR, "blocked", reason="Which colour?")])
            self.assertEqual(bool(links.spoken([one], "LAB-1", T, T + 2 * HOUR, T + HOUR + 60)), told)
            self.assertEqual(links.speaking([one], "LAB-1", T + HOUR + 60), told)
            self.assertEqual(links.pending([one], "LAB-1", T + HOUR + 60), told)
            self.assertEqual(links.opener(issue(), [one], T + HOUR), (CHAT, "opened"))
            self.assertEqual(links.opener(issue(created=T + HOUR), [one], T + 2 * HOUR), (CHAT, "only") if told else (None, "none"))

    def test_the_answer_of_the_user_is_not_what_the_agent_said(self):
        said = [dict(at=T + n, text=words) for n, words in enumerate(("Blue is cheaper.", text.ANSWERED + "A」", "BLOCKED: Today?"))]
        one = card(status="blocked", comments=said, events=[event(T + 10, "blocked", reason="Today?")])
        self.assertEqual(rules.card_says(one, rules.judge_card(one, T + HOUR)), "Today?\n\nBlue is cheaper.")
        self.assertEqual(rules.last_words(card(comments=said[:2])), "Blue is cheaper.")
        self.assertEqual(rules.card_says(dict(one, comments=said[1:]), rules.judge_card(one, T + HOUR)), "Today?")

    def test_a_card_that_asks_again(self):
        def asks(*events):
            rows = [event(T + n, what, **({} if kind is False else dict(reason=f"q{n}"))) for n, (what, kind) in enumerate(events)]
            for row, (_, kind) in zip(rows, events):
                row["data"].update({} if kind is False else dict(kind=kind))
            return rules.asked_again(card(events=rows))
        go, first, plain = ("unblocked", False), ("blocked", "needs_input"), ("blocked", None)
        for events in ([], [first], [plain], [first, go], [first, plain], [("blocked", "transient"), go, first]):      # one of them, named more closely, or no question before
            self.assertIsNone(asks(*events), events)
        for events in ([first, go, plain], [plain, go, first], [plain, go, plain], [first, go, ("blocked", "capability")], [first, go, ("block_loop_detected", "needs_input")]):
            self.assertEqual(asks(*events), "q2", events)
        self.assertEqual(asks(first, go, plain, ("claimed", False)), "q2")


class Waits(Case):
    def test_true_before_install_is_only_listed(self):
        self.ledger.set("since", T + 2 * HOUR)
        asked = issue("LAB-1", comments=[comment(T, "[WAIT-HUMAN] Which colour?")])
        halted = stopped() | dict(id="i-LAB-2", code="LAB-2")
        ended = issue("LAB-3", status="done", since=T + HOUR)
        self.cards = [card("LAB-1"), card("LAB-2"), card("LAB-3")]
        every = (asked, halted, ended)
        self.see(T + 2 * HOUR, *every)
        self.assertCountEqual(self.act(T + 2 * HOUR, *every), [("list", "ask", "LAB-1"), ("list", "stopped", "LAB-2"), ("drop", "done", "LAB-3")])

    def test_a_long_wait_is_never_said(self):
        got = []
        for n in range(3):
            at = T + 3 * n * HOUR
            one = issue(runs=[run(at)])
            self.see(at, one)
            one = issue(runs=[run(at, at + MIN)], wakeups=[wakeup(at + 3 * HOUR)])
            got += self.later(at + MIN, one)
        self.assertEqual([what for what, *_ in got], ["list", "list", "list"])

    def test_a_long_wait_that_hermes_named_is_never_said(self):
        """The report of a card has named the issue in the same chat meanwhile."""
        self.cards = [card(), card(chat=CHAT, events=[event(T + MIN, "completed", summary="LAB-1")])]
        self.assertEqual(self.later(T + MIN, issue(runs=[run(T, T + MIN)], wakeups=[wakeup(T + 5 * HOUR)])), [("list", "parked", "LAB-1")])

    def test_wait_that_is_not_worth_a_notice(self):
        for waits in ([wakeup(T + 50 * MIN)], [wakeup(None, "event")], [wakeup(None, "event"), wakeup(T + 5 * HOUR)]):
            self.quiet(T + MIN, issue(runs=[run(T, T + MIN)], wakeups=waits))

    def test_parked_card(self):
        one = card("nothing", status="scheduled", events=[event(T, "scheduled", scheduled_until=T + 5 * HOUR, reason="Shop opens")])
        found = rules.judge_card(one, T + MIN)
        self.assertEqual((found["kind"], found["until"], found["cause"]), ("parked", T + 5 * HOUR, "Shop opens"))
        self.engine.follow(one["id"], one, found, T + MIN)
        item = self.engine.due(T + rules.HOLD)[0]
        self.assertEqual(self.engine.decide_card(item, one, ["LAB-1"], T + rules.HOLD), ("list", CHAT, "card"))
        one["body"] = "Follows LAB-1"
        self.assertEqual(self.engine.decide_card(item, one, ["LAB-1"], T + rules.HOLD)[0], "drop")
        self.assertIsNone(rules.judge_card(one, T + 6 * HOUR))

    def test_blocked_card_is_told_by_hermes(self):
        one = card("nothing", status="blocked", events=[event(T, "blocked", reason="Which colour?")])
        found = rules.judge_card(one, T)
        self.assertEqual((found["kind"], found["native"], found["reason"]), ("ask", True, "Which colour?"))
        self.engine.follow(one["id"], one, found, T)
        self.assertEqual(self.engine.decide_card(self.engine.due(T + rules.HOLD)[0], one, [], T + rules.HOLD)[0], "told")
        self.assertIsNone(rules.judge_card(one | dict(events=[event(T, "blocked", reason="initial_status")]), T))
        for kind in ("unblocked", "gave_up", "claimed"):                              # answered already, and stopped for another reason
            self.assertIsNone(rules.judge_card(one | dict(events=one["events"] + [event(T + 1, kind)]), T + 2))
        self.assertEqual(rules.judge_card(one | dict(events=one["events"] + [event(T + 1, "commented")]), T + 2)["kind"], "ask")


class Memory(Case):
    def test_reopened(self):
        one = issue(comments=[comment(T, "[WAIT-HUMAN] 哪個顏色？")])
        self.ledger.set("since", T - HOUR)
        self.assertEqual(self.later(T, one), [("say", "ask", "LAB-1")])
        self.ledger.save("notices", id=1, chat=CHAT, text="x", made=T + rules.HOLD)
        before = self.ledger.open_items()
        self.ledger.close()
        self.ledger = ledger.Ledger(self.path)
        self.engine = engine.Engine(self.ledger, ME)
        self.assertEqual(self.ledger.open_items(), before)
        self.assertEqual((before[0]["chat"], before[0]["detail"]["kind"]), (CHAT, "ask"))
        self.assertEqual(self.ledger.get("since"), T - HOUR)
        self.assertEqual(self.ledger.one("SELECT made FROM notices")["made"], T + rules.HOLD)
        self.quiet(T + HOUR, one)

    def test_failed_write_leaves_nothing(self):
        with self.assertRaises(ValueError), self.ledger.write():
            self.ledger.set("x", 1)
            raise ValueError
        self.assertIsNone(self.ledger.get("x"))
        with self.ledger.write():
            self.ledger.set("x", 1)
        self.assertEqual(self.ledger.get("x"), 1)


if __name__ == "__main__":
    unittest.main()
