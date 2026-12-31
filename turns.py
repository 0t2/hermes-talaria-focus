"""Inside a chat turn: hand over a notice word for word, notice the user's answer, keep agents off both."""
import logging
import re
import threading
import time

from . import answers, board, chats, links, rules, text

log = logging.getLogger("talaria-focus")
CARD = re.compile(r"^\[kanban\][^\n]*?\b(t_[0-9a-f]{8})\b", re.M)
SLUG = re.compile(r"@[^\n]*\n[^\n:：]+[:：][ \t]*([a-z0-9][a-z0-9_-]{0,63})[ \t]*(?=\n\n)")
MACHINE = re.compile(r"^\s*\[|^(?:hosted|bot|onboarding-opening):")
SCHEDULED = re.compile(r'\A\[Cronjob "(.*?)" output — scheduled job, not the user\b', re.S)     # Hermes hands the output of a job to the Bot Chat like this
READING = ("kanban_show", "kanban_list")
PEOPLE = ("cli", "tui", "gui", "desktop", "acp")        # every other kind of session was not started by the person at the keyboard
DAY = 86400                                             # a turn may wait that long for an approval
GAP, READ = r"""['",\s]{1,12}""", r"(?:list|ls|show|stats|runs|log|context|tail|watch)\b"
MINE = board.BOARD + r"(?![\w-])"                         # the name of the board for agents only begins like this
OWN = re.compile(rf"""\bkanban\b[^\n;|&]{{0,200}}?--board[ =,'"]{{1,6}}{MINE}(?!{GAP}{READ})"""
                 rf"""|\bHERMES_KANBAN_BOARD\b[ =:,'"\]]{{1,6}}{MINE}(?![^\n;|&]{{0,200}}?\bkanban{GAP}{READ})"""
                 rf"""|\bboards{GAP}(?:rm|remove|delete|rename|archive|switch|use)\b[^\n;|&]{{0,100}}?\b{MINE}""")


def here(ctx):
    """The local chat this turn belongs to, or None."""
    from gateway.session_context import get_session_env
    if get_session_env("HERMES_SESSION_PLATFORM", "") != "local":
        return None
    root = get_session_env("HERMES_SESSION_CHAT_ID", "")
    return dict(profile=ctx.profile_name or "default", chat_id=root) if root else None


def person(history):
    """The id of a message the user typed, or "" for every kind of automation."""
    from hermes_cli import plugin_session as ps
    if ps.in_delegated_child() or ps.fork_origin() or ps.turn_origin() is not None:
        return ""
    if ps.session_source() not in PEOPLE:
        return ""
    row = (history or [None])[-1]
    if not isinstance(row, dict) or row.get("role") != "user" or row.get("display_kind"):
        return ""
    one = (row.get("display_metadata") or {}).get("submission_id")
    return one if isinstance(one, str) and one and not MACHINE.search(one) else ""


def scheduled(ctx, words, history):
    """The name of the scheduled task this turn reports, "" for one without a name, None for every other turn.
    `turn_origin` knows neither kind on Hermes 1.0.0. A run names its task itself, and the output that Hermes hands to a Bot Chat stands in a row that nobody typed."""
    run = getattr(ctx, "current_cron_execution", lambda: None)()
    if run:
        name, one = (str(getattr(run, key, None) or "") for key in ("job_name", "job_id"))
        return "" if name == one else name
    row, found = (history or [None])[-1], SCHEDULED.match(words)
    return found[1] if found and isinstance(row, dict) and row.get("role") == "user" and row.get("display_kind") else None


def meant_for_hermes(said):
    """A scheduled answer that Hermes has to find as it is: it delivers nothing for silence or an empty turn, and counts a run as failed by the first line."""
    try:
        from agent.memory_cron_retention import cron_reply_is_undelivered
    except ImportError:
        return True                                                             # a mark in front of silence would wake somebody for nothing
    return said.split("\n", 1)[0].rstrip() == "[CRON_FAILURE]" or cron_reply_is_undelivered(said)


