"""Which chat ordered an issue. Plain records in, one chat or None out. Never a guess between two chats.

A card is a dict: id, board, title, body, status, created, chat, runs[{started,ended,summary}], comments[{at,text}],
events[{id,at,kind,data}], result, until, hand. `chat` is the subscription of the chat that opened the card, or None.
`hand`: Focus opened it for an agent. It belongs to a chat, but Hermes tells nobody about it, and the numbers in it come from the issue.
"""
import re

from . import rules
from .text import clean

NATIVE = ("blocked", "block_loop_detected", "completed", "gave_up", "crashed", "timed_out", "review_requested", "changes_requested")
FINISHED = re.compile(r"完成|做完|結束|通過|上線|合併|好了|\b(?:done|finished|completed?|merged|shipped|closed|live)\b", re.I)
UNDONE = re.compile(r"還沒|沒有|尚未|未[完做]|還在|仍在|進行中|開單|開好|開工|\b(?:not|still|in progress|opened|started)\b", re.I)
STOPPED = re.compile(r"停住|停了|停在|停下|中斷|失敗|卡住|擋下|\b(?:stopped|failed|stuck)\b", re.I)
RUNS = re.compile(rf"(?:[沒没]有?|未曾?|不[會会]|\b(?:not|no|never|without)\b)[^，,]{{0,6}}(?:{STOPPED.pattern})|(?:{STOPPED.pattern})[^，,]{{0,12}}(?:修好|修[復复]|解[決决]|排除|恢[復复]|\b(?:fixed|solved)\b)", re.I)
EDGE, END = r"(?<![A-Za-z0-9_-])", r"(?![A-Za-z0-9_])"


def written(text, code):
    """The number itself, or a range such as LAB-12～20 that covers it. Chinese may stand right next to it."""
    if re.search(EDGE + re.escape(code) + END, text, re.I):
        return True
    head, _, number = code.rpartition("-")
    spans = re.finditer(EDGE + re.escape(head) + r"-(\d+)(?:\s*[–—~～至到]\s*|-)(?:" + re.escape(head) + r"-)?(\d+)" + END, text, re.I)
    return any(int(m[1]) <= int(number) <= int(m[2]) <= int(m[1]) + 200 for m in spans)


def end(text, width=12):
    """The last six Chinese characters or twelve letters, or all of a shorter text."""
    for at in reversed(range(len(text))):
        width -= 1 if text[at].isascii() else 2
        if width <= 0:
            return text[at:]
    return text


def bare(text, title, code):
    """The letters and figures of a text, without addresses, the title and the number."""
    text = re.sub(r"https?://[!-~]+", " ", text)                # first, as a link may hold the number
    for part in (title, code):
        text = text.replace(part, " ") if part else text
    return re.sub(r"[\W_]+", "", text).lower()


def ends(record, found, me):
    """How the open questions of an issue or a card end, each as long as it takes to tell it from what was asked there before.
    What stands in front of a question proves nothing, as it is often what the user decided before. Only a short one ("Is that all right?") needs it."""
    if "card" in found:
        said, old = rules.card_says(record, found), [e["data"].get("reason") or "" for e in record["events"] if e["kind"] in rules.ASKED and e["at"] < found["since"]]
    else:
        last = next((c for c in record["comments"] if c["id"] == found["comment"]), None)
        said, old = last["text"] if last else "", [c["text"] for c in record["comments"] if last and c["at"] < last["at"] and rules.addressed(c, record, me)]
    def short(text):
        return bare(text, record["title"], found["code"])
    said, old = rules.URL.sub(" ", clean(said)), [rules.URL.sub(" ", clean(t)) for t in old]
    known, asked, plain, new = [short(t) for t in old], [short(q) for t in old for q in rules.asking(t)], [], []
    for one in rules.asking(said):
        own = short(one)
        if own:
            plain.append(end(own))
            if any(q in own for q in asked if q != end(q)):     # the same question again, with other words in front of it
                continue
            own = short(said[:said.find(one) + len(one)]) if own == plain[-1] else own
            new += [own[-n:] for n in range(len(plain[-1]), len(own) + 1) if not any(own[-n:] in t for t in known)][:1]
    return new or plain


def elsewhere(said, code):
    """This answer names an issue, and not this one."""
    head = code.rpartition("-")[0]
    return bool(head) and not written(said, code) and bool(re.search(EDGE + re.escape(head) + r"-\d", re.sub(r"https?://\S+", " ", said), re.I))


