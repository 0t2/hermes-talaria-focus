"""Does a tool call of an agent write a comment on that issue, start its work or release that card?"""
from itertools import islice
import re

BREAK = r"""['",\s]{1,12}"""
# Options with their values may stand between the words of a command. Every gap is bounded, so that a long line takes milliseconds.
VALUE = rf"""(?:[=\s]{{1,4}}(?:'[^'\n]{{0,200}}'|"[^"\n]{{0,200}}")|(?:=|{BREAK})[^\s'",-][^\s'",]{{0,200}})"""
OPTION = rf"""(?:{BREAK}--?[A-Za-z][\w-]{{0,40}}{VALUE}?){{0,4}}"""
VERB = re.compile(rf"""\bissue{OPTION}{BREAK}(?:comment{OPTION}{BREAK}(?:add|(update|delete))|rerun|status|update|assign|wakeup{OPTION}{BREAK}create)\b['"]?""")
CARD = re.compile(r"""\bkanban\b[^|;&\n]{0,200}?['",\s](?:comment|unblock|complete|promote|block|edit|reassign)\b['"]?""")
HTTP = re.compile(r"""/api/issues/([^/\s'"]{1,80})/comments\b""")
POST = re.compile(r"""-X\s*['"]?POST|--request[ =]['"]?POST|\s(?:-d|--data|--json)\b|\.post\(|['"]POST['"]""")
WORD = re.compile(r"""[rfbu]?'([^']*)'|[rfbu]?"((?:\\.|[^"\\])*)"|([\n;|&\])])|([^\s'",;|&\[\]()]+)""", re.I)
ALONE = ("--content-stdin", "--allow-external-file", "--steer-active")


def named_in(code, at, shell):
    """The arguments behind a command that are no options, up to its end. A None stands for a variable."""
    skip = False
    for m in islice(WORD.finditer(code, at, at + 4000), 200):
        if m[3]:
            if m[3] == "\n" and not shell:
                continue
            return
        word = next((g for g in (m[1], m[2]) if g is not None), m[4])
        if skip or word.startswith("-"):
            skip = not skip and "=" not in word and word not in ALONE
        else:
            yield None if re.search(r"[${}`]", word) or m[4] and not shell else word


def targets(tool, args):
    """The issues and cards that this call writes to, in small letters. A None stands for one that the call does not tell."""
    if tool in ("kanban_comment", "kanban_unblock", "kanban_complete", "kanban_block"):
        return {str(args.get("task_id") or "").lower() or None}
    if tool.startswith("mcp__"):
        name = set(re.split(r"[_\W]+", re.sub(r"(?<=[a-z])(?=[A-Z])", "_", tool.rpartition("__")[2]).lower()))
        ours = name & {"create", "add", "post", "update", "reply"} and name & {"comment", "comments", "issue", "issues"}
        return {v.strip().lower() for v in args.values() if isinstance(v, str)} or {None} if ours else set()
    code, shell = re.sub(r"\\\r?\n", " ", str(args.get(dict(terminal="command", execute_code="code").get(tool, "")) or "")), tool == "terminal"
    found = [None if m[1] else next(named_in(code, m.end(), shell), None) for m in islice(VERB.finditer(code), 50)] if "multica" in code else []       # update and delete only name the comment
    found += [one for m in islice(CARD.finditer(code), 50) for one in named_in(code, m.end(), shell)]
    found += [None if re.search(r"[${}]", m[1]) else m[1] for m in islice(HTTP.finditer(code), 50) if POST.search(code, max(0, m.start() - 300), m.end() + 300)]
    return {one and one.lower() for one in found}


def writes(tool, args, ids=None):
    """Without ids: to any issue or card. An issue that cannot be told from the call counts as one of the ids."""
    found = targets(tool, args)
    return bool(found) if ids is None else bool(found & {None, *(i.lower() for i in ids)})
