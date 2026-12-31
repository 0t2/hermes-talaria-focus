"""Every sentence the user reads."""
from datetime import datetime
import re

HEAD = dict(ask="在等你決定", look="做好了，等你看", done="做完了", stopped="停住了", parked="先暫停，時間到會自己繼續")
WHY = dict(round_limit="代理之間來回交接太多次，被 Multica 擋下", daily_limit="代理之間一天的交接次數用完，被 Multica 擋下",
           quota="代理的額度用完了", failed="最後一次執行失敗", offline="執行的機器沒有連線", gone="要接手的代理已經停用",
           silent="超過 2 小時沒有任何動靜，也沒有安排下一步", late="已經請代理接續，但過了 3 分鐘還沒開工", unsent="想請代理接續，但 Multica 沒有接受")
DONE = "不用回覆。"              # behind what is over
BELOW, WITHIN = "也在等你，寫在這則的最後。", "在等你，寫在這則裡。"
ROOM = 1500
SIGN = "Focus："                 # only the plugin starts a receipt like this, so nobody else can claim to have written something back
NEWS = "Focus · "               # a message that Focus sends by itself starts with this, in plain text. The Talaria apps ring for it, so it never changes
LEAD = re.compile(rf"\A{NEWS}(?:看板卡 t_[0-9a-f]{{8}} (?:{HEAD['done']}|{HEAD['stopped']})：[^\n]*|(?:排程「[^\n]*」|排程結果)：|[^\n*]*(?:{BELOW}|{WITHIN}))[ \t]*(?:\n+|\Z)")
FAKE = re.compile(r"(?im)^[^\w\n]*(?:\d+[.)、][^\w\n]*)?(?:Focus[*_` ]*[：:︰](?=.*(?:寫回|送到|接續|接上|已請|放行|開工|不會再試|當成回答))|(?:Focus[^\w\n]*)?已照你的話寫回).*\n?"
                  r"|(?<=[。！？!? ])Focus[*_` ]*[：:︰][ ]*(?:已照|已寫|已請|已經)[^\n]*")
MARK = re.compile(r"(?im)^([\s>*_#-]*?)(\*\*|__)?\[WAIT-HUMAN\](?(2)\2)[ \t]*[:：]?[ \t]*")
MENTION = re.compile(r"\[((?:[^\[\]\n]|\[[^\[\]\n]*\])*)\]\(mention://[^)\s]*\)")


def clean(text):
    """Comment text without the marks that only mean something inside Multica."""
    text = MARK.sub(r"\1", MENTION.sub(r"\1", text.strip()))
    return re.sub(r"(?m)^[ \t]*#+[ \t]*(.+?)[ \t]*$", r"**\1**", text)


def plain(text):
    """One line without any marks. Links stay as bare addresses."""
    text = re.sub(r"!\[([^\]\n]*)\]\([^)\s]*\)", r"\1", clean(text))
    text = re.sub(r"\[([^\]\n]*)\]\(([^)\s]*)\)", lambda m: m[1] if not m[2].startswith("http") else m[2] if m[1] in ("", m[2]) else f"{m[1]} {m[2]}", text)
    return " ".join(re.sub(r"\*\*|~~|`+|<(?=https?://)|(?<=\S)>(?=\s|$)|(?m:^[ \t]*(?:>|[-*][ \t]))", "", text).split())


