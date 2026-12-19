"""Ensure engine storage, ACP, and HTTP share the exact same session_id rules."""

from acp import RequestError
from amplifier_agent_acp._agent import _session_id as acp_session_id
from amplifier_agent_engine._engine.session_id import validate_session_id
from amplifier_agent_engine._engine.storage import SESSION_ID_PATTERN
from amplifier_agent_engine._records import AgentError
from amplifier_agent_http._projection import InvalidRequestError
from amplifier_agent_http._projection import session_id as http_session_id
import pytest

VALID_IDS = [
    "a1234567",
    "0-abcdef",
    "a" * 64,
    "01234567-89ab-4cde-8f01-23456789abcd",
    "a-------",
]

INVALID_IDS = [
    "",
    ".",
    "..",
    "a" * 7,
    "a" * 65,
    "-a1234567",
    "A1234567",
    "under_score",
    "../other-session",
    "../../sibling/sessions/victim-session",
    "..\\..\\sibling\\sessions\\victim-session",
    "/tmp/victim-session",
    "C:\\victim-session",
    "c:victim-session",
    "valid-id/nested",
    "valid-id\\nested",
    "valid-id\x00",
    "valid-id\n",
    "valid-id\u00e9",
    "a123456\u0660",
]


@pytest.mark.parametrize("value", VALID_IDS)
def test_surfaces_accept_identical_valid_session_ids(value):
    assert SESSION_ID_PATTERN.fullmatch(value) is not None
    assert validate_session_id(value) == value
    assert acp_session_id(value) == value
    assert http_session_id(value) == value


@pytest.mark.parametrize("value", INVALID_IDS)
def test_surfaces_reject_identical_invalid_session_ids(value):
    assert SESSION_ID_PATTERN.fullmatch(value) is None
    with pytest.raises(AgentError) as engine_error:
        validate_session_id(value)
    assert engine_error.value.code == "session_id_invalid"

    with pytest.raises(RequestError) as acp_error:
        acp_session_id(value)
    assert acp_error.value.code == -32602
    assert isinstance(acp_error.value.data, dict)
    assert acp_error.value.data["code"] == "session_id_invalid"

    with pytest.raises(InvalidRequestError):
        http_session_id(value)
