"""Reads and writes Multica through its own command line program. Records out have the shape that rules.py describes.

A pass reads the lists and then only the issues that moved. Runs and wakeups change without a trace on the issue, so
those are also read where something is running or due, and for a tenth of the quiet issues each time.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from .rules import CLOSED

log = logging.getLogger("talaria-focus")
DAY = 86400
OVERLAP = 600       # clocks differ and lists may come from a copy that lags
KEEP = 600          # names and machines
AT_ONCE = 4
FEW = 3             # the server may stay silent about the history of so many issues before Multica itself counts as away
QUOTA = 5 * 3600    # by then an account usually has quota again
NETWORK = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR")
FIELDS = ("id,identifier,title,status,status_category,assignee_type,assignee_id,parent_issue_id,blocked_by,blocked_count,"
          "created_at,updated_at,revision,project_id,creator_type,creator_id,metadata")
BUILT_IN = ("backlog", "todo", "in_progress", "in_review", "blocked", "done", "cancelled")
SAME = {"unstarted": "todo", "started": "in_progress", "closed": "cancelled"}       # the other categories carry a built-in name
ENDED = ("completed", "failed", "cancelled")
PARTS = {"timeline": ("issue", "timeline"), "runs": ("issue", "runs"), "wakeups": ("issue", "wakeup", "list")}
MOVES = ("status_changed", "duplicate_unmarked")      # taking the mark off can move the status and is then the only row for it
UNSHOWN = "multica shows an issue but not its history"
HISTORY = ("since", "mover", "moves", "comments", "handoffs", "runs", "wakeups")             # what the lists do not tell


class Down(Exception):
    """Multica could not be read or written just now. `sent` is False when a write certainly did not happen, None when
    unknown. `http` is the server's answer when there was one."""

    def __init__(self, text, sent=False, http=None):
        super().__init__(text)
        self.sent, self.http = sent, http


class Missing(Down):
    """The thing itself is not there (any more)."""


def home(row):
    """The chat that ordered this issue, as it was written on it when it was opened: "profile/chat id". Anything else counts as nothing."""
    said = (row.get("metadata") or {}).get("hermes_chat")
    found = re.fullmatch(r"([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)", said) if isinstance(said, str) else None
    return dict(profile=found[1], chat_id=found[2]) if found else None


def seconds(stamp):
    return datetime.fromisoformat(stamp).timestamp() if stamp else None


def stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def failure(done, writing):
    """The exception for a failed command. Debug lines can hold what people wrote, so only the number is taken from them."""
    http = re.search(r"\[debug\] http: \S+ \S+ status=(\d+)", done.stderr)
    http = int(http[1]) if http else None
    lines = [x.strip() for x in done.stderr.split("[debug]")[0].splitlines() if x.strip()]
    first = next((x for x in lines if not x.lower().startswith(("warning", "the comment may"))), f"multica ended with {done.returncode}")
    refused = http is not None and 400 <= http < 500 and http != 409      # 409 also means that the first attempt is still at work
    unsent = refused or done.returncode in (3, 4, 5) or done.returncode == 2 and "may have been posted" not in done.stderr
    return (Missing if done.returncode == 4 else Down)(first[:200], False if unsent or not writing else None, http)


def parse_runs(rows):
    """Oldest first, as the server lists the newest first."""
    out = [dict(id=r["id"], agent=r["agent_id"], runtime=r["runtime_id"] or "", at=seconds(r["created_at"]), ended=seconds(r["completed_at"]),
                state=r["status"] if r["status"] in ENDED else "live", reason=r.get("failure_reason") or "", leader=bool(r.get("is_leader_task")),
                trigger=[c for c in (r.get("trigger_comment_id"), *(r.get("coalesced_comment_ids") or [])) if c],
                parent=r.get("parent_task_id") or "") for r in reversed(rows)]
    return sorted(out, key=lambda r: r["at"])


def parse_wakeups(rows):
    return [dict(id=w["id"], kind=w["kind"], next=seconds(w["next_fire_at"]), expires=seconds(w["expires_at"])) for w in rows if w["enabled"]]


def unclicked(record):
    """A question card still waits here. Dismissing one leaves no trace on the issue."""
    return record["status"] not in CLOSED and any(
        c.get("card") == "open" and not any(a["who"] == "member" and a["at"] > c["at"] for a in record["comments"]) for c in record["comments"])


