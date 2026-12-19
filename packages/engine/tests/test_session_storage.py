from decimal import Decimal
import json

from amplifier_agent_engine._engine.storage import CommittedTurn, SessionStore
from amplifier_agent_engine._records import (
    AgentError,
    ConversationMessage,
    ImagePart,
    TextPart,
    TurnInput,
    TurnRecord,
    TurnResult,
    Usage,
    UsageEntry,
)
import pytest

FACTS = {"provider": "anthropic", "model": "claude-sonnet-5", "inherited": False}


def turn(text="Committed", messages=2):
    result = TurnResult(
        "failure",
        content=[TextPart(text)],
        error=AgentError(
            "tool_completion_unknown",
            "executor",
            "The reply was lost.",
            "Inspect the effect.",
            details={"record": "user-data", "fields": {"decimal": "literal"}},
        ),
        usage=Usage(
            [
                UsageEntry(
                    "anthropic",
                    "claude-sonnet-5",
                    tokens_in=9007199254740993,
                    cost={"USD": Decimal("0.0000000000000000007")},
                )
            ]
        ),
    )
    setattr(result, "org.example.receipt", {"value": 9007199254740995})
    return CommittedTurn(TurnRecord("saved-turn", TurnInput([TextPart("Input")]), result), messages)


def conversation(text="Committed"):
    return [{"role": "user", "content": "Input"}, {"role": "assistant", "content": text}]


def create(store, session_id="saved-session"):
    lease = store.create_lease(session_id)
    store.reserve(session_id, FACTS, [], [])
    store.commit(session_id, conversation(), [turn()], {"model": "claude-sonnet-5"})
    lease.close()


def test_turn_codec_preserves_exact_records_errors_and_owned_extensions():
    original = turn()
    restored = CommittedTurn.loads(original.dumps())
    assert restored == original
    assert vars(restored.turn.result) == vars(original.turn.result)
    assert restored.turn.result.usage is not None
    assert restored.turn.result.usage.entries[0].cost == {"USD": Decimal("0.0000000000000000007")}


def test_committed_state_lives_in_the_amplifier_session_layout(tmp_path):
    store = SessionStore(tmp_path / "team")
    create(store)
    directory = tmp_path / "team" / "sessions" / "saved-session"
    assert [json.loads(line) for line in (directory / "transcript.jsonl").read_text().splitlines()] == conversation()
    assert (directory / "turns.jsonl").read_text().count("\n") == 1
    metadata = json.loads((directory / "metadata.json").read_text())
    assert metadata["session_id"] == "saved-session"
    assert "workspace" not in metadata
    assert metadata["persistence"] == "durable"
    assert metadata["turn_count"] == 1
    assert metadata["model"] == "claude-sonnet-5"
    assert (tmp_path / "team" / "locks" / "saved-session").exists()
    lease, loaded = store.resume("saved-session")
    lease.close()
    assert loaded.messages == conversation()
    assert loaded.turns == [turn()]
    assert store.list_ids() == ["saved-session"]


def test_a_transcript_shorter_than_its_commit_point_is_a_named_failure(tmp_path):
    store = SessionStore(tmp_path)
    create(store)
    transcript = store.session_dir("saved-session") / "transcript.jsonl"
    transcript.write_text(json.dumps({"role": "user", "content": "Input"}) + "\n")
    transcript.with_suffix(".jsonl.backup").unlink()
    with pytest.raises(AgentError) as error:
        store.resume("saved-session")
    assert error.value.code == "internal_failed"
    assert error.value.remedy
    store.delete("saved-session")
    assert store.list_ids() == []


def test_corrupt_turn_records_fail_loudly_release_the_lease_and_remain_deletable(tmp_path):
    store = SessionStore(tmp_path)
    create(store)
    turns = store.session_dir("saved-session") / "turns.jsonl"
    turns.write_text('{"turn": {"mapping": {}}, "messages": 2}\n')
    with pytest.raises(AgentError) as error:
        store.resume("saved-session")
    assert error.value.code == "internal_failed"
    store.delete("saved-session")
    assert store.list_ids() == []
    assert not store.session_dir("saved-session").exists()


def test_turn_records_recover_from_their_backup(tmp_path):
    store = SessionStore(tmp_path)
    create(store)
    lease = store.create_lease("second-session")
    lease.close()
    store.reserve("second-session", FACTS, [], [])
    store.commit("second-session", conversation(), [turn()], {})
    store.commit("second-session", conversation() * 2, [turn(), turn("Second", 4)], {})
    (store.session_dir("second-session") / "turns.jsonl").write_text("not json\n")
    lease, loaded = store.resume("second-session")
    lease.close()
    assert loaded.turns == [turn()]
    assert loaded.messages == conversation()


def test_only_directories_holding_a_transcript_are_sessions(tmp_path):
    store = SessionStore(tmp_path)
    create(store)
    (store.sessions_dir / "capture-only" / "context-intelligence").mkdir(parents=True)
    (store.sessions_dir / "capture-only" / "context-intelligence" / "events.jsonl").write_text("")
    (store.sessions_dir / "0123456789abcdef-fedcba9876543210_child").mkdir()
    (store.sessions_dir / "0123456789abcdef-fedcba9876543210_child" / "transcript.jsonl").write_text("")
    assert store.list_ids() == ["saved-session"]
    assert not store.exists("capture-only")
    with pytest.raises(AgentError) as error:
        store.resume("capture-only")
    assert error.value.code == "not_found"
    lease = store.create_lease("capture-only")
    store.reserve("capture-only", FACTS, [], [])
    lease.close()
    assert store.list_ids() == ["capture-only", "saved-session"]
    assert (store.sessions_dir / "capture-only" / "context-intelligence" / "events.jsonl").exists()


