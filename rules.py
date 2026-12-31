"""Decides what needs the user. Plain records in, findings out. No reading, no writing, no clock.

An issue is a dict: id, code, title, url, status, since, mover, created, assignee{type,id}, parent, blockers[], children[],
moves[{at,by,name,to}], comments[{id,at,who,by,name,text,parent,card}], handoffs[{id,at,by,kind,reason,to,comment}],
runs[{id,agent,runtime,at,ended,state,reason,leader,trigger[]}], wakeups[{id,kind,next,expires}].
Lists are in time order and times are Unix seconds. `me` is {id, name}: the person who owns the Multica sign-in.
`creator`: the member who opened the issue, "" when an agent did, None when nobody knows. `lead`: the agent that leads its project for the user.
`leader`: the agent that leads the squad which has it. `home`: the chat that ordered it, {profile, chat_id}, as written on the issue. All of these may be missing.
`card` is only there when the comment is a question card, with options to click: "open", or "closed" once it was answered or dismissed.
"""
import hashlib
import re

from .text import ANSWERED

HOLD = 300      # many of these states end by themselves within minutes
PATIENCE = 370  # by then it is said even if Hermes may be about to say it
LEAD = 900      # a question and the status change land in either order
LONG = 3600     # a planned wait longer than this is worth a line on the board
SILENT = 7200   # an order from a chat in which nothing at all has moved for so long
TRUST = 86400   # a wait without a time is believed for so long
LINGER = 1800   # agents that still work on the issue may change a preview, but it is not held back longer than this
NEVER = 1e11    # no such limit: a question that a run may still settle
CLOSED = ("done", "cancelled")
HELD = ("blocked", "in_review")         # the status itself says that a person has to act
LIMITS = ("daily_limit", "round_limit")
GO_ON = "請接續你手上的這一步。"
OWN = re.compile(r"(?:\[@[^\]\n]*\]\(mention://agent/[^)\s]+\) )+" + GO_ON)        # should the sentence ever change, the old one stays in here
URL = re.compile(r"https://[^\s<>\"`\[\]()，。、；：！？（）「」『』【】《》*]+")
CODE_HOST = re.compile(r"/(?:pulls?|commit|tree|blob|compare|actions|merge_requests)(?:/|$)|/issues/|/docs/")
CHOICE = re.compile(r"(?m)^[ \t]*[-*]?[ \t]*\**(?:(?:回覆?|reply)[ \t]*[「*]*([A-Z]|[0-9])\b|([①-⑨])).*$", re.I)
MARK = re.compile(r"(?m)^[\s>*_#-]*\[WAIT-HUMAN\]", re.I)
NOT = r"(?<![不用無免])(?<![不毋無][必須需])(?<!不需要)(?<!不再)"       # "no need to wait for ..."
ASKED = ("blocked", "block_loop_detected", "scheduled")
MOVED = ("unblocked", "gave_up", "claimed", "completed", "review_requested", "review_reopened", "changes_requested", "promoted", "promoted_manual", "specified", "archived")
MEMBER = re.compile(r"mention://member/([^)\s]+)")
TAGS = re.compile(r"^(?:\s|/note\b|\[(?!WAIT-HUMAN\])[^\]\n]*\](?!\()|[#>*_-])*", re.I)


def opening(text):
    """The first paragraph without its leading tags."""
    return re.split(r"\n\s*\n", TAGS.sub("", text.strip(), count=1), maxsplit=1)[0]


def preview(text):
    return next((u.rstrip(".,;:!?'|") for u in URL.findall(text) if not CODE_HOST.search(u)), "")


def gist(text):
    """The bare words, to tell whether the same thing was only said again."""
    return hashlib.sha256(re.sub(r"[\W_]+", "", URL.sub("", text)).lower().encode()).hexdigest()[:16]


def again(text, newer):
    """The newer one says the same once more, or only shows the same preview."""
    return gist(text) == gist(newer) or bool(preview(text)) and preview(text) == preview(newer) and not asks(newer)


def asks(text):
    """Reads like a question and not only like a report."""
    return bool(re.search(r"[?？]", URL.sub("", text))) or len(CHOICE.findall(text)) > 1