def front(text, room):
    cut = max(text.rfind("\n\n", 0, room), text.rfind("\n", 0, room))
    return text[:cut if cut > room // 2 else room].rstrip()


def quote(text, room=ROOM, ends=False):
    """With `ends`, the last part is kept as well: a question often stands behind a long report."""
    text = clean(text)
    if len(text) > room and ends:
        last = text[-room * 3 // 4:]
        cut = last.find("\n", 0, len(last) // 3)
        text = front(text, room // 4) + "\n\n（中間省略，請打開原文）\n\n" + last[cut + 1:].strip()
    elif len(text) > room:
        text = front(text, room) + "\n\n（後面還有，請打開原文）"
    return "\n".join("> " + line if line.strip() else ">" for line in text.splitlines())


def name(item):
    return ("看板卡 " if item["code"].startswith("t_") else "") + item["code"]


def names(items):
    every = list(dict.fromkeys(map(name, items)))
    return "、".join(every[:3]) + (f" 等 {len(every)} 件" if len(every) > 3 else "")


def head(item):
    return f"{name(item)} {HEAD[item['kind']]}：{' '.join(item['title'].split())[:80]}"


def clock(at, now):
    then = datetime.fromtimestamp(at)
    return then.strftime("%H:%M") if then.date() == datetime.fromtimestamp(now).date() else then.strftime("%m/%d %H:%M")


def section(item, now, body="", link="", why=""):
    """One matter: what it is, the original words, where to look."""
    detail, lines = item["detail"], []
    if detail.get("back"):
        wrote = detail.get("second") or detail.get("left")
        lines.append(SECOND if "second" in detail else LOOKED + ("它最後寫的是：" if wrote else "") if "left" in detail else LEFT)
        lines += [quote(wrote, 600), "原本那件事："] if wrote else []
    if item["kind"] == "stopped":
        lines.append("原因：" + (why or WHY.get(detail.get("cause"), WHY["failed"])) + "。")
    if item["kind"] == "parked":
        lines.append(f"預計 {clock(detail['until'], now)} 繼續，不用回覆。" + (f"原因：{WHY[detail['cause']]}。" if detail.get("cause") in WHY else ""))
    if body:
        lines.append(quote(body, dict(ask=ROOM, look=ROOM, done=600).get(item["kind"], 400), item["kind"] == "ask"))
    shown = detail.get("preview") and detail["preview"] in "".join(lines)
    places = [f"[打開工單]({link})" if link else "", "預覽 " + detail["preview"] if detail.get("preview") and not shown else ""]
    if any(places):
        lines.append("　".join(p for p in places if p))
    return "\n\n".join(lines)


def hint(item):
    if item["kind"] == "done":
        return DONE
    if item["kind"] == "stopped":
        return "回「繼續」我就再接一次，或直接寫要怎麼做。"
    if item["kind"] == "look":
        return "沒問題就回「可以」，要改就直接寫。"
    if item["detail"].get("twice"):
        return "這張卡第二次問你。你的回答我會留在卡上，但要請你到看板放行，它才會繼續。"
    return "直接在這裡回就好，工作會繼續。"


def notice(parts):
    """parts: [(item, section text)]. One message, however many matters."""
    waiting = [i for i, _ in parts if i["kind"] in ("ask", "look", "stopped")]
    if len(parts) == 1:
        item, body = parts[0]
        return "\n\n".join(p for p in (f"**{head(item)}**", body, hint(item)) if p)
    lines = [f"**有 {len(parts)} 件事" + ("在等你**" if len(waiting) == len(parts) else "要告訴你**" + (f"，其中 {len(waiting)} 件在等你" if waiting else ""))]
    for n, (item, body) in enumerate(parts, 1):
        lines += [f"**{n}. {head(item)}**", body]
    lines.append(f"回覆時請寫是哪一件，例如{example(waiting[0], [i for i, _ in parts])}。我會照原話寫回去。" if waiting else DONE)
    return "\n\n".join(p for p in lines if p)


def news(said):
    """A message of ours in a turn that the user did not start: something waits, is done or has stopped."""
    return said if said.startswith(NEWS) else NEWS + said.removeprefix(SIGN)


def lead(card, items=(), told=False):
    """In front of an agent's own report about a card. A line of its own, as the report may start with a list or a heading. `items`: the open questions in this message,
    all behind the report, or with `told` some of them in it.
    Nothing for a card that Hermes tries again or that goes on to somebody else, unless there are items."""
    state = {"done": HEAD["done"], "blocked": HEAD["stopped"], "triage": HEAD["stopped"]}.get(card["status"])
    parts = [f"看板卡 {card['id']} {state}：{brief(card['title'])}"] * bool(state) + [f"{names(items)} {WITHIN if told else BELOW}"] * bool(items)
    return NEWS + "。".join(parts) if parts else ""


def timed(job):
    """In front of an agent's report about a scheduled task. `job`: its name, or "" when Hermes does not tell it."""
    return NEWS + (f"排程「{brief(job)}」：" if job.strip() else "排程結果：")


def unled(said):
    """An answer without the line that `lead` or `timed` put there. It is neither the agent's word nor a notice, and the title in it may name any issue."""
    return LEAD.sub("", said)


def seen(found):
    """What the chat has seen of a question once this was shown there."""
    return dict(comment=found.get("comment") or "", preview=found.get("preview") or "", gist=found.get("gist") or "")


def handover(item, body):
    """(title, body) of the card with which an agent gets a matter before the user does. When the agent asks something there, the title stands behind "在等你決定"."""
    return f"{item['code']} {' '.join(item['title'].split())}", f"**{head(item)}**\n\n{body}\n\n---\n\n{HANDOVER}"


def handled(parts):
    """What became of the cards of agents. parts: [(profile, item, what the agent wrote, whether it finished)]. No numbers in front, as nothing here waits for an answer."""
    out = []
    for who, item, said, done in parts:
        title = " ".join(item["title"].split())[:80]
        out.append(f"**{who} 處理好了 {name(item)}：{title}**" if done else f"**{who} 處理 {name(item)} 時中斷了：{title}**")
        out += [] if done and said else ["它沒有寫結果。"] if done else ["這件事沒有做完，請打開工單看停在哪裡。" + ("它最後寫的是：" if said else "")]
        out += [quote(said)] if said else []
        out += [f"[打開工單]({item['url']})"] if item["url"] else []
    return "\n\n".join(out + [DONE] * all(done for *_, done in parts))


def passed(words, asked):
    """The user's answer to the question of an agent, as it goes to the issue when the agent forgot it. The answer stands first, and the question wakes nobody."""
    asked = " ".join(MENTION.sub(r"\1", asked).split())
    return words.strip() + (f"\n\n（這是回答代理在看板卡上問的：「{asked[:400]}」）" if asked else "")


def reported(said):
    """This message is such a report. It tells what an agent did, and not how the issue stands."""
    return bool(re.match(r"\*\*\S+ 處理(?:好了 | (?:看板卡 )?\S+ 時中斷了：)", said.removeprefix(NEWS)))


def told_in(item, said):
    """This message is a notice about the item, and not only one that mentions its number."""
    return head(item) + "**" in said


def listed_in(item, said):
    """This message asks which of several matters was meant, and the item is one of them."""
    return said.startswith(SIGN) and bool(re.search(r"\n(?:-|\d+\.) " + re.escape(head(item)), said))


def handed(names, said):
    """A step in which work goes to somebody else."""
    if not names:
        return said
    for name in names:
        said = said.removeprefix("@" + name).lstrip(" ,，、:：")
    return f"交給 {'、'.join(dict.fromkeys(names))}" + ("：" + said if said else "")


def data(n, count):
    """The title of a card that only the apps read."""
    return f"最近的工作 {n}/{count}（給 Talaria App 顯示用，不用處理）"


ANSWERED = "使用者在對話裡回答：「"          # how an answer stands on a card
LEFT = "這件事先交給了代理，但代理沒接手，所以改來問你。"
LOOKED = "這件事先交給了代理。它看過就結束了卡片，但工單上還沒有人回答，所以改來問你。"
SECOND = "這件事先交給了代理，但代理沒接手完：它在同一張卡問了第二題，而一張卡只能問一次，所以改來問你。"
HANDOVER = """這件事先交給你看。使用者只想在事情做完，或真的需要他的時候收到訊息：

1. 先重讀工單，以工單現在的內容和狀態為準，再拿結果對照工單原本的要求。
2. 結果沒問題，也沒有事情要使用者決定的話，在工單上寫一段簡短的結論，把工單設成 done，再結束這張卡。摘要是給使用者看的：先寫結論，用白話，不放內部編號和 hash，寫明哪些沒有測到，附上連結。
3. 少了什麼或做錯了，就在工單上寫清楚缺什麼，指名要補的代理，把工單設回 in_progress，再結束這張卡。驗收還沒做完就先拿預覽來的，也一樣退回，請它驗收完再來。這些不會告訴使用者。
4. 代理問的事不在第 5 點裡，而且照你自己的規則就能決定的話，在工單上回答它，讓它繼續，再結束這張卡。
5. 這些一定要問使用者，不能替他決定或核准：合併到 main、上線、花錢、刪除資料、改變範圍，以及要他自己試用、登入或授權的事。不要替他寫「可以」，也不要替他放行。
6. 要問使用者的話，不要結束這張卡，用 needs_input 停下它，理由只寫一題，寫明結論、你的建議和連結。回答會出現在這張卡上。你接著做的時候，先把回答寫到工單上，再結束這張卡。
7. 只在卡片上寫摘要不夠。工單上什麼都沒寫的話，使用者會收到原本那件事。
8. 一張卡只能問一題。問第二題的話，卡片會收回，整件事改由使用者處理。
9. 處理時開了新的工單，就把單號也寫進摘要。"""
BATCH = "這是同一批最後做完的一張，整批都結束了。"
UNSIGNED = "Multica 恢復後，這張卡會自己拿掉。"
SWITCH = "再打開 Focus 之後，這張卡會自己拿掉。"
OLD = "這件事後來有新的進展，這則不用處理了。"
AGAIN = "這則提醒重複了，內容和前一則一樣，不用處理。"
TEST = "**測試通知**\n\n收到這則就表示通知走得通。之後有事情等你、做完了或停住了，會像這樣出現在交代工作的那個對話。"
MINE = "這塊看板由 Focus 管理，請不要更動上面的卡片。要回答的話，請使用者直接在對話裡說。"
TWICE = "使用者對 {code} 的回答由 Focus 處理，不要自己再寫一次。"


LISTED = re.compile(r"(?m)^(?:\*\*)?1\. ")          # one of our texts shows numbered matters. What others wrote stands behind a ">"
MOST = 6                                            # so many matters fit into a question which one was meant


def over(items):
    return f"{names(items)} 後來有新的進展，這則不用處理了。" if items else OLD


def elsewhere(items):
    return f"{names(items)} 剛才已經在另一個對話告訴你了，在那邊回答就好。"


def resumed(item, who, ran):
    return f"{SIGN}已請 {who} 接續 {name(item)}。" + ("" if ran else "還沒看到它開工，我會繼續看，沒開工會再告訴你。")


def stuck(item, why):
    return f"{SIGN}還沒接上 {name(item)}：{WHY[why]}。處理好請再回一次「繼續」。"


def idle(item):
    done = f"已請代理接續 {name(item)}" if item["kind"] == "stopped" else f"你的話已經寫回 {name(item)}"
    return f"{SIGN}{done}，但過了 3 分鐘還沒有代理開工。"


NOTHING = SIGN + "這句話沒有寫回任何工單。要寫回的話，請加上單號再說一次。"
NONE = SIGN + "這句話我沒有寫回工單。要寫回的話，請加上單號再說一次。"
MORE = SIGN + "除了上面寫明的，其他都沒有寫回。"
PLAIN = str.maketrans("写进传贴复復记录转达诉报还没无经帮将单", "寫進傳貼覆覆記錄轉達訴報還沒無經幫將單")      # simplified characters, for the patterns below
VERB = r"((?:寫|傳|送|貼|回覆)[回進入到在給]|回覆|回了|留言|記錄|更新|同步|轉達|轉告|告訴|通知|核准|放行|回報)"
CLAIM = re.compile(rf"(?<!代理)(?:已經?|幫你|替你|代你|照你的話|照原話)(?:幫你|替你|代你|照你的話|照原話)?(?:[把將][^。！？!?\n]{{1,60}}?)?(?:在[^。！？!?\n]{{1,40}}?)?{VERB}"
                   r"|(?<!代理)(?<!的)((?:寫|傳|送|貼)[回進入到]|回覆|留言|轉達|放行)[^。！？!?，,\n]{0,16}?了"
                   r"|(\b(?:posted|recorded|commented|replied|written|added a comment|updated|released|approved|I(?:'ve| have)? told)\b)", re.I)
DENIES = re.compile(r"[不沒未無]|尚|還要|\b(?:not|never|no|cannot|can't|haven't|hasn't|didn't)\b", re.I)
PLACE = re.compile(r"工單|看板卡|卡片|(?:寫[回進入]|[新覆言步寫傳送貼]到)\s*Multica|Multica issue")
QUOTED = re.compile(r"「[^」]{0,2000}」|『[^』]{0,2000}』|“[^”]{0,2000}”|‘[^’]{0,2000}’|\"[^\"\n]*\"|`[^`\n]*`|(?<!\w)'[^'\n]*'(?!\w)")


def number(code):
    return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(code)}(?![A-Za-z0-9_])", re.I)


def claims(said, codes=(), place=True):
    """Which of the numbers this answer says something was written to. With `place` also [""], for a claim about an issue or a card without such a number."""
    # A quotation is what was said, not whether it was written. Only a number in it still counts.
    said = QUOTED.sub(lambda m: " ".join(c for c in codes if number(c).search(m[0])) or "…", said.translate(PLAIN))
    found = []
    for line in re.split(r"[。！？!?；;\n]", said):
        ends = [(m.start(), m.end(m.lastindex)) for m in CLAIM.finditer(line)]
        if any(not DENIES.search(line[max(line.rfind(c, 0, start) for c in "，,：:") + 1:end]) for start, end in ends):
            found += [c for c in codes if number(c).search(line)] or [""] * bool(place and PLACE.search(line))
    return list(dict.fromkeys(found))


def none(codes):
    return f"{SIGN}這句話沒有寫回 {'、'.join(codes)}。要寫回的話，請加上單號再說一次。"


def honest(said, codes):
    """The model's words without the lines in which it speaks as the plugin."""
    lines = FAKE.sub("", said).splitlines(keepends=True)
    return "".join(x for x in lines if not re.match(r"[^\w\n]*Focus[*_` ]*[：:︰]", x, re.I) or not any(number(c).search(x) for c in codes)).strip()


ASIDE = "這句話沒有當成回答，所以沒有寫回。"


def open_still(items, part=False, files=False):
    """`part`: another part of the message was written, and its receipt stands above. `files`: it came with an attachment."""
    said, sent = "" if part else "附件沒辦法寫回工單，所以這句話沒有寫回。" if files else ASIDE, [i for i in items if i.get("sending")]
    left = [i for i in items if i not in sent]
    if left:
        said += f"{names(left)} {'沒有寫回，' if part else ''}還在等你，要回答請寫成{example(left[0])}這樣。"
    if sent:
        said += f"你先前給 {names(sent)} 的話還在送，要停下來請寫「{sent[0]['code']} 先不要」。"
    return SIGN + said


def partly(done, left=()):
    """For the model, when Focus dealt with a part. The user sees the receipt above the model's answer."""
    return (f"Focus is dealing with the part of this message about {', '.join(done)}, and the user sees above your answer how that stands. Do not write, repeat or mention it. "
            + (f"Nothing was written for {', '.join(left)}, so never say that it was. " if left else "") + "Answer only the rest of the message.")


def later(codes):
    """For the model, when the user added another message while Focus was dealing with the first one."""
    return (f"Focus has dealt with the user's earlier message about {', '.join(codes)}, and the user sees above your answer how that stands. The user has sent another message since. "
            "Answer that one. If it changes the earlier answer, write the change there yourself if you can, and otherwise say plainly that it is not written yet.")


def brief(words):
    words = " ".join(re.sub(r"(?m)^>\s?", "", words).split())
    return words if len(words) <= 60 else words[:59] + "…"


def example(item, listed=()):
    """`listed`: the numbered matters above it. When one issue stands there twice, only the place tells which is meant."""
    codes = [i["code"] for i in listed]
    mark = listed.index(item) + 1 if len(set(codes)) < len(codes) else item["code"]
    return f"「{mark} {'繼續' if item['kind'] == 'stopped' else '可以'}」"


def recorded(item, words, started, twice=False, masked=False):
    said = f"{SIGN}已照你的話寫回 {name(item)}：「{brief(words)}」。"
    if masked:
        said += "其中像電話或金鑰的部分被 Hermes 遮掉了，請到看板補上。"
    if twice:
        return said + "這張卡第二次問你，請到看板放行，它才會繼續。"
    return said + (started or "還沒看到它開工，我會繼續看，沒開工會再告訴你。")


def besides(codes):
    """Behind a receipt, when the words that were written mention other issues too."""
    return f"這句話沒有寫到 {'、'.join(codes)}。"


def unsure(item, words):
    return f"{SIGN}你的話已經送到 {name(item)}：「{brief(words)}」，但還讀不回來確認。我會繼續看，確認了會在這裡告訴你。"


def which(items):
    several, more = len(items) > 1, len(items) - MOST
    names_ = "\n".join((f"{n}. " if several else "- ") + head(i) for n, i in enumerate(items[:MOST], 1)) + (f"\n- 還有 {more} 件" if more > 0 else "")
    start = f"現在有 {len(items)} 件事在等你" if several else "這個對話裡還有這件在等你"
    return f"{SIGN}{start}，不確定你回的是{'哪一件' if several else '不是它'}，所以還沒寫回：\n{names_}\n\n請加上{'號碼或' if several else ''}單號再說一次，例如{example(items[0], items[:MOST])}。"


def newer(item, words, body):
    """Something else was asked after what the user has just answered."""
    return f"{SIGN}{name(item)} 後來又有新的留言，所以「{brief(words)}」還沒寫回。請看過再回一次：\n\n" + notice([(item, body)])


def expired(*items):
    return f"{SIGN}{names(items)} {'那一題' if len(items) == 1 else '這幾題'}已經不用回了，後來有新的進展，所以沒有寫回。"


REASON = dict(refused="Multica 沒有接受", down="現在連不上 Multica", board="Hermes 看板沒有接受", broke="剛才出了錯")
HELD = "卡片還沒放行，我會繼續試，好了會在這裡告訴你。"
FREED = "卡片已經放行，一分鐘內會開工。"
MOVED = "卡片後來已經有進展。"


def failed(item, reason):
    return f"{SIGN}還沒寫回 {name(item)}：{REASON[reason]}。我會繼續試，寫好會在這裡告訴你。"


def taken(run):
    return f"{run['agent'] or '代理'} 已經接手。" if run else ""


def lost(item, words, there=False):
    """Given up. `there`: the words did arrive, but the rest of it never worked."""
    if there and item["code"].startswith("t_"):
        return f"{SIGN}你的話已經留在 {name(item)}：「{brief(words)}」，但一直放行不了。請到看板自己放行，我不會再試。"
    if there:
        return f"{SIGN}你的話寫進 {name(item)} 了，但一直讀不回來確認：「{brief(words)}」。請打開工單看一下，我不會再試。"
    return f"{SIGN}你的話一直寫不進 {name(item)}：「{brief(words)}」。請打開工單自己貼上，我不會再試。"


def off(since, now):
    return f"Focus 關著，這份清單停在 {clock(since, now)}"


def unread(since, now):
    return f"讀不到 Multica，這份清單停在 {clock(since, now)}"