def last_answer(history):
    return text.unled(next((rules_text(r) for r in reversed((history or [])[:-1]) if isinstance(r, dict) and r.get("role") == "assistant" and rules_text(r)), ""))


def rules_text(row):
    content = row.get("content")
    return content if isinstance(content, str) else "\n".join(p.get("text") or "" for p in content or [] if isinstance(p, dict))


def pictured(row):
    """Something in this row is no text: a picture, a file. Hermes gives the hook only the words that came with it."""
    content = row.get("content")
    return isinstance(content, list) and any(isinstance(p, dict) and p.get("type", "text" if "text" in p else "") not in ("text", "input_text") for p in content)


def silent(said):
    """The agent chose to say nothing. Hermes shows such an answer to nobody, as long as nothing else stands there."""
    try:
        from gateway.response_filters import is_intentional_silence_response
    except ImportError:
        return False
    return is_intentional_silence_response(said)


def spoke(led, chat, parts, listed=()):
    """Remember what the plugin itself says in the newest answer of a chat, and what the numbers in it mean. They hold until it shows others."""
    led.set("own:" + chat["chat_id"], [p.strip() for p in parts if p])
    if len(listed) > 1:
        led.set("numbers:" + chat["chat_id"], {n: i["key"] for n, i in enumerate(listed, 1)})


def typed(said):
    """The user's own words in a row that Hermes added to a running turn."""
    if said.startswith("[OUT-OF-BAND USER MESSAGE"):
        return re.sub(r"\[/?OUT-OF-BAND USER MESSAGE[^\]]*\]", "", said).strip()
    if said.startswith("[Context from the interrupted assistant response]"):    # it may hold words of the assistant too, and the user's come last
        return said.rstrip().rpartition("\n\n")[2]
    return "" if MACHINE.search(said) else said


def anew(item):
    """Since when an open matter is news once more: it came back after it was over, or an agent gave it back. What the chat heard before then
    does not count, such as the question that this agent asked about it. 0: it is not."""
    return max(item["detail"].get("again") or 0, item["detail"].get("back") or 0)


def tells(said, item):
    """This answer, in whatever words, tells the matter."""
    if item["kind"] in ("done", "stopped"):
        return (links.ended if item["kind"] == "done" else links.halted)(said, item["code"])
    return links.tells(said, item)


def told(chat, item, body, since):
    """An answer in this chat has told the matter since it was asked. A notice of ours tells only the very question that it shows.
    `body` is what we would say about it."""
    done, mark = item["kind"] == "done", f"#comment-{item['detail'].get('comment')})"

    def shows(one):
        if text.told_in(item, one):
            return done or (mark if mark in body else body) in one
        return not text.reported(one) and tells(one, item)
    try:
        return any(map(shows, chats.answers(chat, since)))
    except Exception:
        log.warning("talaria-focus: chat not read", exc_info=True)              # better twice than never
        return False


def unwritten(turn):
    """The open questions behind this turn that neither the plugin nor the agent has written to."""
    return [i for i in turn.get("open") or () if i["code"] not in (turn.get("did") or ())]


def receipt(turn):
    left = unwritten(turn)
    return turn["reply"] + ("\n\n" + text.open_still(left, part=True) if left else "")