def asking(text):
    """What a text asks: its questions and choices, or its first paragraph when it holds neither."""
    text = URL.sub(" ", text)
    found = re.findall(r"[^。！？!?\n]*[?？]", text) + ([m[0] for m in CHOICE.finditer(text)] if len(CHOICE.findall(text)) > 1 else [])
    return found or [opening(text)]


def card_says(card, found):
    """What a card asks: the reason, and the worker's last remark before it. Nearly every question is explained there."""
    reason = found.get("reason") or found.get("cause") or ""
    near = [c["text"] for c in card["comments"] if found["since"] - 900 <= c["at"] <= found["since"] + 5 and not c["text"].startswith(("BLOCKED:", "SCHEDULED:", ANSWERED))]
    return "\n\n".join(p for p in (reason, near[-1] if near and near[-1].strip() != reason.strip() else "") if p)


def outcome(card):
    """What the agent wrote when it finished a card."""
    # The summary of an earlier run is what it asked.
    said = [r["summary"] for r in card["runs"][-1:]] + [card["result"]] + [e["data"].get("summary") for e in card["events"] if e["kind"] == "completed"]
    return next((s for s in said if s and s.strip()), "")


def asked_again(card):
    """What a card asks for the second time, or None. Hermes itself counts only blocks of the same kind, and an agent may leave the kind out."""
    asked = moved = False
    for e in card["events"]:
        if e["kind"] == "block_loop_detected" or e["kind"] == "blocked" and asked and moved:
            return e["data"].get("reason") or ""
        if e["kind"] == "blocked" and e["data"].get("reason") != "initial_status" and (e["data"].get("kind") or "needs_input") == "needs_input":
            asked = True
        moved = asked and (moved or e["kind"] in MOVED)
    return None


def last_words(card):
    """The last thing the agent wrote on a card that it did not finish: a remark, why it stopped, or the end of a run."""
    said = [(c["at"], re.sub(r"^(?:BLOCKED|SCHEDULED):\s*", "", c["text"])) for c in card["comments"] if not c["text"].startswith(ANSWERED)]
    said += [(r["ended"], r["summary"]) for r in card["runs"] if r["ended"]]
    return next((s for _, s in sorted(said, key=lambda one: one[0])[::-1] if s.strip()), "")


def own(comment):
    """Written by Focus to let work go on, with the user's sign-in. It is no word from the user."""
    return comment["who"] == "member" and bool(OWN.fullmatch(comment["text"].strip()))


def card_for(comment, issue, me):
    """This question card is for the user. Multica sends it to whom it mentions, else to whom it replies to, else to whom the issue belongs."""
    named = MEMBER.findall(comment["text"])
    if named:
        return me["id"] in named
    above = next((c["by"] for c in issue["comments"] if c["id"] == comment["parent"] and c["who"] == "member"), "")
    owner = issue["assignee"]["id"] if issue["assignee"]["type"] == "member" else issue.get("creator")
    return (above or owner or me["id"]) == me["id"]


def addressed(comment, issue, me):
    """How plainly this comment speaks to the user: 2 asks outright, 1 mentions them in passing, 0 not at all."""
    if comment["who"] != "agent" or comment.get("card") == "closed":
        return 0
    if comment.get("card"):
        return 2 if card_for(comment, issue, me) else 0
    text, first, name = comment["text"], opening(comment["text"]), re.escape(me["name"]) if me["name"] else "(?!)"
    held = issue["status"] in HELD
    if (re.match(r"\[WAIT-HUMAN\]", first, re.I) or held and MARK.search(text)
            or re.match(r"(?:等|請|需要)\s*\[?@?(?:" + name + r"|使用者|本人" + ("|你" if held else "") + ")", first, re.I)
            or "mention://member/" + me["id"] in text and (held or asks(text) or preview(text))
            or any(h["kind"] == "human" and h["to"] == me["id"] and h["comment"] == comment["id"] for h in issue["handoffs"])):
        return 2
    # Agents hand a part of the work in to the agent above them. What it says about the user there is for that one to weigh.
    if issue["parent"] and issue.get("creator") == "" and issue["status"] == "in_review":
        return 0
    passing = re.search(NOT + r"(?:等|請|需要|待|(?<![已經])由)\s*\[?@?" + name, text, re.I)
    return 1 if passing and not issue["blockers"] and not issue["children"] else 0


