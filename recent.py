"""What happened lately on Multica, as pages for the Talaria apps. Plain records in, page bodies out. No reading, no writing, no clock.

A row is what is kept of one issue: id, code, title, url, parent, state, at (the last step), steps[{at,kind,by,text}],
links[{at,url}], card, chat.
state is stuck, doing, done, or "" for work that has not begun. Only issues with no other known one above them are shown. The steps of
the ones below join theirs.
"""
import json
import re
import zlib
from urllib.parse import urlsplit

from . import rules, text

PAGES, MOST = 8, 100_000        # a page is one argument of a command, and Linux takes no longer one than 128 KiB
KEEP = 7 * 86400                # finished work is shown this long
ROUND = 600                     # the time of the last reading moves in steps, as each one rewrites a page
STEPS, WORDS, NAME = 12, 240, 60
LINKS, LONG = 5, 500


def short(said, room=WORDS):
    """A link is left out rather than cut."""
    if len(said) <= room:
        return said
    link = next((m for m in re.finditer(r"https?://\S+", said) if m.start() < room - 1 < m.end()), None)
    return said[:link.start() if link else room - 1].rstrip() + "…"


def waits(item, now):
    """This open item needs a person now. A question that a live run may still settle does not, and neither does stopped work
    that Focus has let go on, or that may recover by itself within minutes. A planned wait goes on by itself."""
    if item["kind"] in ("ask", "look"):
        return now >= item["detail"].get("wait", 0)
    return item["kind"] == "stopped" and item["state"] != "restarted" and (item["state"] != "new" or now >= item["since"] + rules.HOLD)


def state(issue, items, now):
    """An issue in review that asks nobody anything is still with the agents. One that is blocked goes on as soon as a run works on it again."""
    status = issue["status"]
    if status == "done":
        return "done"
    if any(waits(i, now) for i in items) or status == "blocked" and not rules.busy(issue):
        return "stuck"
    return "" if status == "backlog" and not rules.busy(issue) or status == "todo" and not issue["runs"] else "doing"


def steps(issue, asked, names, me):
    """The course of one issue, oldest first. `asked`: the comments that wait for the user."""
    out, given, heard = [dict(at=issue["created"], kind="opened", by="", text="")], {}, {}
    for h in issue["handoffs"]:
        if not h["reason"] and h["kind"] != "human":                # a failed run and a question to a person have steps of their own
            given.setdefault(h["comment"] or h["id"], []).append(h)
    for c in issue["comments"]:
        if c["who"] not in ("agent", "member") or rules.own(c) or c["text"].lstrip().startswith("/note") and c["id"] not in asked:
            continue
        if c["who"] == "member":                                    # what is said again after that is no mere repetition
            heard.clear()
        words = rules.TAGS.sub("", c["text"].strip(), count=1) if c["id"] in asked else rules.opening(c["text"])      # a question with its choices
        said, to = text.plain(words), given.pop(c["id"], ())
        if me["name"]:                                              # who is asked is clear without the name
            said = re.sub(rf"^@{re.escape(me['name'])}(?![\w-])[\s,，、:：]*", "", said)
        one = dict(at=c["at"], kind="stuck" if c["id"] in asked else "handed" if to else "said", by=c["name"], text=short(said), who=c["by"])
        if to and one["kind"] == "handed":
            one.update(text=short(text.handed([names[h["to"]] for h in to if h["to"] in names], said)), to={h["to"] for h in to})
        same = heard.setdefault((c["by"], one["text"]), one)
        if same is not one:
            same["kind"] = one["kind"] if one["kind"] == "stuck" else same["kind"]
        elif said or to:
            out.append(one)
    for rows in given.values():                                     # their comments are gone
        out.append(dict(at=rows[0]["at"], kind="handed", by=names.get(rows[0]["by"], ""), text=text.handed([names[h["to"]] for h in rows if h["to"] in names], ""),
                        to={h["to"] for h in rows}))
    out += [dict(at=h["at"], kind="stuck", by=names.get(h["by"], ""), text=text.WHY[h["reason"]]) for h in issue["handoffs"] if h["reason"] in rules.LIMITS]
    for r in issue["runs"]:
        who = names.get(r["agent"], "")
        if not r.get("parent"):                                     # an automatic retry starts nothing new
            out.append(dict(at=r["at"], kind="started", by=who, text="", to={r["agent"]}))
        if r["state"] == "failed":
            why = rules.cause(r)
            out.append(dict(at=r["ended"], kind="failed", by=who, text="" if why == "failed" else text.WHY[why]))
    moves = list(issue.get("moves") or ())
    if not any(m["to"] == issue["status"] for m in moves):          # opened like that, or only listed
        moves.append(dict(at=issue["since"], by="", name=me["name"] if issue["mover"] == "member" else "", to=issue["status"]))
    for m in [m for n, m in enumerate(moves) if not n or moves[n - 1]["to"] != m["to"]]:        # two statuses may mean the same
        who = m["name"] or (me["name"] if m["by"] == me["id"] else "")
        near = [s for s in out if m["to"] == "blocked" and abs(s["at"] - m["at"]) <= rules.LEAD]
        why = next((s for s in reversed(near) if m["by"] and s.get("who") == m["by"] and s["at"] <= m["at"]), None)
        if m["to"] == "done":
            out.append(dict(at=m["at"], kind="done", by=who, text=""))
        elif m["to"] == "blocked" and not any(s["kind"] == "stuck" for s in near):
            if why:                                                 # what its agent wrote right before says what it waits for
                why["kind"] = "stuck"
            else:
                out.append(dict(at=m["at"], kind="stuck", by=who, text=""))
    kept = []
    for one in sorted(out, key=lambda s: s["at"]):
        last = kept[-1] if kept else {}
        if one["kind"] == "started" and (one["to"] <= last.get("to", set()) or one["by"] and one["by"] == last.get("by") and last["kind"] in ("said", "started")):
            continue                                                # it was handed to them, or they are at it already
        if one["kind"] == "failed" and (one["by"], one["text"]) == (last.get("by"), last.get("text")) and last["kind"] == "failed":
            continue
        kept.append(one)
    return [dict(at=int(s["at"]), kind=s["kind"], by=s["by"], text=s["text"]) for s in kept[-STEPS:]]


