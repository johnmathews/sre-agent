"""Persist conversation history to JSON files and load for resume.

Unified turn-based format used by both LangGraph (OpenAI) and SDK (Anthropic)
agent paths. One JSON file per session, keyed by session_id in the filename.

Schema:
    {
      "session_id": "abc12345",
      "title": "Why did prometheus alert fire...",
      "created_at": "ISO8601",
      "updated_at": "ISO8601",
      "turn_count": 3,
      "model": "gpt-4o-mini",
      "provider": "openai" | "anthropic",
      "owner": "alice",            # the web UI account; absent on files made before accounts
      "turns": [
        {"role": "user" | "assistant", "content": "...", "timestamp": "ISO8601"}
      ]
    }

Tool calls are NOT preserved in turns. The sidebar renders role/content only.

Ownership (docs/conversation-history.md, "Ownership"): every reader takes an ``owner``, either a username
(the web UI's routes: that account's files only) or ``ALL_OWNERS`` (the /mcp tools and the CLI: every file).
The agent code saves and loads without an owner argument and takes it from ``conversation_owner``, which the
routes set with ``owned_by``. With no owner set, ``save_turn`` and ``load_turns`` refuse (ERROR in the log),
so a code path that forgets ``owned_by`` fails closed. A file without an owner is nobody's until
``assign_unowned`` claims it.
"""

import contextlib
import enum
import glob
import json
import logging
import os
import re
import tempfile
from collections.abc import Iterator
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage

logger = logging.getLogger(__name__)


class _Scope(enum.Enum):
    ALL_OWNERS = "all owners"


ALL_OWNERS = _Scope.ALL_OWNERS
"""Every account's conversations: the operator's view (/mcp tools, CLI). Files saved in it record no owner."""

OwnerScope = str | _Scope
"""A username (that account's conversations only) or ``ALL_OWNERS``."""

# Who the agent's history calls act for; set with ``owned_by``. None (unset) refuses (see the module docstring).
conversation_owner: ContextVar[OwnerScope | None] = ContextVar("conversation_owner", default=None)


@contextlib.contextmanager
def owned_by(owner: OwnerScope) -> Iterator[None]:
    """Make ``owner`` the owner for history saved and loaded in this context (the agent's calls)."""
    token = conversation_owner.set(owner)
    try:
        yield
    finally:
        conversation_owner.reset(token)


def _owned(data: dict[str, Any], owner: OwnerScope) -> bool:
    """True for ``ALL_OWNERS``, or when the file names that owner (case ignored)."""
    if owner is ALL_OWNERS:
        return True
    found = data.get("owner")
    return isinstance(found, str) and isinstance(owner, str) and found.casefold() == owner.casefold()


def thread_key(session_id: str) -> str:
    """The agent's in-memory checkpointer thread for ``session_id`` as the current owner.

    Per account, so an id that one account deleted and another reuses never resumes the first one's messages.
    Usernames cannot contain ``/``, and with no owner set the key has an empty owner, which no account has.
    """
    owner = conversation_owner.get()
    if owner is ALL_OWNERS:
        return session_id
    return f"{owner.casefold() if isinstance(owner, str) else ''}/{session_id}"


# Maximum prior turns injected on resume (user+assistant pairs)
_MAX_HISTORY_TURNS = 20

# Title derived from first user message, truncated to this length
_MAX_TITLE_CHARS = 60

# File sentinel written after one-shot migration
_MIGRATION_MARKER = ".unified-format-v1"


class Turn(TypedDict, total=False):
    """Single conversation turn.

    Required keys: ``role``, ``content``, ``timestamp``.
    Optional ``user_timezone``: IANA timezone the conversation happened in
    (the device's tz at request time, or the deployment default when the
    client didn't send one). Absent on turns saved before this field existed.
    """

    role: str
    content: str
    timestamp: str
    user_timezone: str