class Turns:
    def __init__(self, focus):
        # The turns that run now, what the user answers in them, wakes in which the chat's agent reports a card, and turns that report a scheduled task.
        self.focus, self.running, self.open, self.wakes, self.jobs = focus, {}, {}, {}, {}

    def before(self, turn_id="", user_message="", conversation_history=None, **_):
        """pre_llm_call. Only a notice ends the turn here; the user's own words always reach the chat untouched."""
        try:
            from hermes_cli.plugin_session import fork_origin, in_delegated_child, turn_origin
            origin = turn_origin()
            self.focus.start()
            if self.focus.stopped() or in_delegated_child() or fork_origin() or origin != "kanban_wake" and not self.focus.on:
                return None
            for kept in (self.running, self.open, self.wakes, self.jobs):
                for old in [k for k, v in kept.items() if v["at"] < time.time() - DAY]:
                    kept.pop(old, None)
            words = user_message if isinstance(user_message, str) else rules_text(dict(content=user_message))
            job = None if origin == "kanban_wake" else scheduled(self.focus.ctx, words, conversation_history)
            if job is not None:
                self.jobs[turn_id] = dict(name=job, at=time.time())
            chat = here(self.focus.ctx)                                         # a scheduled run has none, only its mark is ours
            if not chat:
                return None
            with self.focus.ledger() as led:
                led.set("turn:" + chat["chat_id"], time.time())
                self.running[turn_id] = dict(chat=chat, at=time.time(), calls=0, person="")
                if origin == "kanban_wake":
                    said, listed = self.wake(led, chat, words, turn_id)
                    if said:
                        spoke(led, chat, [said], listed)
                    return {"action": "block", "message": said} if said else None
                one = self.running[turn_id]["person"] = person(conversation_history)
                if one:
                    led.set("recent", chat)
                    turn = answers.waiting(led, chat, words, last_answer(conversation_history))
                    if turn:
                        self.open[turn_id] = dict(turn, submission=one, chat=chat, text=words, at=time.time(), files=pictured(conversation_history[-1]))
        except Exception:
            log.exception("talaria-focus: turn left to Hermes")
        return None

    def wake(self, led, chat, words, turn_id):
        """(The text for this wake, or "" to leave it to the chat's own agent, the matters in it)"""
        found = CARD.search(words)
        if not found:
            return "", ()
        one, slugs = found[1], list(dict.fromkeys(reversed(SLUG.findall(words, found.end()))))
        note = led.one("SELECT * FROM notices WHERE card=? OR ' ' || old || ' ' LIKE ?", one, f"% {one} %")
        if note:
            return self.notice(led, note)
        if not self.focus.on:
            return "", ()
        cards = self.focus.boards(led)
        # A title may hold a line that looks like the one with the board, so the card itself decides.
        card = next(filter(None, (cards.show(slug, one) for slug in slugs or ["default"] if not board.ours(slug))), None)
        if not card:
            return text.OLD if any(map(board.ours, slugs)) else "", ()
        asked = rules.judge_card(card, time.time())
        if asked and asked.get("needs") in ("", "needs_input"):
            asked["ends"] = links.ends(card, asked, None)
            if told(chat, dict(code=one, kind=asked["kind"], title=card["title"], detail=asked), self.focus.words(card, asked), asked["since"]):
                return text.AGAIN, ()
            item, said = self.focus.native(led, card, asked, chat)
            return text.news(said), [item]
        # Another kind of news. The chat's agent handles it, but an open question on that card's issues must not get lost.
        # Behind one that the chat knows already, only the worker has the words of a newer one.
        # Where an agent gets the issues first, they are not for the user yet.
        left = [] if chat["profile"] in self.focus.stewards() else [i for i in led.open_items() if i["kind"] in ("ask", "look") and i["state"] == "new" and i["body"] and not i["code"].startswith("t_")
                and i["detail"].get("wait", 0) <= time.time() and links.names(card, i["code"], time.time()) and (not i["chat"] or links.key(i["chat"]) == links.key(chat))
                and not told(chat, i, i["body"], i["detail"].get("at") or i["since"])]
        self.wakes[turn_id] = dict(card=card, items=left, chat=chat, at=time.time())
        return "", ()

    def notice(self, led, note):
        """(What the chat has to hear of a notice by now, the matters in it): each matter once, and nothing that is over."""
        def save(**more):
            led.save("notices", id=note["id"], **more)
        if note["read"] and note["woken"]:                                      # the worker also closes one that nobody heard
            return text.AGAIN, ()
        save(woken=time.time())
        if not note["about"]:
            return note["text"], ()
        every = [i for i in (led.one("SELECT * FROM items WHERE key=?", key) for key in note["about"]) if i]
        items = [i for i in every if i["notice"] == note["id"] and links.key(i["chat"]) == links.key(note["chat"])]
        # Finished work leaves the list by age. It is still news to a chat that has not heard of it.
        still = [i for i in items if i["state"] != "closed" or i["kind"] == "done" and i["why"] == "old"]
        for item in items:
            if item not in still:                                               # nobody hears of it here, so it is news should it come back
                led.save("items", key=item["key"], notice=None)
        left = [i for i in still if not told(note["chat"], i, i["body"] or "", anew(i) or i["detail"].get("at") or i["since"])]
        if not left:
            save(read=time.time(), state="read")
            told_there = [i for i in every if i["state"] == "told"]
            return text.AGAIN if still else text.elsewhere(told_there) if told_there else text.over(every), ()
        if len(left) < len(note["about"]):
            note["text"] = text.notice([(i, i["body"]) for i in left])
            save(text=note["text"])
        return text.news(note["text"]), left

    def after(self, response_text="", turn_id="", **_):
        """transform_llm_output. Puts a receipt in front of an answer, or the mark of a notice in front of the agent's own report about a card or a scheduled task, and adds what that left out."""
        try:
            job = self.jobs.pop(turn_id, None)
            if turn_id in self.open:
                return self.checked(self.open[turn_id], response_text or "")
            if job:
                rest = text.unled((response_text or "").strip()).removeprefix(text.NEWS)
                said = rest if not rest or meant_for_hermes(rest) else text.timed(job["name"]) + "\n" + rest
                return said if said not in ("", (response_text or "").strip()) else None
            wake = self.wakes.pop(turn_id, None)
            if not wake or not (response_text or "").strip():
                return None
            rest = "" if silent(response_text) else text.unled(response_text.strip()).removeprefix(text.NEWS)       # a model may repeat the mark from earlier reports
            items, left, more = [], [], ""
            if wake["items"]:
                rest = text.honest(rest, [i["code"] for i in wake["items"]])
                with self.focus.ledger() as led:
                    # What was sent or settled while the agent was at work is not its business any more.
                    items = [i for i in wake["items"] if led.one("SELECT key FROM items WHERE key=? AND state='new'", i["key"])]
                    left = [i for i in items if not links.tells(rest, i)]
                    for item in items:
                        led.save("items", key=item["key"], state="told", chat=wake["chat"], how="card", shown=text.seen(item["detail"]))
                    more = self.focus.saying(led, wake["chat"], left) if left else ""
                self.own(wake["chat"], [more], left)
            front = "" if rest and not items and self.midway(wake, rest) else text.lead(wake["card"], items, len(left) < len(items))
            said = "\n\n".join(p for p in (front, rest, more) if p) if rest or more else ""
            return said if said not in ("", response_text.strip()) else None
        except Exception:
            log.exception("talaria-focus: reply left as it was")
            return None
        finally:
            if not self.running.get(turn_id, dict(calls=1))["calls"]:           # codex app-server: Hermes tells no other end of such a turn
                self.end(turn_id)

    def midway(self, wake, rest):
        """A card is done and the chat has another one at work. The report stays there, but nobody is called for it. When this cannot be found out, the user is called,
        and also when it tells a matter that the user has to hear of, as the worker does not say that again."""
        if wake["card"]["status"] != "done":
            return False
        try:
            with self.focus.ledger() as led:
                news = [i for i in led.open_items() if i["kind"] != "done" or i["state"] == "new" and not i["detail"].get("part")]
                return (not any(tells(rest, i) for i in news)
                        and self.focus.boards(led).others(wake["card"], wake["chat"], wake["at"] if wake.get("opened") else None))
        except Exception:
            log.warning("talaria-focus: other cards not read", exc_info=True)
            return False

    def own(self, chat, parts, listed=()):
        """When it cannot be noted, a short reply to it is only checked once more."""
        try:
            with self.focus.ledger() as led:
                spoke(led, chat, parts, listed)
        except Exception:
            log.warning("talaria-focus: own words not noted", exc_info=True)

    def checked(self, turn, said):
        """The model's answer to the user. Only the plugin tells what was written back, so nothing is claimed that did not happen."""
        began, late = time.monotonic(), "reply" not in turn
        if late:                                                                # this runtime never asked `around`
            turn.update(reply="", note="")
            if not turn.get("did"):
                turn.update(answers.handle(self.focus, dict(turn, patience=10)))
        did, rest, front = turn.get("did"), text.honest(said, turn["known"]), ""
        # Where the agent has written by itself its claim may be true.
        claimed = text.claims(rest, [c for c in turn["known"] if c not in (did or ())], place=did is None)
        if turn["reply"]:
            front = receipt(turn)
            if time.monotonic() - began < 25:                                   # later than that Hermes has given up on this hook
                with self.focus.ledger() as led:
                    for one in turn.get("rows") or ():
                        led.db.execute("UPDATE answers SET told=? WHERE submission=? AND instr(?, note)>0", (time.time(), one, turn["reply"]))
            rest = "" if said.strip() == front or not (turn["note"] or late) else rest
            claimed = [c for c in claimed if rest and (did is None or c not in turn["codes"])]
            extra = "" if not claimed else text.MORE if did is None else text.none(claimed)
        elif unwritten(turn):
            extra = text.open_still(unwritten(turn), files=turn.get("files"))
        elif rest != said.strip() and (did is None or not rest):                # it had made up a receipt
            extra = text.NOTHING if did is None else text.NONE
        else:
            extra = "" if not claimed else text.NONE if did is None else text.none(claimed)
        if front or extra:
            self.own(turn["chat"], [front, extra], turn.get("listed") or ())
        shown = "\n\n".join(p for p in (front, rest, extra) if p)
        return shown if shown != said.strip() else None

    def around(self, request=None, next_call=None, turn_id="", api_mode="", model="", **_):
        """llm_execution. Writes an answer back before the model starts, or steps aside."""
        running = self.running.get(turn_id)
        if running:
            running["calls"] += 1
        try:
            last = rules_text(spoken(request)[2] or {})
            turn = self.open.get(turn_id)
            if turn is not None:
                if "reply" not in turn:
                    turn.update(reply="", note="", last_row=last)
                    turn.update(answers.handle(self.focus, turn))
                    made = response(receipt(turn), api_mode, model) if turn["reply"] and not turn["note"] else None
                    if made is not None:
                        turn["used"] = True
                        return made
                elif turn["reply"] and (turn.get("used") or last != turn["last_row"]):          # the user has said something else since
                    turn.update(note=text.later(turn["codes"]), free=True)
                if turn["reply"]:
                    request = noted(request, turn["note"] or "Answer with the word OK only.")
            if running and running.setdefault("row", last) != last:
                running["row"] = last
                self.added(turn_id, running, typed(last))
        except Exception:
            log.exception("talaria-focus: message left to the model")
        try:
            return next_call(request)
        except BaseException:
            if running:
                self.failed(turn_id, running)
            raise

    def added(self, turn_id, running, words):
        """The user has sent another message into the running turn. It is not taken as an answer, so the end of the turn has to say so."""
        turn = self.open.get(turn_id)
        if not words or not turn and (not running["person"] or turn_id in self.wakes):
            return
        with self.focus.ledger() as led:
            now, open_ = answers.waiting(led, running["chat"], words, "") or dict(named=[], known={}), {i["key"] for i in led.open_items()}
        fresh = turn["fresh"] if turn else []
        meant = [i for i in now["named"] or [i for i in fresh if len(fresh) == 1 and answers.short(words, i)] if i["key"] in open_]
        if meant:
            turn = self.open.setdefault(turn_id, dict(now, chat=running["chat"], at=time.time(), reply="", note="", last_row=running["row"]))
            old = [i for i in turn.get("open") or () if i["key"] not in [m["key"] for m in meant]]
            turn["open"] = old + [i for i in meant if i["code"] not in [code for code, _ in turn.get("wrote", ())]]
            turn["known"] = {**now["known"], **turn["known"]}

    def failed(self, turn_id, running):
        """Hermes 1.0.0 tells nobody when a turn ends with an error of the provider. Without another try it is over."""
        calls = running["calls"]
        timer = threading.Timer(180, lambda: self.end(turn_id) if running["calls"] == calls else None)
        timer.daemon = True
        timer.start()

    def tool(self, tool_name="", args=None, turn_id="", **_):
        """pre_tool_call. Never raises: Hermes would then block every tool."""
        try:
            args = args or {}
            if tool_name.startswith("kanban_") and args.get("board") == board.BOARD and tool_name not in READING:
                return {"action": "block", "message": text.MINE}
            if OWN.search(str(args.get("command") or args.get("code") or "")):
                return {"action": "block", "message": text.MINE}
            if tool_name == "kanban_create" and turn_id in self.wakes:
                self.wakes[turn_id]["opened"] = True
            turn = self.open.get(turn_id) or {}
            for pair in () if turn.get("free") else turn.get("wrote") or ():      # free: the user has said something else since
                if answers.writes(tool_name, args, pair):
                    return {"action": "block", "message": text.TWICE.format(code=pair[0])}
            there = answers.targets(tool_name, args) if turn else ()
            if there:                                                   # the agent wrote by itself. A None may be any of the matters
                turn["did"] = turn.get("did", set()) | {code for code, ref in turn["known"].items() if there & {None, code.lower(), (ref or code).lower()}}
        except Exception:
            log.exception("talaria-focus: tool call not checked")
        return None

    def end(self, turn_id="", **_):
        """on_session_end. The end of a subagent is not the end of the chat's turn, and `before` did not note it."""
        try:
            self.open.pop(turn_id, None)
            self.wakes.pop(turn_id, None)
            self.jobs.pop(turn_id, None)
            turn = self.running.pop(turn_id, None)
            if turn and not self.focus.stopped():
                with self.focus.ledger() as led:
                    led.set("turn:" + turn["chat"]["chat_id"], 0)
        except Exception:
            log.exception("talaria-focus: end of turn not noted")


