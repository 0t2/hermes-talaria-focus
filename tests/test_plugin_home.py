import sys; from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest

from talaria_focus import links, multica, rules
from tests.test_plugin_rules import CHAT, HOUR, ME, MIN, OTHER, T, Case, card, comment, issue, run, wakeup

LATE = T + 3 * HOUR


class HomeTest(unittest.TestCase):
    def test_reads_only_a_whole_address(self):
        self.assertEqual(multica.home(dict(metadata=dict(hermes_chat="default/local-1"))), dict(profile="default", chat_id="local-1"))
        for bad in (None, {}, dict(hermes_chat=5), dict(hermes_chat="local-1"), dict(hermes_chat="a/b/c"), dict(hermes_chat="--x y/z")):
            self.assertIsNone(multica.home(dict(metadata=bad)))

    def test_comes_before_the_cards_and_holds_for_what_is_below(self):
        top = issue(home=OTHER)
        self.assertEqual(links.opener(top, [card(chat=CHAT)], T + 60), (OTHER, "opened"))
        self.assertEqual(links.opener(issue("LAB-2", parent=top["id"]), [], T + 60, [top]), (OTHER, "parent"))
        self.assertEqual(links.opener(issue(), [card(chat=CHAT)], T + 60)[0], CHAT)


class SilentTest(Case):
    def find(self, top, *rest, now=LATE):
        return rules.silent(top, {i["id"]: i for i in (top, *rest)}, now, ME)

    def top(self, **more):
        return issue(**(dict(home=CHAT, runs=[run(T, T + 60)]) | more))

    def test_nothing_moves(self):
        found = self.find(self.top())
        self.assertEqual((found["cause"], found["since"]), ("silent", T + 60 + rules.SILENT))
        self.assertIsNone(self.find(self.top(), now=T + HOUR))
        self.assertIsNone(self.find(self.top(home=None)))
        self.assertIsNone(self.find(self.top(status="backlog")))

    def test_work_below_counts(self):
        top = self.top()
        self.assertIsNone(self.find(top, issue("LAB-2", parent=top["id"], runs=[run(T + 100)])))
        self.assertIsNone(self.find(top, issue("LAB-2", parent=top["id"], status="done", since=LATE - MIN)))
        self.assertTrue(self.find(top, issue("LAB-2", parent=top["id"], status="done")))
        self.assertTrue(self.find(top, issue("LAB-2", parent=top["id"], status="backlog")))

    def test_a_question_below_is_told_by_itself(self):
        top = self.top()
        self.assertIsNone(self.find(top, issue("LAB-2", parent=top["id"], status="blocked", comments=[comment(T + 5, "[WAIT-HUMAN] A or B?")])))

    def test_waits_for_somebody_else(self):
        """Another order, a colleague, or a question card for another person: believed for a day."""
        top, card = self.top(), comment(T + 5, "[@Ben](mention://member/m-ben) A or B?", card="open")
        below = lambda **more: (top, issue("LAB-2", parent=top["id"], **more))
        for waits in ((self.top(blockers=["LAB-99"]),), below(blockers=["LAB-99"]), below(assignee=dict(type="member", id="m-ben")), below(comments=[card])):
            self.assertIsNone(self.find(*waits))
            self.assertTrue(self.find(*waits, now=T + 25 * HOUR))
        self.assertTrue(self.find(top, issue("LAB-2", parent=top["id"], blockers=["LAB-3"]), issue("LAB-3", parent=top["id"])))      # they only wait for each other
        self.assertTrue(self.find(*below(comments=[card | dict(card="closed")])))
        self.assertTrue(self.find(self.top(assignee=dict(type="member", id=ME["id"]))))     # the user keeps the order, agents do the work

    def test_who_goes_on(self):
        squad = dict(assignee=dict(type="squad", id="s-1"), leader="a-9")
        for more, who in ((dict(lead="a-7"), "a-7"), ({}, "a-1"), (dict(runs=[]), "a-1"), (dict(squad, runs=[]), "a-9"), (dict(squad, runs=[], lead="a-7"), "a-7")):
            self.assertEqual(self.find(self.top(**more))["run"]["agent"], who)
        self.assertIsNone(self.find(self.top(runs=[], assignee=dict(type="squad", id="s-1"))))

    def test_wakeups(self):
        self.assertIsNone(self.find(self.top(wakeups=[wakeup(LATE + 60)])))
        waits = self.top(wakeups=[wakeup(kind="event")])
        self.assertIsNone(self.find(waits))
        self.assertTrue(self.find(waits, now=T + 25 * HOUR))

    def test_told_once_in_the_chat_on_the_issue(self):
        top, self.cards = self.top(), []
        self.ledger.set("since", T)
        def see(now):
            self.engine.follow(top["id"], top, rules.judge(top, now, ME) or self.find(top, now=now), now)
            return self.act(now, top)
        self.assertEqual(see(LATE), [("say", "stopped", "LAB-1")])
        self.assertEqual(self.ledger.one("SELECT * FROM items")["chat"], CHAT)
        self.assertEqual(see(LATE + HOUR), [])


if __name__ == "__main__":
    unittest.main()