class ConversationMetadata(TypedDict):
    """Metadata summary of a conversation (for list views)."""

    session_id: str
    title: str
    created_at: str
    updated_at: str
    turn_count: int
    model: str
    provider: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _find_existing_file(history_dir: str, session_id: str) -> str | None:
    """Find an existing conversation file for this session ID.

    Returns None, with a WARNING, for an ID that fails the path-safety rule, so a glob
    wildcard in ``session_id`` can never match another session's file.
    """
    if not _validate_session_id_path_safe(session_id):
        logger.warning("Rejected unsafe session_id in history lookup: %r", session_id[:80])
        return None
    # Names are YYYY-MM-DD_HHMMSS_<id>.json; match the id exactly, so "b" never finds "..._a_b.json".
    exact = re.compile(r"\d{4}-\d{2}-\d{2}_\d{6}_" + re.escape(session_id) + r"\.json")
    matches = [
        m for m in glob.glob(os.path.join(history_dir, f"*_{session_id}.json")) if exact.fullmatch(os.path.basename(m))
    ]
    return matches[0] if matches else None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _derive_title(first_user_message: str, max_chars: int = _MAX_TITLE_CHARS) -> str:
    """Derive a display title from the first user message.

    Collapses whitespace, strips edges, truncates to ``max_chars`` with a
    trailing ellipsis if longer.
    """
    collapsed = re.sub(r"\s+", " ", first_user_message).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 1].rstrip() + "\u2026"


def _atomic_write_json(filepath: str, payload: dict[str, Any]) -> None:
    """Atomically write JSON to disk (write-to-temp, rename)."""
    history_dir = os.path.dirname(filepath)
    fd, tmp_path = tempfile.mkstemp(dir=history_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(payload, f, indent=2, default=str)
        os.replace(tmp_path, filepath)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def _read_conversation_file(filepath: str) -> dict[str, Any] | None:
    """Read and parse a conversation JSON file. Returns None on error."""
    try:
        with open(filepath) as f:
            data: dict[str, Any] = json.load(f)
        return data
    except (json.JSONDecodeError, OSError):
        return None


def _validate_session_id_path_safe(session_id: str) -> bool:
    """Guard against path traversal and weird characters."""
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id))


# ---------------------------------------------------------------------------
# Save: append a single turn
# ---------------------------------------------------------------------------


def save_turn(
    history_dir: str,
    session_id: str,
    role: str,
    content: str,
    model: str,
    provider: str,
    timestamp: str | None = None,
    user_timezone: str | None = None,
    owner: OwnerScope | None = None,
) -> None:
    """Append a single turn to the conversation file. Never raises.

    Creates the file on first call. On subsequent calls, loads existing file,
    appends the turn, bumps updated_at and turn_count, re-writes atomically.
    Sets ``title`` only on the first user turn (or when no title exists yet).

    Args:
        history_dir: Directory containing conversation JSON files.
        session_id: Conversation session ID (8-char hex by convention).
        role: "user" or "assistant".
        content: The text content of the turn.
        model: LLM model name.
        provider: "openai" or "anthropic".
        timestamp: ISO8601 timestamp; defaults to now.
        user_timezone: IANA timezone the user was in when this turn happened.
            ``None`` skips the field, preserving backward compatibility with
            existing history files.
        owner: The account saving; defaults to ``conversation_owner``. A new file records it; a file owned by
            another account (or by nobody) is left alone and the turn is dropped, with a WARNING. With
            ``ALL_OWNERS`` a new file records no owner. With no owner at all nothing is saved (ERROR).
    """
    acting = owner if owner is not None else conversation_owner.get()
    if acting is None:
        logger.error("Not saving a turn to session '%s': no owner set (run the agent inside owned_by)", session_id)
        return
    try:
        _save_turn_inner(
            history_dir,
            session_id,
            role,
            content,
            model,
            provider,
            timestamp,
            user_timezone,
            acting,
        )
    except Exception:
        logger.exception("Failed to save turn for session '%s'", session_id)