def response(said, mode, model):
    """A finished answer in the shape each provider path returns. None for a path nobody checked."""
    from types import SimpleNamespace as NS
    if mode == "anthropic_messages":
        return NS(id=None, type="message", role="assistant", model=model, content=[NS(type="text", text=said)], stop_reason="end_turn", stop_sequence=None, usage=None)
    if mode == "codex_responses":
        return NS(id=None, model=model, status="completed", output_text=said, incomplete_details=None, error=None, usage=None,
                  output=[NS(type="message", role="assistant", status="completed", content=[NS(type="output_text", text=said)])])
    if mode in ("chat_completions", "bedrock_converse"):
        return NS(id=None, model=model, usage=None, choices=[NS(index=0, finish_reason="stop", message=NS(role="assistant", content=said, tool_calls=None))])
    return None


def spoken(request):
    """(field, place, row) of the user's last message in a request. The results of tools come as user rows as well."""
    for field in ("messages", "input"):
        rows = request.get(field) if isinstance(request, dict) else None
        for n in range(len(rows) - 1, -1, -1) if isinstance(rows, list) else ():
            row = rows[n]
            if isinstance(row, dict) and row.get("role") == "user":
                last = row["content"][-1] if isinstance(row.get("content"), list) and row["content"] else None
                if not isinstance(last, dict) or last.get("type") != "tool_result" and "toolResult" not in last:
                    return field, n, row
    return "", 0, None


def noted(request, note):
    """A copy of the request with a line for this turn only, after the user's message. Unknown shapes stay as they are."""
    field, at, row = spoken(request)
    content, note = row and row.get("content"), "\n\n[Focus] " + note
    if isinstance(content, str):
        content += note
    elif isinstance(content, list):
        kind = dict(type="input_text" if field == "input" else "text")
        content = content + [dict({} if any(isinstance(p, dict) and "type" not in p for p in content) else kind, text=note)]       # Bedrock knows no type
    else:
        return request
    return dict(request, **{field: request[field][:at] + [dict(row, content=content)] + request[field][at + 1:]})