def moving(record, now):
    """Its runs or wakeups may have changed by now."""
    return (any(r["state"] == "live" for r in record["runs"])
            or any(w["kind"] == "event" or (w["next"] or 0) <= now or (w["expires"] or now + 1) <= now for w in record["wakeups"]))


class Multica:
    def __init__(self, path="", profile="", home=None):
        self.path, self.profile, self.home = path, profile, str(home or Path.home())
        self.wait = 40
        self.issues, self.gone = {}, set()      # a chat turn and the worker share this: `issues` is replaced, never changed in place
        self.unread = {}                # what the lists show and whose history could not be read yet
        self._lock = threading.Lock()
        self._last = None               # the last good pass
        self._seen = {}                 # id -> when its runs were read
        self._again = set()             # a hand-off row is written just after its comment, so look once more
        self._told, self._lost = set(), set()       # found by reread() since the last pass
        self._kinds, self._site, self._me, self._cache = {}, None, None, {}

    # Commands

    def _binary(self):
        usual = ("/opt/homebrew/bin", "/usr/local/bin", self.home + "/.local/bin", self.home + "/.multica/bin")
        return shutil.which(os.path.expanduser(self.path) or "multica", path=os.pathsep.join((os.environ.get("PATH", ""), *usual)))

    def ready(self):
        folder = Path(self.home, ".multica", *(("profiles", self.profile) if self.profile else ()))
        return bool(self._binary()) and (folder / "config.json").is_file()

    def _run(self, *args, text=None):
        """(output, messages). Of our own environment only the way to the network goes along: inside an agent run the sign-in would be refused."""
        binary = self._binary()
        if not binary:
            raise Down("the multica command was not found")
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.home, "LC_ALL": "C", "MULTICA_DEBUG": "1", "MULTICA_HTTP_TIMEOUT": "20s"}
        env.update({k: v for k, v in os.environ.items() if k.upper() in NETWORK})
        given = dict(stdin=subprocess.DEVNULL) if text is None else dict(input=text)
        try:
            done = subprocess.run([binary, *(("--profile", self.profile) if self.profile else ()), *args], env=env, cwd=self.home,
                                  capture_output=True, encoding="utf-8", errors="replace", timeout=self.wait, **given)
        except subprocess.TimeoutExpired:
            raise Down("multica did not answer in time", False if text is None else None) from None
        except OSError as error:
            raise Down(f"multica could not be started: {error.strerror}") from None
        if done.returncode:
            raise failure(done, text is not None)
        return done.stdout, done.stderr

    def _json(self, *args):
        try:
            return json.loads(self._run(*args, "--output", "json")[0]) or []       # an empty list may be printed as null
        except ValueError:
            raise Down("multica gave an answer that is not JSON") from None

    def _found(self, *args):
        try:
            return self._json(*args)
        except Missing:
            return None

    def _each(self, silent, asked):
        """The answers to questions about single issues. None: not found. A fault with a few issues comes back as well, as it must not hold up the others."""
        def one(issue_id, *question):
            try:
                return self._found(*question, issue_id)
            except Down as error:
                if not error.http:
                    silent.add(issue_id)
                    if len(silent) > FEW:
                        raise
                return error
        return self._all([partial(one, *row) for row in asked])

    def _all(self, calls):
        with ThreadPoolExecutor(AT_ONCE) as pool:
            jobs = [pool.submit(call) for call in calls]
            try:
                return [job.result() for job in jobs]
            except Down:
                pool.shutdown(wait=False, cancel_futures=True)
                raise

    def _pages(self, *args):
        rows = []
        while True:
            # Sorted by creation, a new issue cannot push another one across the edge of a page.
            page = self._json("issue", "list", *args, "--sort", "created_at", "--limit", "100", "--offset", str(len(rows)), "--fields", FIELDS)
            rows += page["issues"] or []
            if not page["has_more"]:
                return rows

    # People and machines

    def me(self):
        if not self._me:
            row = self._json("user", "profile", "get")
            self._me = dict(id=row["id"], name=row["name"] or "")
        return self._me

    def _kept(self, name, fresh, make, *args):
        at, value = self._cache.get(name, (0, None))
        if fresh or value is None or time.monotonic() - at > KEEP:
            # `agent list` also prints keys and settings. Only what `make` picks stays.
            value = {row["id"]: make(row) for row in self._json(*args)}
            self._cache[name] = time.monotonic(), value
        return value

    def agents(self, fresh=False):
        return self._kept("agents", fresh, lambda r: dict(name=r["name"], runtime=r["runtime_id"] or "", archived=bool(r["archived_at"])),
                          "agent", "list", "--include-archived")

    def machines(self, fresh=False):
        return self._kept("machines", fresh, lambda r: dict(name=r.get("custom_name") or r["name"], online=r["status"] == "online"), "runtime", "list")

    def leads(self):
        """The agent that leads each project for the user."""
        return self._maybe("projects", lambda r: r.get("lead_agent_id") or "", "project", "list")

    def leaders(self):
        """The agent that leads each squad."""
        return self._maybe("squads", lambda r: r.get("leader_id") or "", "squad", "list")

    def _maybe(self, name, make, *args):
        """Like _kept, for what is good to know. A Multica that has none, or does not tell, must not hold up the rest."""
        try:
            return self._kept(name, False, make, *args)
        except Down as error:
            log.warning("talaria-focus: the %s cannot be read: %s", name, error)
            known = self._cache.get(name, (0, {}))[1]
            self._cache[name] = time.monotonic(), known                 # not again for every issue
            return known

    def spent(self, runtime):
        """The last run there ended for want of quota, and not long ago. A cancelled run says nothing about the account."""
        ended = [r for i in self.issues.values() for r in i["runs"] if r["runtime"] == runtime and r["ended"] and r["state"] != "cancelled"]
        newest = max(ended, key=lambda r: r["ended"], default=None)
        return bool(newest) and newest["state"] == "failed" and "quota" in newest["reason"] and time.time() - newest["ended"] < QUOTA

    # Records

    def _learn(self):
        """What a record needs besides its own rows. An issue can still sit in an archived status."""
        rows = self._json("issue-status", "list", "--include-archived")
        self._kinds = {k: k for k in BUILT_IN} | {r["key"]: r["key"] if r["key"] in BUILT_IN else SAME.get(r["category"], r["category"]) for r in rows}
        if self._site is None:
            shown = re.search(r"(?m)^app_url:\s*(https?://\S+)", self._run("config", "show")[0])
            slug = self._json("workspace", "get")["slug"]
            self._site = f"{shown[1].rstrip('/')}/{slug}/issues/" if shown and slug else ""
        self.agents()

    def _status(self, row):
        return self._kinds.get(row["status"]) or row.get("status_category") or row["status"]

    def _listed(self, row):
        """A record without its history. The last change stands in for the time of the status."""
        held = [b["identifier"] for b in row["blocked_by"] or [] if not b["closed"]]
        return dict(id=row["id"], code=row["identifier"], title=row["title"], url=self._site and self._site + row["identifier"],
                    status=self._status(row), since=seconds(row["updated_at"]), mover="", created=seconds(row["created_at"]),
                    assignee=dict(type=row["assignee_type"] or "", id=row["assignee_id"] or ""), parent=row["parent_issue_id"] or "",
                    blockers=held or ["?"] * bool(row["blocked_count"]),      # counted, but in a project we may not see
                    # Without a word about it nobody knows who opened it, and that must not pass for an agent.
                    creator=(row.get("creator_id") or None) if row.get("creator_type") == "member" else "" if row.get("creator_type") else (self.issues.get(row["id"]) or {}).get("creator"),
                    lead=self.leads().get(row.get("project_id"), "") if row.get("project_id") else "",
                    children=[], home=home(row), leader=self.leaders().get(row["assignee_id"], "") if row["assignee_type"] == "squad" else "",
                    revision=row["revision"], moves=[], comments=[], handoffs=[], runs=[], wakeups=[])

    def _fill(self, record, part, rows):
        if part == "runs":
            record["runs"] = parse_runs(rows)
        elif part == "wakeups":
            record["wakeups"] = parse_wakeups(rows)
        else:
            names, acts = self.agents(), [(r, r.get("details") or {}) for r in rows if r["type"] == "activity"]
            move = next((r for r, d in reversed(acts) if r["action"] in MOVES and self._kinds.get(d.get("to"), d.get("to")) == record["status"]), None)
            own = bool(move) and move["actor_type"] == "member" and move["actor_id"] != self.me()["id"]           # a colleague is not the user
            record.update(since=seconds(move["created_at"]) if move else record["created"], mover="other" if own else move["actor_type"] if move else "")
            record["moves"] = [dict(at=seconds(r["created_at"]), by=r["actor_id"], name=r.get("actor_name") or names.get(r["actor_id"], {}).get("name", ""),
                                    to=self._kinds.get(d.get("to"), d.get("to"))) for r, d in acts if r["action"] in MOVES]
            record["comments"] = [dict(id=r["id"], at=seconds(r["created_at"]), who=r["actor_type"], by=r["actor_id"],
                                       name=r.get("actor_name") or names.get(r["actor_id"], {}).get("name", ""), text=r.get("content") or "",
                                       parent=r.get("parent_id") or "",
                                       **(dict(card="closed" if r.get("question_answered_at") else "open") if r.get("question") else {})) for r in rows if r["type"] == "comment" and not r.get("deleted_at")]
            record["handoffs"] = [dict(id=r["id"], at=seconds(r["created_at"]), by=r["actor_id"], kind=d["kind"], reason=d.get("reason") or "",
                                       to=d.get("to_id") or "", comment=d.get("comment_id") or "") for r, d in acts if r["action"] == "squad_handoff"]

    def read(self, now, last=None):
        self._learn()
        old, first = self.issues, self._last is None
        start = last if first else self._last
        floor = None if start is None else start - OVERLAP
        since = min(floor or now, now - DAY) if first else floor
        lists = self._all([partial(self._pages, "--status", ",".join(k for k, v in self._kinds.items() if v not in CLOSED)),
                           partial(self._pages, "--include-closed", "--updated-since", stamp(since), "--updated-until", stamp(now + OVERLAP))])
        rows, lost, silent = {}, set(), set()
        for row in lists[0] + lists[1]:
            if row["id"] not in rows or row["revision"] > rows[row["id"]]["revision"]:
                rows[row["id"]] = row
        astray = [i for i, r in old.items() if r["status"] not in CLOSED and i not in rows]
        for i, row in zip(astray, self._each(silent, [(i, "issue", "get") for i in astray])):
            if row is None:
                lost.add(i)
            elif not isinstance(row, Down):
                rows[i] = row

        # A lagging list may still show an older state than the one already read. A revision never goes back.
        records = {i: dict(old[i]) if i in old and row["revision"] < old[i]["revision"] else self._listed(row) for i, row in rows.items()}
        full, again = set(), set()
        for i, r in records.items():
            was = old.get(i)
            if was and was["revision"] == r["revision"]:
                r.update({k: was[k] for k in HISTORY})
                if unclicked(r):
                    full.add(i)
            elif was or r["status"] not in CLOSED or floor is not None and r["since"] >= floor:
                full.add(i)
                if was or now - r["since"] < OVERLAP:
                    again.add(i)
        records |= {i: dict(r) for i, r in (self.unread | old).items() if i not in records and i not in lost and (i in astray or r["since"] >= now - DAY)}
        full |= self._again & records.keys()
        light = {i for i, r in records.items() if i not in full and moving(r, now)}
        quiet = sorted((i for i, r in records.items() if r["status"] not in CLOSED and i not in full | light), key=lambda i: self._seen.get(i, 0))
        light.update(quiet[:-(-len(quiet) // 10)])

        jobs = [(i, part) for i in records if i in full | light for part in PARTS if i in full or part != "timeline"]
        answers = self._each(silent, [(i, *PARTS[part]) for i, part in jobs])
        broken = {i: got for (i, _), got in zip(jobs, answers) if isinstance(got, Down)}
        # A part that is not found is no proof: an old server or a proxy may not know that question.
        partly = list({i for (i, _), got in zip(jobs, answers) if got is None} - broken.keys())
        for i, row in zip(partly, self._each(silent, [(i, "issue", "get") for i in partly])):
            if row is None:
                lost.add(i)
            else:
                broken[i] = row if isinstance(row, Down) else Down(UNSHOWN)
        if broken and broken.keys() == {i for i, _ in jobs} - lost and (first or len(broken) > 1):      # then it is not about single issues
            raise next(iter(broken.values()))
        for (i, part), answer in zip(jobs, answers):
            if i not in broken and i not in lost:
                self._fill(records[i], part, answer)
        for i in lost:
            records.pop(i, None)
        unread = {}
        for i, error in broken.items():                 # as it was before, so that the next pass asks again
            if i not in self._again:
                log.warning("talaria-focus: the history of an issue cannot be read: %s", error)
            shown = records.pop(i)
            again.add(i)
            if i in old:
                records[i] = dict(old[i])
            else:
                unread[i] = shown
        below = {}
        for r in sorted((records | unread).values(), key=lambda r: (r["created"], r["code"])):
            if r["status"] not in CLOSED:
                below.setdefault(r["parent"], []).append(r["code"])
        for i, r in records.items():
            r["children"] = below.get(i, [])

        # Nothing was kept up to here, so a pass that broke off is simply done again.
        with self._lock:
            for i in old.keys() | self.issues.keys():
                seen = self.issues.get(i)
                if seen is old.get(i):
                    continue
                if not seen:                        # reread() looked while this pass was under way
                    records.pop(i, None)
                elif i not in records or seen["revision"] >= records[i]["revision"]:
                    records[i] = seen
                    again.add(i)
            changed = {i for i, r in records.items() if i in self._told or (i in old or i in full) and r != old.get(i)}
            self.gone = (lost & old.keys() | self._lost) - records.keys()
            self._seen = {i: now if i in full | light else self._seen.get(i, 0) for i in records}
            self.issues, self.unread, self._last, self._again, self._told, self._lost = records, unread, now, again, set(), set()
        return changed

    def reread(self, issue_id, now):
        """What this finds is also reported by the next read()."""
        self._learn()
        row, parts = self._found("issue", "get", issue_id), []          # first, so that the history is never older than the status
        if row:
            below, *parts = self._all([partial(self._found, "issue", "children", issue_id)] + [partial(self._found, *PARTS[part], issue_id) for part in PARTS])
            if below is None or None in parts:
                if self._found("issue", "get", issue_id):
                    raise Down(UNSHOWN)
                row = None
        if not row:
            with self._lock:
                if issue_id in self.issues:
                    self.issues = {i: r for i, r in self.issues.items() if i != issue_id}
                    self._lost.add(issue_id)
            return None
        record = self._listed(row)
        for part, answer in zip(PARTS, parts):
            self._fill(record, part, answer)
        children = [c for group in below["stages"] + [dict(issues=below["unstaged"])] for c in group["issues"] if self._status(c) not in CLOSED]
        record["children"] = [c["identifier"] for c in sorted(children, key=lambda c: (seconds(c["created_at"]), c["identifier"]))]
        with self._lock:
            if record != self.issues.get(issue_id):
                self._told.add(issue_id)
                self._again.add(issue_id)
            self.issues, self._seen[issue_id] = self.issues | {issue_id: record}, now
        return record

    # Writing

    def comment(self, issue_id, text, parent, key):
        """The same key again returns the comment that is already there."""
        out, _ = self._run("issue", "comment", "add", issue_id, "--content-stdin", *(("--parent", parent) if parent else ()),
                              "--idempotency-key", key, "--output", "json", text=text)
        try:
            return dict(id=json.loads(out)["id"])
        except (ValueError, KeyError, TypeError):
            raise Down("multica gave an answer that is not a comment", None) from None

    def started(self, issue_id, comment_id):
        """An automatic retry is a new row with the same comment. It belongs to the run it repeats."""
        rows = [r for r in reversed(self._json(*PARTS["runs"], issue_id))
                if comment_id == r.get("trigger_comment_id") or comment_id in (r.get("coalesced_comment_ids") or [])]
        if not rows:
            return dict(count=0, state="none", agent="", run="", failed="")
        ids = {r["id"] for r in rows}
        run = next((r for r in reversed(rows) if r["status"] not in ENDED), rows[-1])
        state = "ended" if run["status"] in ENDED else "running" if run["status"] == "running" else "waiting"
        failed = run.get("failure_reason") or run["status"] if run["status"] in ("failed", "cancelled") else ""
        return dict(count=sum(r.get("parent_task_id") not in ids for r in rows), state=state, run=run["id"], failed=failed,
                    agent=self.agents().get(run["agent_id"], {}).get("name", ""))