def test_a_live_lease_blocks_resume_and_delete(tmp_path):
    store = SessionStore(tmp_path)
    create(store)
    lease, _ = store.resume("saved-session")
    try:
        for operation in (store.resume, store.delete):
            with pytest.raises(AgentError) as error:
                operation("saved-session")
            assert error.value.code == "session_in_use"
        with pytest.raises(AgentError) as error:
            store.create_lease("saved-session")
        assert error.value.code == "already_exists"
    finally:
        lease.close()
    store.delete("saved-session")
    with pytest.raises(AgentError) as error:
        store.delete("saved-session")
    assert error.value.code == "not_found"


def test_failed_reservation_leaves_no_session_behind(tmp_path, monkeypatch):
    store = SessionStore(tmp_path)
    lease = store.create_lease("saved-session")
    try:
        monkeypatch.setattr(SessionStore, "_write_turns", lambda *args: (_ for _ in ()).throw(OSError()))
        with pytest.raises(AgentError) as error:
            store.reserve("saved-session", FACTS, conversation(), [turn()])
        assert error.value.code == "internal_failed"
    finally:
        lease.close()
    assert not store.exists("saved-session")
    assert not store.session_dir("saved-session").exists()
    assert store.list_ids() == []


def test_turn_codec_preserves_image_parts():
    image = ImagePart(media_type="image/png", data="iVBORw0KGgo=")
    input = TurnInput(
        [TextPart("Look"), image],
        history=[ConversationMessage("user", [ImagePart(media_type="image/webp", data="UklGRg==")])],
    )
    original = CommittedTurn(TurnRecord("image-turn", input, TurnResult("success", content=[TextPart("Seen")])), 2)
    restored = CommittedTurn.loads(original.dumps())
    assert restored == original
    assert type(restored.turn.input.content[1]) is ImagePart
    assert restored.turn.input.content[1].type == "image"
    assert restored.turn.input.history is not None
    assert type(restored.turn.input.history[0].content[0]) is ImagePart


@pytest.mark.parametrize(
    "bad_id",
    [
        "",
        ".",
        "..",
        "short",
        "UPPERCASE",
        "-badstart",
        "a" * 65,
        "../other-session",
        "../../sibling/sessions/victim-session",
        "..\\..\\sibling\\sessions\\victim-session",
        "/tmp/victim-session",
        "C:\\victim-session",
        "c:victim-session",
        "valid-id/nested",
        "valid-id\\nested",
        "valid-id\x00extra",
        "valid-id\n",
        "under_score",
    ],
)
def test_session_store_rejects_invalid_and_traversal_ids(tmp_path, bad_id):
    sibling = SessionStore(tmp_path / "sibling")
    create(sibling, "victim-session")
    victim_dir = sibling.session_dir("victim-session")
    transcript_before = (victim_dir / "transcript.jsonl").read_bytes()
    metadata_before = (victim_dir / "metadata.json").read_bytes()

    store = SessionStore(tmp_path / "current")
    for operation in (
        store.session_dir,
        store._lock_path,
        store.exists,
        store.resume,
        store.delete,
        store.create_lease,
    ):
        with pytest.raises(AgentError) as error:
            operation(bad_id)
        assert error.value.code == "session_id_invalid"
        assert error.value.remedy
        assert str(tmp_path) not in error.value.message
        assert str(tmp_path) not in error.value.remedy

    assert victim_dir.is_dir()
    assert (victim_dir / "transcript.jsonl").read_bytes() == transcript_before
    assert (victim_dir / "metadata.json").read_bytes() == metadata_before
    assert not (tmp_path / "current" / "locks").exists()


def test_session_store_blocks_symlink_escape_for_sessions_and_locks(tmp_path):
    sibling = SessionStore(tmp_path / "sibling")
    create(sibling, "victim-session")
    victim_dir = sibling.session_dir("victim-session")
    transcript_before = (victim_dir / "transcript.jsonl").read_bytes()

    store = SessionStore(tmp_path / "current")
    store.sessions_dir.mkdir(parents=True)
    try:
        (store.sessions_dir / "escape-session").symlink_to(victim_dir, target_is_directory=True)
        loop_link = store.sessions_dir / "loop-session"
        loop_link.symlink_to(loop_link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks are unavailable in this environment: {exc}")

    assert store.list_ids() == []
    for session_id in ("escape-session", "loop-session"):
        for operation in (store.session_dir, store.exists, store.resume, store.delete):
            with pytest.raises(AgentError) as error:
                operation(session_id)
            assert error.value.code == "internal_failed"
            assert str(victim_dir) not in error.value.message
            assert str(victim_dir) not in error.value.remedy

    assert victim_dir.is_dir()
    assert (victim_dir / "transcript.jsonl").read_bytes() == transcript_before

    create(store, "locked-session")
    assert store.list_ids() == ["locked-session"]
    outside_lock = tmp_path / "outside-lock"
    outside_lock.write_text("keep")
    lock_entry = tmp_path / "current" / "locks" / "locked-session"
    lock_entry.unlink()
    try:
        lock_entry.symlink_to(outside_lock)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"Symlinks are unavailable in this environment: {exc}")

    for operation in (store.resume, store.delete):
        with pytest.raises(AgentError) as error:
            operation("locked-session")
        assert error.value.code == "internal_failed"
    assert outside_lock.read_text() == "keep"
    assert store.session_dir("locked-session").is_dir()
