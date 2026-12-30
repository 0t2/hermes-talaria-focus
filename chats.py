"""Reading stored chats. A chat is {profile, chat_id}; chat_id is the first session id of the chat and never changes."""
from .text import unled


def profiles():
    from hermes_constants import get_default_hermes_root
    folder = get_default_hermes_root() / "profiles"
    return ["default"] + sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else ["default"]


def reader(profile):
    from persistence_assembly import open_persistence_reader, profile_scope
    return open_persistence_reader(profile_scope(profile).profile_dir, patience_s=2.0)


def find(session):
    """The chat a session belongs to, or None. A card only knows the session, not whose it was."""
    for profile in profiles():
        try:
            with reader(profile) as store:
                if store.sessions.get(session) is not None:
                    return dict(profile=profile, chat_id=str((store.lineage.lineage(session) or (session,))[0]))
        except Exception:                                   # a profile without any chat yet has no store
            continue
    return None


def rows(chat, limit=200):
    """The newest rows, oldest first. None when the chat is gone."""
    from persistence.conversation.messages import TranscriptRead, TranscriptView
    with reader(chat["profile"]) as store:
        if store.sessions.get(chat["chat_id"]) is None:
            return None
        tip = store.lineage.tip((store.lineage.lineage(chat["chat_id"]) or (chat["chat_id"],))[0])
        got = store.messages.read_transcript(tip, TranscriptRead(view=TranscriptView.DISPLAY, latest=True, limit=limit, include_lineage=True))
        return [r.as_wire_row() for r in got]


def words(row):
    content = row.get("content")
    return content if isinstance(content, str) else "\n".join(p.get("text") or "" for p in content or [] if isinstance(p, dict))


def answers(chat, since, limit=200):
    """What the assistant wrote there since a moment, without the line that Focus puts in front of a report."""
    return [unled(words(r)) for r in rows(chat, limit) or [] if r["role"] == "assistant" and (r["timestamp"] or 0) >= since]


def last(chat, now):
    """When the assistant last wrote there."""
    return max((r["timestamp"] for r in rows(chat) or [] if r["role"] == "assistant" and (r["timestamp"] or 0) <= now), default=0)