def answered(issue, at, by=""):
    """Someone with the user's sign-in wrote after this moment. Focus's own comments and plain notes do not count.
    A question to the user is answered only by them (`by`). Stopped work may be taken over by anyone."""
    return any(c["at"] > at and c["who"] == "member" and (not by or c["by"] == by) and not own(c) and not c["text"].lstrip().startswith("/note")
               for c in issue["comments"])


def relayed(issue, comment):
    """The project's lead agent wrote on the issue after this question, and the issue has left its held status since then. The user
    decided in the chat with the lead, which passed it on. The lead's words alone may only ask how it goes."""
    lead, moves = issue.get("lead"), issue.get("moves") or []
    return (bool(lead) and comment["by"] != lead and issue["status"] not in HELD
            and any(c["by"] == lead and c["at"] > comment["at"] for c in issue["comments"])
            and any(a["to"] in HELD and b["to"] not in HELD and b["at"] > comment["at"] for a, b in zip(moves, moves[1:])))


def went_on(issue, hand):
    """A run after the hand-off that carries the work on. Its leader's own plain runs do not, unless Focus started them,
    and neither does a run that older comments had already put in line when a limit was reached."""
    ours = {c["id"] for c in issue["comments"] if own(c)}
    old = {c["id"] for c in issue["comments"] if c["at"] <= hand["at"]} if hand["reason"] in LIMITS else set()
    return any(r["at"] > hand["at"] and (not r["leader"] or ours & set(r["trigger"])) and not (r["trigger"] and old.issuperset(r["trigger"])) for r in issue["runs"])


def said_since(rows):
    """When the last of these comments was first said. Said again, it has been waiting since the first time."""
    at = rows[-1]["at"]
    for c in reversed(rows):
        if not again(c["text"], rows[-1]["text"]):
            break
        at = c["at"]
    return at


def request(issue, me):
    """The open question to the user, or None."""
    held = issue["status"] in HELD
    rows = [c for c in issue["comments"] if not held or c["at"] >= issue["since"] - LEAD]
    found = [c for c in rows if addressed(c, issue, me) >= (1 if held else 2)]
    if held and not found:                  # asked outright long before the status followed, and nobody has answered yet
        found = [c for c in issue["comments"] if addressed(c, issue, me) == 2]
    found = [c for c in found if not relayed(issue, c)]
    if not found or answered(issue, found[-1]["at"], me["id"]):
        return None
    if not held and issue["mover"] == "member" and issue["since"] > found[-1]["at"]:       # settled by moving the issue on
        return None
    still = [c for c in found if not answered(issue, c["at"], me["id"])]
    # A later remark that only mentions the user asks nothing new.
    news = [c for c in still if addressed(c, issue, me) == 2 or asks(c["text"]) or preview(c["text"])] or still[-1:]
    return dict(first=still[0], last=news[-1], asked=said_since(news), since=max(still[0]["at"], issue["since"]) if held else still[0]["at"])


def busy(issue):
    return any(r["state"] == "live" for r in issue["runs"])


def last_run(issue):
    ended = [r for r in issue["runs"] if r["ended"]]
    return max(ended, key=lambda r: r["ended"]) if ended else None


def cause(run):
    return "quota" if "quota" in run["reason"] else "offline" if re.search("offline|reconnect", run["reason"]) else "failed"