def tells(said, item):
    """This answer tells the user about the question: it shows the preview, or it names the issue and repeats how the question ends."""
    found = item["detail"]
    if found.get("preview") and not elsewhere(said, item["code"]) and re.search(re.escape(found["preview"]) + r"(?![\w/?#=&%-])", said):
        return True
    if "ends" not in found or not written(said, item["code"]):
        return False
    said = bare(said, item["title"], item["code"])
    return not found["ends"] and not found.get("preview") or any(e in said for e in found["ends"])


def clauses(said, code, marks):
    """The parts of an answer that name the issue."""
    return [p for p in re.split(f"[{marks}\n]|\\. ", said) if written(p, code)]


def ended(said, code):
    """This answer names the issue and says that something is finished, and not that this issue was only opened or still goes on."""
    return bool(FINISHED.search(said)) and any(not UNDONE.search(p) for p in clauses(said, code, "，,。；;！!？?"))


def halted(said, code):
    """This answer says that the issue stopped."""
    return any(STOPPED.search(p) and not RUNS.search(p) for p in clauses(said, code, "。；;！!？?"))


def reports(answers, code):
    """Hermes reported a card that names this finished issue. That tells it, unless the answers only name the issue for another reason."""
    return bool(answers) and (any(ended(said, code) for said in answers) or not any(written(said, code) for said in answers))


def names(card, code, now):
    """The issue number appears in something written on the card up to now."""
    said = [card["title"], card["body"]] + [c["text"] for c in card["comments"] if c["at"] <= now]
    said += [r["summary"] for r in card["runs"] if r["ended"] and r["ended"] <= now]
    said += [str(e["data"].get(k) or "") for e in card["events"] if e["at"] <= now for k in ("reason", "summary", "result")]
    return written("\n".join(said), code)


def running(card, at):
    return any(r["started"] <= at and (not r["ended"] or at <= r["ended"] + 1) for r in card["runs"])


def key(chat):
    return (chat["profile"], chat["chat_id"]) if chat else None


def opening(issue, cards, now):
    """The cards that were running when this issue was opened, and name it."""
    return [c for c in cards if running(c, issue["created"]) and names(c, issue["code"], now)]


def opener(issue, cards, now, parents=()):
    """(chat, how). The card that was running when the issue was opened and names it settles it. `parents` are the
    issues above this one, nearest first."""
    for step, one in enumerate((issue, *parents)):          # what stands on the issue itself needs no card
        if one.get("home"):
            return one["home"], "parent" if step else "opened"
    for step, one in enumerate((issue, *parents)):
        first = opening(one, cards, now)
        chats = {key(c["chat"]): c["chat"] for c in first if c["chat"]}
        if len(chats) == 1:
            return next(iter(chats.values())), "parent" if step else "opened"
        if len(chats) > 1:
            return None, "several"
        if first and not step:                          # ordered by something without a chat, such as a timer
            return None, "none"
    chats = {key(c["chat"]): c["chat"] for c in cards if c["chat"] and not c.get("hand") and names(c, issue["code"], now)}
    if len(chats) == 1:
        return next(iter(chats.values())), "only"
    return None, "several" if chats else "none"


def origin(issue, cards, now, items=()):
    """The card and the chat that ordered an issue, each None unless it is certain. `items`: what Focus holds about it, as a
    chat found earlier still counts when its cards were deleted."""
    first, (chat, how) = opening(issue, cards, now), opener(issue, cards, now)
    known = {key(i["chat"]): i["chat"] for i in items if i["chat"] and i["how"] in ("opened", "only", "parent")}
    if how == "none" and not first and len(known) == 1:
        chat = next(iter(known.values()))
    return dict(card=first[0]["id"] if len(first) == 1 else None, chat=chat and dict(profile=chat["profile"], chat_id=chat["chat_id"]))


def spoken(cards, code, start, end, now):
    """{chat: when} Hermes itself first reported a card there that names this issue."""
    out = {}
    for c in cards:
        when = [e["at"] for e in c["events"] if e["kind"] in NATIVE and start <= e["at"] <= min(end, now)] if c["chat"] and not c.get("hand") else ()
        if when and names(c, code, now):
            out[key(c["chat"])] = min(*when, out.get(key(c["chat"]), now))
    return out


def speaking(cards, code, now):
    """Hermes woke a chat about this moments ago, so that answer may still be on its way."""
    return any(c["chat"] and not c.get("hand") and e["kind"] in NATIVE and now - 150 < e["at"] <= now and names(c, code, now) for c in cards for e in c["events"])


def pending(cards, code, now):
    """A card naming this issue is at work for some chat and will report the end itself soon. One that waits may wait for days."""
    return any(c["chat"] and not c.get("hand") and c["created"] <= now and (c["status"] in ("running", "ready", "review") or c["status"] == "scheduled" and (c["until"] or 0) <= now + 1800)
               and names(c, code, now) for c in cards)
