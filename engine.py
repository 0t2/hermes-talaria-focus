"""Turns findings into the few things worth doing: say it in a chat, list it, continue it, or take it off the list.

Everything here works on plain records and the ledger, so the same code runs live and over old records.
"""
import re

from . import links, rules

RESTARTS = 3            # automatic restarts per issue in 24 hours
DAY = 86400
GAP = 65                # the phone app drops a second message in one chat within a minute
LATE = 3600             # a card may name the issue it opened only when it ends
WAITING = ("ask", "look")
KNOWN = ("sent", "told", "listed")              # the chat was told, or the list shows it


def stem(title):
    """The start of a title up to its first number, without leading tags."""
    title = re.sub(r"^\s*(?:[\[【（(][^\]】）)]*[\]】）)]\s*)+", "", title)
    return re.sub(r"[\s\W_]+", "", re.split(r"\d", title, maxsplit=1)[0]).lower()


def batch(issue, issues):
    """The issues opened together with this one from the same list. Only the end of the whole list is news."""
    start = stem(issue["title"])
    alike = [i for i in issues if i["id"] != issue["id"] and abs(i["created"] - issue["created"]) <= 600 and stem(i["title"]) == start]
    return alike if len(start) > 2 and len(alike) >= 3 else []


class Engine:
    def __init__(self, ledger, me, restart=True):
        self.ledger, self.me, self.restart = ledger, me, restart

    # What an issue or a card says now, against what is already on the list

    def follow(self, ref, record, finding, now):
        """Keep one open item for each matter of this issue or card, and close the ones that no longer hold."""
        held = self.ledger.open_items(ref)
        found = [(one, next((i for i in held if self.same(i, one, record)), None)) for one in rules.parts(finding)]
        closed = [i for i in held if not any(i is kept for _, kept in found)]
        for item in closed:
            self.close(item, now, "never said" if item["state"] == "new" else "moved on")
        for one, kept in found:
            self.keep(ref, record, {k: v for k, v in one.items() if k != "ask"}, kept, now)
        return closed

    def keep(self, ref, record, finding, kept, now):
        """`kept` is the open item this finding belongs to, if there is one."""
        if finding["kind"] in WAITING:
            finding["ends"] = links.ends(record, finding, self.me)
        if kept:
            detail = dict(finding, **{k: kept["detail"][k] for k in ("why", "batch", "again", "back", "left", "second") if k in kept["detail"]})     # why it could not go on, what it belongs to, since when it is open again, when an agent gave it back and what it wrote or asked
            for name in ("again", "back"):
                if detail.get(name, 0) < finding.get("at", 0):  # something else was asked by now
                    detail.pop(name, None)
            if "back" not in detail:
                detail.pop("left", None)
                detail.pop("second", None)
            if kept["detail"] != detail:
                self.ledger.save("items", key=kept["key"], detail=detail, kind=finding["kind"] if kept["state"] == "new" else kept["kind"])
        else:
            key = f"{'ask' if finding['kind'] in WAITING else finding['kind']}:{ref}:{finding['source']}"
            row = "SELECT *, (SELECT woken FROM notices WHERE id=notice) AS heard FROM items WHERE "
            # After a status change the same question may count from another of its messages. A card has only the one.
            past = self.ledger.rows(row + "ref=? AND state='closed' AND kind IN ('ask','look') ORDER BY closed DESC", ref) if finding["kind"] in WAITING and finding.get("comment") else ()
            old = next((i for i in past if (i["shown"] or {}).get("comment") == finding["comment"]), None) or self.ledger.one(row + "key=?", key)
            key = old["key"] if old else key
            # Also when the user was through with the one before, without a word on the issue: what was asked there since then is news.
            newer = bool(old and old["closed"]) and (finding.get("at", 0) > old["closed"] or self.unseen(dict(old, detail=finding)))
            if old and old["why"] == "expired" and not newer:   # the user was told that it is over, and now it is not
                finding["again"] = old["closed"]
            if not old or old["why"] in ("never said", "expired") or newer and old["why"] != "moved on" or old["why"] == "moved on" and (
                    old["was"] == "restarted" or old["was"] == "sent" and not old["heard"]):
                self.ledger.save("items", key=key, ref=ref, kind=finding["kind"], code=finding["code"], title=record["title"], url=record.get("url") or "", notice=None,
                                 since=finding["at"] if newer else finding["since"], seen=now, state="new", detail=finding, closed=None, why=None)
            elif old["why"] == "moved on" and old["was"]:       # told once, gone for a while and true again: back on the list without a word
                self.ledger.save("items", key=key, state=old["was"], detail=finding, closed=None, why=None)

    def same(self, item, finding, record):
        old = item["detail"]
        # The same words may be a question first and something to look at after the status has changed.
        pair = old["kind"] in WAITING and finding["kind"] in WAITING
        if old.get("cause") == finding.get("cause") == "silent":       # a turn may know less of what is below it than the worker
            return True
        if old["source"] == finding["source"] and (pair or old["kind"] == finding["kind"]):
            return True
        # After a status change the older question may be too old to count. What the chat was told last is still the same matter.
        shown = (item["shown"] or {}).get("comment")
        if pair and (finding["source"] in (old.get("comment"), shown) or shown and shown == finding.get("comment")):
            return True
        # Another message about the same preview, with no word from the user in between, is not news.
        return bool(pair and old.get("preview") and old["preview"] == finding.get("preview") and not rules.answered(record, old["since"], self.me["id"]))

    def unseen(self, item):
        """The chat was told or the list showed it, and since then something else was asked on the same issue."""
        now, then = item["detail"], item["shown"] or {}
        same = now.get("gist") == then.get("gist") or now.get("preview") and now["preview"] == then.get("preview") and not now.get("asks")
        return bool(item["kind"] in WAITING and then.get("comment") and now.get("comment") and now["comment"] != then["comment"] and not same)

    def close(self, item, now, why):
        self.ledger.save("items", key=item["key"], state="closed", was=item["state"], closed=now, why=why)

    def alike(self, item, issues):
        """The ids of the other issues of its batch. They are remembered, because closed issues are only listed for a day."""
        one = item["ref"]
        for known in [item, *self.ledger.rows("SELECT ref, detail FROM items WHERE kind='done' AND detail LIKE ?", f'%"{one}"%')]:
            group = known["detail"].get("batch") or ()
            if known is item and group or one in group:
                return [i for i in (*group, known["ref"]) if i != one]
        return [i["id"] for i in batch(issues[one], issues.values())] if one in issues else []

    def waits(self, item, issues):
        """Finished, while others of its batch are not: the ids of all others. Only the end of the whole list is news."""
        alike = self.alike(item, issues) if item["kind"] == "done" else []
        return alike if any(i in issues and issues[i]["status"] not in rules.CLOSED for i in alike) else []

    # What to do with an item that has lasted

    def due(self, now):
        """What has lasted long enough, and questions that followed one that is known already."""
        return [i for i in self.ledger.open_items() if now >= i["detail"].get("wait", 0) and (
            i["state"] == "new" and now >= i["since"] + rules.HOLD
            or i["state"] in KNOWN and self.unseen(i) and now >= i["detail"]["at"] + rules.HOLD)]

    def unlinked(self, now):
        """Listed only because no chat was found yet, or because nobody could find out whether it hears us."""
        oldest = max(self.ledger.get("since", 0), now - LATE)
        return [i for i in self.ledger.open_items() if i["state"] == "listed" and (i["how"] == "unsure" or i["how"] in ("none", "several") and i["since"] > oldest)]

    def decide(self, item, issue, issues, cards, now):
        """(what, chat, how). what: say, list, told, restart, drop or wait. told: Hermes spoke about it, so look what it said."""
        parents, up = [], issue["parent"]
        while up in issues and len(parents) < 4:
            parents.append(issues[up])
            up = issues[up]["parent"]
        chat, how = links.opener(issue, cards, now, parents)
        spoke = links.spoken(cards, issue["code"], item["since"] - 60, item["since"] + rules.HOLD, now)
        if item["kind"] == "done":
            if issue["parent"] or links.pending(cards, issue["code"], now):
                return "drop", chat, how
            if self.waits(item, issues):
                return "wait", chat, how
            order = sorted([issue, *(issues[i] for i in self.alike(item, issues) if i in issues)], key=lambda i: (i["since"], i["id"]))
            if now < order[-1]["since"] + rules.HOLD:
                return "wait", chat, how
            # The last finished one speaks for the whole batch. When the user ended the batch, they know.
            if order[-1]["mover"] == "member" or issue is not [i for i in order if i["status"] == "done"][-1]:
                return "drop", chat, how
            if spoke:
                return "told", chat, how
        elif item["kind"] != "stopped" and chat and (item["kind"] == "look" and spoke or links.key(chat) in spoke):
            return "told", chat, how
        if item["since"] < self.ledger.get("since", 0):
            return "drop" if item["kind"] == "done" else "list", chat, how
        if item["kind"] == "stopped" and item["detail"]["cause"] in rules.LIMITS and self.restart:
            tried = [r["key"] for r in self.ledger.rows("SELECT key FROM restarts WHERE ref=? AND at>?", item["ref"], now - DAY)]
            if len(tried) < RESTARTS and item["key"] not in tried:
                return "restart", chat, how
        if item["kind"] == "stopped" and links.key(chat) in spoke:
            return "told", chat, how
        return self.speak(item, chat, now), chat, how

    def decide_card(self, item, card, open_codes, now):
        """A parked card is news unless it only follows an issue, which is reported by itself."""
        if card.get("hand"):                                    # here an agent asks the user, and Hermes does not say it
            asks = item["kind"] == "ask" and item["since"] >= self.ledger.get("since", 0)
            return self.speak(item, card["chat"], now) if asks else "list", card["chat"], "card"
        if item["detail"].get("native"):
            return "told" if card["chat"] else "list", card["chat"], "card"
        if any(links.names(card, code, now) for code in open_codes):
            return "drop", card["chat"], "card"
        if item["since"] < self.ledger.get("since", 0):
            return "list", card["chat"], "card"
        return self.speak(item, card["chat"], now), card["chat"], "card"

    def speak(self, item, chat, now):
        if not chat:
            return "list"
        # A wait is announced once, not at every timer.
        if item["kind"] == "parked" and self.ledger.one("SELECT key FROM items WHERE ref=? AND kind='parked' AND key<>? AND state<>'new' AND IFNULL(why,'')<>'never said' AND since>?",
                                                       item["ref"], item["key"], now - DAY):
            return "list"
        return "say"