def stop(issue):
    """Nothing runs, nothing is planned, and the record says why it ended. None when it does not."""
    if issue["status"] in CLOSED or busy(issue) or issue["blockers"] or issue["children"] or issue["assignee"]["type"] not in ("agent", "squad"):
        return None
    end = last_run(issue)
    if not end:
        return None
    # A member may still write to its leader after the limit. Those plain replies hand nothing on.
    hand = next((h for h in reversed(issue["handoffs"]) if h["kind"] != "leader" or h["reason"]), None)
    if (hand and hand["reason"] in LIMITS + ("run_failed",) and not answered(issue, hand["at"]) and not went_on(issue, hand)
            and not (issue["status"] in HELD and issue["since"] > hand["at"])):                     # the leader finished it alone
        if hand["reason"] in LIMITS:
            return dict(cause=hand["reason"], since=max(end["ended"], hand["at"]), source=hand["id"], comment=hand["comment"], hand=hand)
        failed = next((r for r in reversed(issue["runs"]) if r["state"] == "failed" and r["agent"] == hand["by"] and r["at"] < hand["at"]), None)
        if failed:                                                                                 # its leader looked and left it there
            return dict(cause=cause(failed), since=max(end["ended"], hand["at"]), source=failed["id"], comment=(failed["trigger"] or [""])[0], run=failed)
    if end["state"] == "failed" and not answered(issue, end["ended"]):
        return dict(cause=cause(end), since=end["ended"], source=end["id"], comment=(end["trigger"] or [""])[0], run=end)
    return None


def below(issue, issues):
    """The issues under this one, at any depth."""
    out, level = {}, {issue["id"]}
    while level:
        level = {i for i, r in issues.items() if r["parent"] in level and i not in out and i != issue["id"]}
        out |= {i: issues[i] for i in level}
    return list(out.values())


def moved(issue):
    """The last time anything happened on it."""
    return max(at for at in (issue["created"], issue["since"], *(c["at"] for c in issue["comments"]), *(h["at"] for h in issue["handoffs"]),
                             *(x for r in issue["runs"] for x in (r["at"], r["ended"]))) if at)


def elsewhere(issue, tree):
    """It waits for somebody who is not an agent of this order: an issue outside of it, a person who has it, or the answer to a question card."""
    codes, cards = {i["code"] for i in tree}, [c["at"] for c in issue["comments"] if c.get("card") == "open"]
    return (any(b not in codes for b in issue["blockers"]) or issue is not tree[0] and issue["assignee"]["type"] == "member"
            or bool(cards) and not answered(issue, max(cards)))


def handed_in(issue):
    """What agents wrote on the issue after everybody else's last word. Nothing when that word was a click on a question card, or when a card still waits for one."""
    out = []
    for c in reversed(issue["comments"]):
        if c["who"] not in ("agent", "member") or own(c) or not c["text"].strip() or c["text"].lstrip().startswith("/note"):
            continue
        if c["who"] == "member" or c.get("card"):
            break
        out.append(c)
    return out[::-1]


def silent(issue, issues, now, me):
    """An order from a chat (`home`) that is still open, while nothing under it runs, asks, has stopped with a reason or is planned.
    In review, with an agent's word as the last one, it is there to be looked at. Otherwise it has stopped once it was silent for long.
    Only the order itself is reported, once for each silence."""
    if not issue.get("home") or issue["status"] in CLOSED + ("backlog",):
        return None
    tree = [issue, *below(issue, issues)]
    last = max(map(moved, tree))
    still, said = [i for i in tree if i["status"] not in CLOSED], handed_in(issue) if issue["status"] == "in_review" else []
    if now < last + SILENT and not said or any(busy(i) or judge(i, now, me) or any(w["next"] and w["next"] > now for w in i["wakeups"]) for i in still):
        return None
    # What waits for an event or for somebody else has no time to tell. It is believed for a day.
    if now < last + TRUST and any(elsewhere(i, tree) or any(not w["next"] and now < (w["expires"] or NEVER) for w in i["wakeups"]) for i in still):
        return None
    if said:                                    # like a question to the user, but any movement below it may still change it
        words = said[-1]["text"]
        return dict(kind="look", issue=issue["id"], code=issue["code"], since=last, source=said[0]["id"], comment=said[-1]["id"], at=said_since(said),
                    preview=preview(words), gist=gist(words), asks=asks(words), wait=last + HOLD)
    end, whose = last_run(issue), issue["assignee"]
    who = issue.get("lead") or end and end["agent"] or (whose["id"] if whose["type"] == "agent" else issue.get("leader"))
    return dict(kind="stopped", cause="silent", issue=issue["id"], code=issue["code"], since=last + SILENT, source=f"silent:{int(last)}", comment="",
                run=dict(end or {}, agent=who)) if who else None