def _save_turn_inner(
    history_dir: str,
    session_id: str,
    role: str,
    content: str,
    model: str,
    provider: str,
    timestamp: str | None,
    user_timezone: str | None,
    owner: OwnerScope,
) -> None:
    if not _validate_session_id_path_safe(session_id):
        logger.warning("Rejecting unsafe session_id: %r", session_id)
        return

    os.makedirs(history_dir, exist_ok=True)
    ts = timestamp or _now_iso()
    new_turn: Turn = {"role": role, "content": content, "timestamp": ts}
    if user_timezone:
        new_turn["user_timezone"] = user_timezone

    existing_path = _find_existing_file(history_dir, session_id)

    if existing_path:
        existing = _read_conversation_file(existing_path)
        if existing is None:
            # Corrupted file -- overwrite with a fresh payload
            existing = {"turns": [], "created_at": ts}
            if isinstance(owner, str):
                existing["owner"] = owner
        elif not _owned(existing, owner):
            logger.warning("Not saving a turn to session '%s': it belongs to another account", session_id)
            return
        turns: list[Turn] = existing.get("turns", [])
        turns.append(new_turn)
        title = existing.get("title", "")
        if not title and role == "user":
            title = _derive_title(content)
        payload: dict[str, Any] = {
            "session_id": session_id,
            "title": title,
            "created_at": existing.get("created_at", ts),
            "updated_at": ts,
            "turn_count": sum(1 for t in turns if t.get("role") == "user"),
            "model": model,
            "provider": provider,
            "turns": turns,
        }
        if existing.get("owner") is not None:
            payload["owner"] = existing["owner"]
        filepath = existing_path
    else:
        title = _derive_title(content) if role == "user" else ""
        payload = {
            "session_id": session_id,
            "title": title,
            "created_at": ts,
            "updated_at": ts,
            "turn_count": 1 if role == "user" else 0,
            "model": model,
            "provider": provider,
            "turns": [new_turn],
        }
        if isinstance(owner, str):
            payload["owner"] = owner
        datetime_prefix = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")
        filepath = os.path.join(history_dir, f"{datetime_prefix}_{session_id}.json")

    _atomic_write_json(filepath, payload)


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------


def load_turns(history_dir: str, session_id: str) -> list[Turn]:
    """Load all turns for a session as ``conversation_owner``. Empty if none, not that owner's, or on error.

    With no owner set it returns nothing and logs an ERROR.
    """
    owner = conversation_owner.get()
    if owner is None:
        logger.error("Not loading session '%s': no owner set (run the agent inside owned_by)", session_id)
        return []
    try:
        path = _find_existing_file(history_dir, session_id)
        if not path:
            return []
        data = _read_conversation_file(path)
        if data is None or not _owned(data, owner):
            return []
        turns: list[Turn] = data.get("turns", [])
        return turns
    except Exception:
        logger.debug("Failed to load turns for session '%s'", session_id, exc_info=True)
        return []


def load_turns_as_langchain_messages(
    history_dir: str,
    session_id: str,
    max_turns: int = _MAX_HISTORY_TURNS,
) -> list[BaseMessage]:
    """Load prior turns and convert to LangChain HumanMessage/AIMessage list.

    Used by the LangGraph path to inject prior context on cold-start resume
    (i.e. after a process restart when MemorySaver checkpointer is empty).
    Keeps the last ``max_turns`` user/assistant pairs.
    """
    turns = load_turns(history_dir, session_id)
    if not turns:
        return []
    recent = turns[-max_turns * 2 :] if len(turns) > max_turns * 2 else turns
    messages: list[BaseMessage] = []
    for turn in recent:
        role = turn.get("role", "")
        content = turn.get("content", "")
        if role == "user":
            messages.append(HumanMessage(content=content))
        elif role == "assistant":
            messages.append(AIMessage(content=content))
    return messages


