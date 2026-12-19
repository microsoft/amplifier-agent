"""Amplifier session layout, per-turn commit records, and process-owned session leases."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import shutil
from typing import Any

from amplifier_foundation.io.files import write_with_backup
from amplifier_foundation.serialization import sanitize_message
from amplifier_foundation.session import SessionHistoryError, SessionHistoryStore

from amplifier_agent_engine._engine.session_id import SESSION_ID_PATTERN, validate_session_id
from amplifier_agent_engine._records import (
    AgentError,
    ConversationMessage,
    ImagePart,
    OutputActivity,
    ReasoningActivity,
    TextPart,
    ToolActivity,
    ToolCall,
    ToolResolution,
    TurnInput,
    TurnRecord,
    TurnResult,
    Usage,
    UsageEntry,
)

logger = logging.getLogger(__name__)

TURNS_FILENAME = "turns.jsonl"

_RECORDS = {
    cls.__name__: cls
    for cls in (
        ConversationMessage,
        ImagePart,
        OutputActivity,
        ReasoningActivity,
        TextPart,
        ToolActivity,
        ToolCall,
        ToolResolution,
        TurnInput,
        TurnRecord,
        TurnResult,
        Usage,
        UsageEntry,
    )
}


def storage_error() -> AgentError:
    return AgentError(
        "internal_failed",
        "session",
        "The local session transcript could not be read or committed.",
        "Check the sessions directory, available space, and transcript integrity before resuming.",
    )


def session_error(code: str) -> AgentError:
    message, remedy = {
        "already_exists": ("The session id already exists.", "Create a session with another id."),
        "not_found": (
            "The durable session does not exist.",
            "Use the id of an existing session from the session list.",
        ),
        "session_id_invalid": (
            "The supplied session_id is invalid.",
            "Use 8 to 64 lowercase letters, digits, or hyphens, starting with a letter or digit.",
        ),
        "session_in_use": (
            "The durable session already has a live handle.",
            "Close the existing handle before resuming or deleting this session.",
        ),
    }[code]
    return AgentError(code, "session", message, remedy)


def _contained_child(base: Path, name: str) -> Path:
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or "\x00" in name
        or ":" in name
        or Path(name).parts != (name,)
    ):
        raise session_error("session_id_invalid")
    try:
        root = base.resolve(strict=False)
        candidate = root / name
        if candidate.is_symlink():
            raise storage_error()
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise storage_error() from exc
    if not resolved.is_relative_to(root) or resolved.parent != root:
        raise storage_error()
    return resolved


def now() -> str:
    return datetime.now(UTC).isoformat()


def moment(value: Any) -> datetime | None:
    """A time recorded by `now`, or None when the value is not one."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _encode(value: Any) -> Any:
    if isinstance(value, AgentError):
        return {"error": _encode(vars(value))}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        if type(value).__name__ not in _RECORDS:
            raise ValueError("Unsupported transcript record")
        return {"record": type(value).__name__, "fields": _encode(vars(value))}
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("Nonfinite transcript cost")
        return {"decimal": str(value)}
    if isinstance(value, datetime):
        return {"time": value.isoformat()}
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("Nonstring transcript key")
        return {"mapping": {key: _encode(item) for key, item in value.items()}}
    if isinstance(value, list):
        return [_encode(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    raise ValueError("Unsupported transcript value")


def _decode(value: Any) -> Any:
    if isinstance(value, list):
        return [_decode(item) for item in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {"mapping"} and isinstance(value["mapping"], dict):
        return {key: _decode(item) for key, item in value["mapping"].items()}
    if set(value) == {"decimal"}:
        result = Decimal(value["decimal"])
        if result.is_finite():
            return result
    if set(value) == {"time"} and (time := moment(value["time"])) is not None:
        return time
    if set(value) == {"error"}:
        fields = _decode(value["error"])
        names = {"code", "category", "message", "remedy", "retryable", "correlation_id", "details"}
        error = AgentError(**{name: item for name, item in fields.items() if name in names})
        for name, item in fields.items():
            if name not in names:
                if "." not in name or name.startswith("_"):
                    raise ValueError("Unknown transcript error field")
                setattr(error, name, item)
        return error
    if set(value) == {"record", "fields"} and value["record"] in _RECORDS:
        cls = _RECORDS[value["record"]]
        fields = _decode(value["fields"])
        names = {field.name for field in dataclasses.fields(cls)}
        record = cls(**{name: item for name, item in fields.items() if name in names})
        for name, item in fields.items():
            if name not in names:
                if "." not in name or name.startswith("_"):
                    raise ValueError("Unknown transcript record field")
                setattr(record, name, item)
        return record
    raise ValueError("Invalid transcript encoding")


@dataclass
class CommittedTurn:
    """One `turns.jsonl` line: a public turn record and the transcript length at its commit."""

    turn: TurnRecord
    messages: int

    def dumps(self) -> str:
        return json.dumps(
            {"turn": _encode(self.turn), "messages": self.messages},
            allow_nan=False,
            separators=(",", ":"),
        )

    @classmethod
    def loads(cls, text: str) -> CommittedTurn:
        def invalid(value: str) -> None:
            raise ValueError(f"Invalid JSON number {value}")

        data = json.loads(text, parse_constant=invalid)
        if not isinstance(data, dict) or set(data) != {"turn", "messages"}:
            raise ValueError("Invalid turn record envelope")
        turn = _decode(data["turn"])
        count = data["messages"]
        if not isinstance(turn, TurnRecord) or type(count) is not int or count < 0:
            raise ValueError("Invalid turn record")
        return cls(turn, count)


@dataclass
class LoadedSession:
    messages: list[dict[str, Any]]
    turns: list[CommittedTurn]
    metadata: dict[str, Any]


class SessionLease:
    def __init__(self, descriptor: int) -> None:
        self._descriptor: int | None = descriptor

    def close(self) -> None:
        if self._descriptor is not None:
            os.close(self._descriptor)
            self._descriptor = None


class SessionStore:
    def __init__(self, directory: Path) -> None:
        self.sessions_dir = directory / "sessions"
        self._locks_dir = directory / "locks"

    def session_dir(self, session_id: str) -> Path:
        return _contained_child(self.sessions_dir, validate_session_id(session_id))

    def _lock_path(self, session_id: str) -> Path:
        return _contained_child(self._locks_dir, validate_session_id(session_id))

    def _history(self, session_id: str) -> SessionHistoryStore:
        return SessionHistoryStore(self.session_dir(session_id), session_id=session_id)

    def _turns_path(self, session_id: str) -> Path:
        return self.session_dir(session_id) / TURNS_FILENAME

    @staticmethod
    def _has_transcript(directory: Path) -> bool:
        transcript = directory / "transcript.jsonl"
        return transcript.exists() or transcript.with_suffix(".jsonl.backup").exists()

    def exists(self, session_id: str) -> bool:
        return self._has_transcript(self.session_dir(session_id))

    def _lease(self, session_id: str, conflict: str) -> SessionLease:
        lock_path = self._lock_path(session_id)
        descriptor = None
        try:
            self._locks_dir.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(lock_path, flags, 0o600)
            if os.name == "nt":
                import msvcrt

                os.write(descriptor, b"\0")
                os.lseek(descriptor, 0, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return SessionLease(descriptor)
        except BlockingIOError as exc:
            if descriptor is not None:
                os.close(descriptor)
            raise session_error(conflict) from exc
        except OSError as exc:
            if descriptor is not None:
                os.close(descriptor)
            if os.name == "nt" and exc.errno in (13, 36):
                raise session_error(conflict) from exc
            raise storage_error() from exc

    def create_lease(self, session_id: str) -> SessionLease:
        if self.exists(session_id):
            raise session_error("already_exists")
        lease = self._lease(session_id, "already_exists")
        try:
            if self.exists(session_id):
                raise session_error("already_exists")
            return lease
        except BaseException:
            lease.close()
            raise

    def reserve(
        self,
        session_id: str,
        metadata: dict[str, Any],
        messages: list[dict[str, Any]],
        turns: list[CommittedTurn],
    ) -> None:
        """Create the session directory holding a transcript, so the id exists from now on."""
        directory = self.session_dir(session_id)
        created = not directory.exists()
        try:
            directory.mkdir(parents=True, exist_ok=True)
            history = self._history(session_id)
            history.save_messages(messages, preserve_system=True, sanitizer=sanitize_message)
            if turns:
                self._write_turns(session_id, turns)
            history.save_metadata(
                {
                    "session_id": session_id,
                    "created": now(),
                    "last_updated": now(),
                    "persistence": "durable",
                    "turn_count": len(turns),
                    **metadata,
                }
            )
        except Exception as exc:
            if created:
                shutil.rmtree(directory, ignore_errors=True)
            else:
                for name in ("transcript.jsonl", TURNS_FILENAME, "metadata.json"):
                    Path(directory / name).unlink(missing_ok=True)
            raise storage_error() from exc

    def _write_turns(self, session_id: str, turns: list[CommittedTurn]) -> None:
        content = "".join(turn.dumps() + "\n" for turn in turns)
        write_with_backup(self._turns_path(session_id), content)

    def commit(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        turns: list[CommittedTurn],
        metadata: dict[str, Any],
    ) -> None:
        """Persist a settled turn: transcript, then the commit point, then session facts."""
        history = self._history(session_id)
        try:
            history.save_messages(messages, preserve_system=True, sanitizer=sanitize_message)
            self._write_turns(session_id, turns)
        except Exception as exc:
            raise storage_error() from exc
        try:
            history.save_metadata(
                {"turn_count": len(turns), "last_updated": now(), **metadata},
                merge_metadata=True,
            )
        except Exception:
            logger.warning("Session %s metadata was not refreshed after commit", session_id)

    def select(self, session_id: str, metadata: dict[str, Any], messages: list[dict[str, Any]] | None) -> None:
        """Persist a new selection between turns: the replayable transcript, then the facts.

        ``messages`` keeps the committed message count, so every turn boundary still holds.
        """
        history = self._history(session_id)
        try:
            if messages is not None:
                history.save_messages(messages, preserve_system=True, sanitizer=sanitize_message)
            history.save_metadata({"last_updated": now(), **metadata}, merge_metadata=True)
        except Exception as exc:
            raise storage_error() from exc

    def facts(self, session_id: str) -> dict[str, Any]:
        try:
            return self._history(session_id).load_metadata()
        except (SessionHistoryError, OSError, ValueError, TypeError, KeyError) as exc:
            raise storage_error() from exc

    def times(self, session_id: str, facts: dict[str, Any]) -> tuple[datetime, datetime]:
        """When the session was created and last updated; the transcript's time stands in for one not recorded."""
        created, updated = moment(facts.get("created")), moment(facts.get("last_updated"))
        if created is None or updated is None:
            directory = self.session_dir(session_id)
            transcript = directory / "transcript.jsonl"
            try:
                stamp = (transcript if transcript.exists() else directory).stat().st_mtime
            except OSError as exc:
                raise storage_error() from exc
            written = datetime.fromtimestamp(stamp, UTC)
            created, updated = created or written, updated or written
        return created, updated

    def relocate(self, session_id: str, working_directory: str) -> None:
        """Record the directory a resumed session now works in."""
        history = self._history(session_id)
        try:
            history.save_metadata({"working_dir": working_directory}, merge_metadata=True)
        except Exception as exc:
            raise storage_error() from exc

    def _read_turns(self, session_id: str) -> list[CommittedTurn]:
        path = self._turns_path(session_id)
        present = False
        for candidate in (path, path.with_suffix(".jsonl.backup")):
            try:
                text = candidate.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            present = True
            try:
                return [CommittedTurn.loads(line) for line in text.splitlines() if line.strip()]
            except (ValueError, TypeError, KeyError):
                continue
        if present:
            raise ValueError("Invalid turn records")
        return []

    def load(self, session_id: str) -> LoadedSession:
        """Read the committed state: turns, the transcript truncated to the commit point, facts."""
        history = self._history(session_id)
        try:
            turns = self._read_turns(session_id)
            messages = history.load_messages()
            metadata = history.load_metadata()
        except (SessionHistoryError, OSError, ValueError, TypeError, KeyError) as exc:
            raise storage_error() from exc
        boundary = turns[-1].messages if turns else 0
        if len(messages) < boundary:
            raise storage_error()
        return LoadedSession(messages[:boundary], turns, metadata)

    def resume(self, session_id: str) -> tuple[SessionLease, LoadedSession]:
        if not self.exists(session_id):
            raise session_error("not_found")
        lease = self._lease(session_id, "session_in_use")
        try:
            if not self.exists(session_id):
                raise session_error("not_found")
            return lease, self.load(session_id)
        except BaseException:
            lease.close()
            raise

    def list_ids(self) -> list[str]:
        if not self.sessions_dir.is_dir():
            return []
        try:
            root = self.sessions_dir.resolve(strict=False)
            entries = list(self.sessions_dir.iterdir())
        except (OSError, RuntimeError) as exc:
            raise storage_error() from exc
        ids: list[str] = []
        for path in entries:
            try:
                if (
                    not path.is_symlink()
                    and path.is_dir()
                    and SESSION_ID_PATTERN.fullmatch(path.name) is not None
                    and path.resolve(strict=False).parent == root
                    and self._has_transcript(path)
                ):
                    ids.append(path.name)
            except (OSError, RuntimeError):
                continue
        return sorted(ids)

    def delete(self, session_id: str) -> None:
        if not self.exists(session_id):
            raise session_error("not_found")
        lease = self._lease(session_id, "session_in_use")
        try:
            directory = self.session_dir(session_id)
            if not self._has_transcript(directory):
                raise session_error("not_found")
            shutil.rmtree(directory)
        except OSError as exc:
            raise storage_error() from exc
        finally:
            lease.close()