def parts(finding):
    """The matters in a finding. There are two when work stopped although a question is open."""
    return [f for f in (finding, (finding or {}).get("ask")) if f]


def judge(issue, now, me):
    """What this issue needs from the user now, or None. `since` is when it became true."""
    def found(kind, since, **more):
        return dict(kind=kind, issue=issue["id"], code=issue["code"], since=since, **more)
    if issue["status"] == "cancelled":
        return None
    if issue["status"] == "done":
        # Whoever closed it with the user's own sign-in was the user, or a chat doing what the user just said.
        return None if issue["mover"] == "member" else found("done", issue["since"], source=str(int(issue["since"])), part=bool(issue["parent"]))
    ask, halted = request(issue, me), stop(issue)
    # The comment that was stopped may also mention the user. The work still has to go on first.
    if halted and halted["cause"] in LIMITS and not issue["wakeups"] and (not ask or ask["last"]["id"] == halted["comment"]):
        ask = None
    if ask:
        held, said, link = issue["status"] in HELD, ask["last"]["text"], preview(ask["last"]["text"])
        clicks = bool(ask["last"].get("card"))                  # always a question, also without a question mark, and no run can settle it
        kind = "ask" if clicks else ("ask" if issue["status"] == "blocked" or len(CHOICE.findall(said)) > 1 else "look") if held else "look" if link and not asks(said) else "ask"
        # As long as a run may still settle it, it stays what it is, but nobody is called for it.
        wait = not clicks and busy(issue) and (not held or issue["status"] == "blocked" and addressed(ask["last"], issue, me) < 2) and (NEVER if held or not link else ask["asked"] + LINGER)
        question = found(kind, ask["since"], source=ask["first"]["id"], comment=ask["last"]["id"], at=ask["asked"], preview=link, gist=gist(said), asks=clicks or asks(said), **({"wait": wait} if wait else {}))
        # The agents asked for a look and handed the work on, or tried to. What stopped them there is a matter of its own.
        if halted and not issue["wakeups"] and kind == "look" and not held and any(
                (not h["reason"] and h["kind"] not in ("leader", "human") or h["id"] == halted["source"]) and h["at"] > ask["last"]["at"] and h["comment"] != ask["last"]["id"]
                for h in issue["handoffs"]):
            return found("stopped", ask=question, **halted)
        return question
    if halted and not issue["wakeups"]:
        return found("stopped", **halted)
    if not busy(issue) and issue["status"] not in ("blocked", "in_review") and not issue["children"] and not issue["blockers"]:
        end, times = last_run(issue), [w["next"] for w in issue["wakeups"]]
        # A wakeup that waits for an event has no time to tell.
        if end and times and all(times) and min(times) - end["ended"] > LONG and min(times) > now:
            return found("parked", end["ended"], source=issue["wakeups"][0]["id"], until=min(times), cause=halted["cause"] if halted else "")
    return None


def judge_card(card, now):
    """The same question for a Hermes card. Hermes reports a blocked card itself and says nothing about a parked one."""
    def found(kind, event, **more):
        return dict(kind=kind, card=card["id"], board=card["board"], code=card["id"], since=event["at"], source=str(event["id"]), **more)
    last = next((e for e in reversed(card["events"]) if e["at"] <= now and e["kind"] in ASKED + MOVED), None)
    if not last or last["kind"] in MOVED:                   # stopped for another reason, or going on
        return None
    if card["status"] in ("blocked", "triage") and last["kind"] != "scheduled" and last["data"].get("reason") != "initial_status":
        return found("ask", last, native=True, needs=last["data"].get("kind") or "", twice=last["kind"] == "block_loop_detected", reason=last["data"].get("reason") or "")
    until = last["data"].get("scheduled_until")
    if card["status"] == "scheduled" and until and until - last["at"] > LONG and until > now:
        return found("parked", last, until=until, cause=last["data"].get("reason") or "")
    return None