def _format_turn_timestamp(raw: str) -> str:
    """Render an ISO timestamp as 'YYYY-MM-DD HH:MM UTC' for inline display.

    Returns an empty string for missing or unparseable values, so callers
    can tolerate legacy turns that lack timestamps.
    """
    if not raw:
        return ""
    try:
        ts = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def format_history_as_prompt(turns: list[Turn], new_message: str) -> str:
    """Format prior turns + new user message into a single prompt string.

    Used by the SDK path (stateless subprocesses) to stuff prior context
    into each query. Keeps the last ``_MAX_HISTORY_TURNS`` pairs.

    Each turn is annotated with its ISO timestamp so the agent can ground
    duration claims against when the turn actually happened — without this,
    a stale "X hours ago" claim from a prior turn looks current, compounding
    any earlier arithmetic mistake.
    """
    recent = turns[-_MAX_HISTORY_TURNS * 2 :] if len(turns) > _MAX_HISTORY_TURNS * 2 else turns
    if not recent:
        return new_message

    parts: list[str] = ["<conversation_history>"]
    for turn in recent:
        role = turn.get("role", "user")
        content = turn.get("content", "")
        ts_label = _format_turn_timestamp(turn.get("timestamp", ""))
        prefix = "Human" if role == "user" else "Assistant"
        if ts_label:
            parts.append(f"{prefix} [{ts_label}]: {content}")
        else:
            parts.append(f"{prefix}: {content}")
    parts.append("</conversation_history>")
    parts.append("")
    parts.append(f"Human: {new_message}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Conversation management (list, get, delete, rename)
# ---------------------------------------------------------------------------


def list_conversations(history_dir: str, *, owner: OwnerScope) -> list[ConversationMetadata]:
    """Return metadata for ``owner``'s conversations (every one for ``ALL_OWNERS``), most-recently-updated first.

    Corrupted files and non-unified files are skipped. Never raises.
    """
    try:
        return _list_conversations_inner(history_dir, owner)
    except Exception:
        logger.exception("Failed to list conversations in %s", history_dir)
        return []


def _list_conversations_inner(history_dir: str, owner: OwnerScope) -> list[ConversationMetadata]:
    if not os.path.isdir(history_dir):
        return []
    results: list[ConversationMetadata] = []
    for filepath in glob.glob(os.path.join(history_dir, "*.json")):
        data = _read_conversation_file(filepath)
        if data is None:
            logger.warning("Skipping corrupted conversation file: %s", filepath)
            continue
        if "turns" not in data or not _owned(data, owner):
            continue
        metadata: ConversationMetadata = {
            "session_id": data.get("session_id", ""),
            "title": data.get("title", ""),
            "created_at": data.get("created_at", ""),
            "updated_at": data.get("updated_at", ""),
            "turn_count": data.get("turn_count", 0),
            "model": data.get("model", ""),
            "provider": data.get("provider", ""),
        }
        results.append(metadata)
    results.sort(key=lambda m: m["updated_at"], reverse=True)
    return results


def prune_conversations(history_dir: str, max_age_days: int, now: datetime) -> int:
    """Delete conversation files last updated more than ``max_age_days`` before ``now``; return how many.

    ``max_age_days`` of 0 deletes nothing. A file that cannot be read or has no parseable ``updated_at`` is kept and
    logged: retention never deletes what it cannot date. A naive timestamp is UTC. Never raises.
    """
    if max_age_days <= 0 or not os.path.isdir(history_dir):
        return 0
    cutoff = now - timedelta(days=max_age_days)
    removed = 0
    for filepath in glob.glob(os.path.join(history_dir, "*.json")):
        data = _read_conversation_file(filepath)
        raw = data.get("updated_at") if data is not None else None
        try:
            updated = datetime.fromisoformat(raw) if isinstance(raw, str) else None
        except ValueError:
            updated = None
        if updated is None:
            logger.warning("Retention kept a conversation file it cannot date: %s", filepath)
            continue
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=UTC)
        if updated >= cutoff:
            continue
        try:
            os.unlink(filepath)
            removed += 1
        except OSError:
            logger.exception("Retention failed to delete conversation file: %s", filepath)
    return removed


class SearchResult(TypedDict):
    """A conversation that matched a search query, with matching snippets."""

    session_id: str
    title: str
    created_at: str
    updated_at: str
    turn_count: int
    model: str
    provider: str
    matches: list[dict[str, str]]  # [{"role": "user"|"assistant", "snippet": "..."}]


def search_conversations(
    history_dir: str, query: str, max_results: int = 20, *, owner: OwnerScope
) -> list[SearchResult]:
    """Search ``owner``'s conversations (every one for ``ALL_OWNERS``) for a query string (case-insensitive).

    Searches both titles and turn content. Returns conversations with
    matching snippets, ordered by most-recently-updated first.
    """
    try:
        return _search_conversations_inner(history_dir, query, max_results, owner)
    except Exception:
        logger.exception("Failed to search conversations in %s", history_dir)
        return []