def newest(links):
    """Each address once, the newest first."""
    out = {}
    for one in sorted(links, key=lambda x: -x["at"]):
        out.setdefault(one["url"], one)
    return list(out.values())[:LINKS]


def links(issue):
    """The addresses the agents wrote, which may be results. A step has room only for the beginning of a comment, and these often stand at the end.
    Multica's own addresses lead to no result."""
    out, own = [], urlsplit(issue["url"] or "").netloc
    for c in issue["comments"]:
        if c["who"] != "agent" or rules.own(c) or c["text"].lstrip().startswith("/note"):
            continue
        for url in rules.URL.findall(c["text"]):
            url = url.rstrip(".,;:!?'|")
            if len(url) <= LONG and "/issues/" not in url and url.split("/")[2] != own:
                out.append(dict(at=int(c["at"]), url=url))
    return newest(out)


def row(issue, items, names, me, now):
    asked = {i["detail"].get("comment") for i in items if i["kind"] in ("ask", "look") and waits(i, now)}
    course = steps(issue, asked, names, me)
    return dict(id=issue["id"], code=issue["code"], title=issue["title"], url=issue["url"], parent=issue["parent"], state=state(issue, items, now),
                at=course[-1]["at"], steps=course, links=links(issue), card=None, chat=None)


def bare(issue):
    """Closed a while ago and only listed, without its history."""
    return issue["status"] == "done" and not (issue["mover"] or issue["comments"] or issue["runs"])


def renew(rows, issues, unread, gone, held, names, me, now):
    """{id: row} after a reading. What is finished leaves the lists after a day and stays here for a week. What could not be read stays as it was.
    `held`: {id: the open items of that issue}."""
    out = {}
    for one, old in rows.items():
        if one in unread:
            status = unread[one]["status"]
            if status != "cancelled":                               # one that was opened again does not stay finished
                again = old["state"] == "done" and status != "done"
                out[one] = dict(old, state=dict(blocked="stuck", backlog="", todo="").get(status, "doing")) if again else old
        elif one not in issues and one not in gone and old["state"] == "done":
            out[one] = old
    for one, issue in issues.items():
        old = rows.get(one)
        if issue["status"] != "cancelled":
            known = old and old["state"] == "done" and bare(issue)
            out[one] = old if known else row(issue, held.get(one, ()), names, me, now) | (dict(card=old["card"], chat=old["chat"]) if old else {})
    for top, group in groups(out).items():
        late = [r["id"] for r in group if r["state"] == "done" and r["at"] < now - KEEP]
        for one in late:
            if one != top or len(late) == len(group):               # it still stands above something newer
                del out[one]
    return out


def groups(rows):
    """{the id of a shown issue: its row and the rows of all below it}"""
    out = {}
    for one in rows:
        top, seen = one, set()
        while rows[top]["parent"] in rows and top not in seen:
            seen.add(top)
            top = rows[top]["parent"]
        out.setdefault(top, []).append(rows[one])
    return out


def merged(top, group):
    """One issue as the apps read it, or None when nothing of it has begun."""
    states = {r["state"] for r in group}
    if states == {""}:
        return None
    now = "stuck" if "stuck" in states else "done" if top["state"] == "done" and "doing" not in states else "doing"
    course = [s if r is top else dict(s, text=short(short(r["title"], NAME) + ("：" + s["text"] if s["text"] else ""))) for r in group if r is top or r["state"] for s in r["steps"]]
    course = sorted(course, key=lambda s: s["at"])[-STEPS:]
    # A row kept from an earlier version has none, which the apps can tell from an issue without results.
    known = [r["links"] for r in group if "links" in r]
    return dict({k: top[k] for k in ("id", "code", "title", "url")}, state=now, at=course[-1]["at"], card=top["card"], chat=top["chat"], steps=course,
                **(dict(links=newest(sum(known, []))) if known else {}))


def written(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace").decode()


def size(value):
    return len(written(value).encode()) + 1


def page(n, issues, now):
    """The oldest steps give way first, but each issue keeps its last one. Then the oldest finished issues go."""
    head = dict(talaria="recent", v=1, page=n, pages=PAGES, **({} if n else dict(at=int(now) // ROUND * ROUND)))
    over = size(dict(head, items=issues)) - MOST
    for s, one in sorted(((s, i) for i in issues for s in i["steps"][:-1]), key=lambda p: p[0]["at"]) if over > 0 else ():
        if over <= 0:
            break
        one["steps"] = [x for x in one["steps"] if x is not s]
        over -= size(s)
    for one in sorted(issues, key=lambda i: (i["state"] != "done", i["at"])) if over > 0 else ():
        if over <= 0:
            break
        issues = [i for i in issues if i is not one]
        over -= size(one)
    return written(dict(head, items=issues))


def pages(rows, now):
    """The bodies of all pages. An issue always stands on the same one, so that its news rewrites only that."""
    out = [[] for _ in range(PAGES)]
    for top, group in groups(rows).items():
        one = merged(rows[top], group)
        if one:
            out[zlib.crc32(top.encode()) % PAGES].append(one)
    return [page(n, sorted(issues, key=lambda i: (-i["at"], i["id"])), now) for n, issues in enumerate(out)]
