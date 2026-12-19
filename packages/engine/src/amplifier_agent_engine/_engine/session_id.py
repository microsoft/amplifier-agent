"""Session identifier format validation."""

import re
from typing import Any

from amplifier_agent_engine._records import AgentError

SESSION_ID_PATTERN = re.compile(r"\A[a-z0-9][a-z0-9-]{7,63}\Z", re.ASCII)


def session_id_invalid_error() -> AgentError:
    return AgentError(
        "session_id_invalid",
        "session",
        "The supplied session_id is invalid.",
        "Use 8 to 64 lowercase letters, digits, or hyphens, starting with a letter or digit.",
    )


def validate_session_id(session_id: Any) -> str:
    if not isinstance(session_id, str) or SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise session_id_invalid_error()
    return session_id