def _search_conversations_inner(
    history_dir: str, query: str, max_results: int, owner: OwnerScope
) -> list[SearchResult]:
    if not os.path.isdir(history_dir) or not query.strip():
        return []

    query_lower = query.strip().lower()
    results: list[SearchResult] = []

    for filepath in glob.glob(os.path.join(history_dir, "*.json")):
        data = _read_conversation_file(filepath)
        if data is None or "turns" not in data or not _owned(data, owner):
            continue

        matches: list[dict[str, str]] = []

        # Search title
        title = data.get("title", "")
        if query_lower in title.lower():
            matches.append({"role": "title", "snippet": title})

        # Search turn content
        for turn in data.get("turns", []):
            content = turn.get("content", "")
            if query_lower in content.lower():
                # Extract a snippet around the match
                idx = content.lower().index(query_lower)
                start = max(0, idx - 60)
                end = min(len(content), idx + len(query_lower) + 60)
                snippet = content[start:end]
                if start > 0:
                    snippet = "..." + snippet
                if end < len(content):
                    snippet = snippet + "..."
                matches.append({"role": turn.get("role", ""), "snippet": snippet})

        if matches:
            results.append(
                {
                    "session_id": data.get("session_id", ""),
                    "title": title,
                    "created_at": data.get("created_at", ""),
                    "updated_at": data.get("updated_at", ""),
                    "turn_count": data.get("turn_count", 0),
                    "model": data.get("model", ""),
                    "provider": data.get("provider", ""),
                    "matches": matches[:5],  # Limit snippets per conversation
                }
            )

    results.sort(key=lambda r: r["updated_at"], reverse=True)
    return results[:max_results]


def get_conversation(history_dir: str, session_id: str, *, owner: OwnerScope) -> dict[str, Any] | None:
    """Return the full conversation payload, or None if not found or not ``owner``'s."""
    if not _validate_session_id_path_safe(session_id):
        return None
    path = _find_existing_file(history_dir, session_id)
    if not path:
        return None
    data = _read_conversation_file(path)
    return data if data is not None and _owned(data, owner) else None


def owner_conflict(history_dir: str, session_id: str, owner: str) -> bool:
    """True when ``session_id`` already has a file that ``owner`` does not own (another account's, or nobody's)."""
    path = _find_existing_file(history_dir, session_id)
    if not path:
        return False
    data = _read_conversation_file(path)
    return data is None or not _owned(data, owner)


def assign_unowned(history_dir: str, owner: str) -> int:
    """Give every conversation file without an owner to ``owner``; return how many changed."""
    changed = 0
    for filepath in glob.glob(os.path.join(history_dir, "*.json")):
        data = _read_conversation_file(filepath)
        if data is None or "turns" not in data or data.get("owner") is not None:
            continue
        data["owner"] = owner
        _atomic_write_json(filepath, data)
        changed += 1
    return changed


def delete_conversation(history_dir: str, session_id: str, *, owner: OwnerScope) -> bool:
    """Delete the conversation file if it is ``owner``'s. Returns whether a file was removed."""
    if not _validate_session_id_path_safe(session_id):
        return False
    path = _find_existing_file(history_dir, session_id)
    if not path:
        return False
    data = _read_conversation_file(path)
    if (data is None and owner is not ALL_OWNERS) or (data is not None and not _owned(data, owner)):
        return False
    try:
        os.unlink(path)
        return True
    except OSError:
        logger.exception("Failed to delete conversation file: %s", path)
        return False


def rename_conversation(history_dir: str, session_id: str, new_title: str, *, owner: OwnerScope) -> bool:
    """Update the title field. Returns whether the session existed and was ``owner``'s."""
    if not _validate_session_id_path_safe(session_id):
        return False
    path = _find_existing_file(history_dir, session_id)
    if not path:
        return False
    data = _read_conversation_file(path)
    if data is None or not _owned(data, owner):
        return False
    data["title"] = new_title.strip()
    data["updated_at"] = _now_iso()
    try:
        _atomic_write_json(path, data)
        return True
    except OSError:
        logger.exception("Failed to rename conversation: %s", path)
        return False


# ---------------------------------------------------------------------------
# Migration: old formats -> unified
# ---------------------------------------------------------------------------


def migrate_history_files(history_dir: str) -> dict[str, int]:
    """Convert legacy LangGraph and SDK history files to the unified format.

    Idempotent: writes a marker file after first run and subsequently no-ops.
    Never raises; per-file failures are logged and counted.

    Returns:
        dict with counts: {"migrated": N, "skipped": N, "failed": N}
    """
    counts = {"migrated": 0, "skipped": 0, "failed": 0}
    if not os.path.isdir(history_dir):
        return counts

    marker_path = os.path.join(history_dir, _MIGRATION_MARKER)
    if os.path.exists(marker_path):
        return counts

    for filepath in glob.glob(os.path.join(history_dir, "*.json")):
        try:
            result = _migrate_one_file(filepath)
            counts[result] += 1
        except Exception:
            logger.exception("Migration failed for file: %s", filepath)
            counts["failed"] += 1

    try:
        with open(marker_path, "w") as f:
            _ = f.write(_now_iso())
    except OSError:
        logger.exception("Failed to write migration marker")

    logger.info(
        "History migration complete: migrated=%d skipped=%d failed=%d",
        counts["migrated"],
        counts["skipped"],
        counts["failed"],
    )
    return counts


def _migrate_one_file(filepath: str) -> str:
    """Migrate a single file. Returns 'migrated', 'skipped', or 'failed'."""
    data = _read_conversation_file(filepath)
    if data is None:
        return "failed"

    if "turns" in data and "title" in data and "provider" in data and data.get("provider") != "sdk":
        return "skipped"

    if "turns" in data:
        first_user_turn = next((t for t in data["turns"] if t.get("role") == "user"), None)
        title = _derive_title(first_user_turn.get("content", "")) if first_user_turn else ""
        provider = data.get("provider", "anthropic")
        if provider == "sdk":
            provider = "anthropic"
        unified = {
            "session_id": data.get("session_id", ""),
            "title": title,
            "created_at": data.get("created_at", _now_iso()),
            "updated_at": data.get("updated_at", _now_iso()),
            "turn_count": data.get("turn_count", 0),
            "model": data.get("model", ""),
            "provider": provider,
            "turns": data["turns"],
        }
        if data.get("owner") is not None:
            unified["owner"] = data["owner"]
        _atomic_write_json(filepath, unified)
        return "migrated"

    if "messages" in data:
        turns = _langchain_messages_to_turns(data["messages"], data.get("updated_at", _now_iso()))
        first_user = next((t for t in turns if t["role"] == "user"), None)
        title = _derive_title(first_user["content"]) if first_user else ""
        unified = {
            "session_id": data.get("session_id", ""),
            "title": title,
            "created_at": data.get("created_at", _now_iso()),
            "updated_at": data.get("updated_at", _now_iso()),
            "turn_count": sum(1 for t in turns if t["role"] == "user"),
            "model": data.get("model", ""),
            "provider": "openai",
            "turns": turns,
        }
        _atomic_write_json(filepath, unified)
        return "migrated"

    return "skipped"


def _langchain_messages_to_turns(messages: list[dict[str, Any]], default_ts: str) -> list[Turn]:
    """Extract user/assistant turns from LangChain-serialized messages.

    Skips ToolMessage entries and AIMessage entries with no text content
    (pure tool-call messages).
    """
    turns: list[Turn] = []
    for msg in messages:
        msg_type = msg.get("type", "")
        content = ""
        inner = msg.get("data", {})
        if isinstance(inner, dict):
            raw_content = inner.get("content", "")
            if isinstance(raw_content, str):
                content = raw_content
            elif isinstance(raw_content, list):
                parts = [b.get("text", "") for b in raw_content if isinstance(b, dict) and b.get("type") == "text"]
                content = " ".join(p for p in parts if p)
        if not content.strip():
            continue
        if msg_type == "human":
            turns.append({"role": "user", "content": content, "timestamp": default_ts})
        elif msg_type == "ai":
            turns.append({"role": "assistant", "content": content, "timestamp": default_ts})
    return turns
