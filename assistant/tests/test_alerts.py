"""Tests for the alerts (learning monitor) system."""

import asyncio

import pytest
import pytest_asyncio

from assistant.backend.db.schema import init_db
from assistant.backend.memory.store import MemoryStore


@pytest_asyncio.fixture
async def store(tmp_path):
    """Create a fresh MemoryStore with initialized schema for each test."""
    db_path = str(tmp_path / "test.db")
    await init_db(db_path)
    s = MemoryStore(db_path)
    # Create default users for tests
    await s.create_user("test_user")
    await s.create_user("test_user_2")
    return s


@pytest.mark.asyncio
async def test_create_alert(store: MemoryStore):
    """Test creating a basic alert."""
    alert = await store.create_alert(
        user_id=1,
        type="learning",
        title="Test Alert",
        message="This is a test alert message",
        severity="info",
    )
    
    assert alert.id is not None
    assert alert.user_id == 1
    assert alert.type == "learning"
    assert alert.title == "Test Alert"
    assert alert.message == "This is a test alert message"
    assert alert.severity == "info"
    assert alert.created_at is not None


@pytest.mark.asyncio
async def test_get_alerts(store: MemoryStore):
    """Test fetching alerts for a user."""
    # Create multiple alerts
    await store.create_alert(
        user_id=1, type="learning", title="Alert 1", message="Msg 1"
    )
    await store.create_alert(
        user_id=1, type="task_result", title="Alert 2", message="Msg 2"
    )
    await store.create_alert(
        user_id=2, type="learning", title="Alert 3", message="Msg 3"
    )
    
    # Get alerts for user 1
    alerts = await store.get_alerts(user_id=1, limit=10)
    
    assert len(alerts) == 2
    # Newest first
    assert alerts[0].title == "Alert 2"
    assert alerts[1].title == "Alert 1"


@pytest.mark.asyncio
async def test_get_unread_alert_count(store: MemoryStore):
    """Test getting unread alert count."""
    await store.create_alert(user_id=1, type="learning", title="Alert 1", message="Msg 1")
    await store.create_alert(user_id=1, type="learning", title="Alert 2", message="Msg 2")
    
    count = await store.get_unread_alert_count(user_id=1)
    assert count == 2


@pytest.mark.asyncio
async def test_mark_alert_read(store: MemoryStore):
    """Resolving an alert removes it from the open set.

    The old table model kept a resolved row and flipped `is_read`. Under the memory
    model a resolved alert leaves the open set instead, because the set the bell
    shows is "things the agent is waiting on" — an alert that has been dealt with is
    not one of them. The record is not lost: the frame and its slots remain.
    """
    alert = await store.create_alert(user_id=1, type="learning", title="Alert 1", message="Msg 1")
    
    # Resolve
    success = await store.mark_alert_read(alert.id, 1)
    assert success is True
    
    # It is no longer open.
    alerts = await store.get_alerts(user_id=1)
    assert alerts == []
    
    # Count should be 0
    count = await store.get_unread_alert_count(user_id=1)
    assert count == 0

    # But the record survives — resolved, not deleted.
    from assistant.backend.memory.store import ALERT_FRAME_TYPE
    frame = await store.get_frame(alert.id)
    assert frame is not None and frame.type == ALERT_FRAME_TYPE
    slots = {s.key: s.value for s in await store.get_slots_for_frame(alert.id)}
    assert slots["status"] == "resolved"
    assert slots["title"] == "Alert 1"


@pytest.mark.asyncio
async def test_mark_alert_read_wrong_user(store: MemoryStore):
    """One member cannot resolve another's alert by guessing an id.

    The table version scoped this in SQL; the memory version has to check
    explicitly, so this is pinned rather than assumed. A session id or frame id is
    not a capability.
    """
    alert = await store.create_alert(user_id=1, type="learning", title="Alert 1", message="Msg 1")
    
    # Try to resolve by a different user
    success = await store.mark_alert_read(alert.id, 2)
    assert success is False
    
    # Alert should still be open, for its owner.
    alerts = await store.get_alerts(user_id=1)
    assert len(alerts) == 1
    # Open, so it is still in the set the bell shows. There is no `is_read`
    # field: the read flag was removed as a state that changed nothing.


@pytest.mark.asyncio
async def test_mark_all_alerts_read(store: MemoryStore):
    """Test marking all alerts as read."""
    await store.create_alert(user_id=1, type="learning", title="Alert 1", message="Msg 1")
    await store.create_alert(user_id=1, type="learning", title="Alert 2", message="Msg 2")
    await store.create_alert(user_id=2, type="learning", title="Alert 3", message="Msg 3")
    
    count = await store.mark_all_alerts_read(user_id=1)
    assert count == 2
    
    # User 1 should have no unread
    unread = await store.get_unread_alert_count(user_id=1)
    assert unread == 0
    
    # User 2 should still have 1 unread
    unread2 = await store.get_unread_alert_count(user_id=2)
    assert unread2 == 1


@pytest.mark.asyncio
async def test_alert_with_source_frame_and_episode(store: MemoryStore):
    """Test creating alert with source frame and episode references."""
    # First create a frame with owner
    frame = await store.create_frame("test_frame", "entity", owner_user_id=1)
    
    # Create alert with source references (no episode to avoid FK issues)
    alert = await store.create_alert(
        user_id=1,
        type="conflict",
        title="Conflict Alert",
        message="A conflict was resolved",
        source_frame_id=frame.id,
        severity="warning",
    )
    
    assert alert.source_episode_id is None
    assert alert.severity == "warning"
    # The alert names the frame it concerns; the numeric id is not carried on
    # the wire (see TestAlertAboutIsANameNotAnId).
    slots = {sl.key: sl.value for sl in await store.get_slots_for_frame(alert.id)}
    assert slots["about"] == "test_frame"


@pytest.mark.asyncio
async def test_alert_severities(store: MemoryStore):
    """Test different alert severities."""
    await store.create_alert(
        user_id=1, type="learning", title="Info", message="Info", severity="info"
    )
    await store.create_alert(
        user_id=1, type="learning", title="Warning", message="Warning", severity="warning"
    )
    await store.create_alert(
        user_id=1,
        type="learning",
        title="Important",
        message="Important",
        severity="important",
    )
    
    alerts = await store.get_alerts(user_id=1)
    assert len(alerts) == 3
    
    severities = {a.severity for a in alerts}
    assert severities == {"info", "warning", "important"}


@pytest.mark.asyncio
async def test_alert_types(store: MemoryStore):
    """Test different alert types."""
    types = ["learning", "task_result", "search_result", "conflict", "correction"]
    
    for t in types:
        await store.create_alert(user_id=1, type=t, title=f"{t} alert", message=f"Message for {t}")
    
    alerts = await store.get_alerts(user_id=1)
    assert len(alerts) == 5
    
    alert_types = {a.type for a in alerts}
    assert alert_types == set(types)


@pytest.mark.asyncio
async def test_get_alerts_unread_only(store: MemoryStore):
    """Test getting only unread alerts."""
    await store.create_alert(user_id=1, type="learning", title="Alert 1", message="Msg 1")
    await asyncio.sleep(0.01)  # Ensure different timestamps
    await store.create_alert(user_id=1, type="learning", title="Alert 2", message="Msg 2")
    
    # Mark newest as read
    alerts = await store.get_alerts(user_id=1)
    await store.mark_alert_read(alerts[0].id, 1)
    
    # Get unread only
    unread = await store.get_alerts(user_id=1, unread_only=True)
    assert len(unread) == 1
    assert unread[0].title == "Alert 1"  # Oldest unread


@pytest.mark.asyncio
async def test_alert_limit(store: MemoryStore):
    """Test alert limit parameter."""
    for i in range(10):
        await store.create_alert(user_id=1, type="learning", title=f"Alert {i}", message=f"Msg {i}")
        await asyncio.sleep(0.01)  # Ensure different timestamps
    
    alerts = await store.get_alerts(user_id=1, limit=3)
    assert len(alerts) == 3
    
    # Should be newest 3 (Alert 9, 8, 7)
    assert alerts[0].title == "Alert 9"
    assert alerts[2].title == "Alert 7"

class TestResolveAlertsByType:
    """The scoped repair for alerts raised by a writer that has been removed.

    Those rows are notices with no question in them, so they cannot be resolved by
    replying. A blanket `mark_all_alerts_read` would also close the alerts the user
    still needs to see, so the repair names the kinds it is allowed to touch.
    """

    @pytest.mark.asyncio
    async def test_only_the_named_kinds_are_closed(self, store: MemoryStore):
        user = await store.create_user("alice")
        await store.create_alert(
            user_id=user.id, type="correction", title="Correction applied", message="m"
        )
        await store.create_alert(
            user_id=user.id, type="search_result", title="Facts learned", message="m"
        )
        await store.create_alert(
            user_id=user.id, type="task_alert", title="Real alert", message="m"
        )

        closed = await store.resolve_alerts_by_type(
            user.id, {"correction", "search_result"}
        )

        assert closed == 2
        remaining = await store.get_alerts(user.id)
        assert [a.type for a in remaining] == ["task_alert"], (
            "the repair closed an alert the user still needs to see"
        )

    @pytest.mark.asyncio
    async def test_it_is_idempotent(self, store: MemoryStore):
        user = await store.create_user("alice")
        await store.create_alert(
            user_id=user.id, type="correction", title="Correction applied", message="m"
        )

        assert await store.resolve_alerts_by_type(user.id, {"correction"}) == 1
        assert await store.resolve_alerts_by_type(user.id, {"correction"}) == 0

    @pytest.mark.asyncio
    async def test_it_does_not_touch_another_users_alerts(self, store: MemoryStore):
        alice = await store.create_user("alice")
        bob = await store.create_user("bob")
        await store.create_alert(
            user_id=bob.id, type="correction", title="Bob's", message="m"
        )

        closed = await store.resolve_alerts_by_type(alice.id, {"correction"})

        assert closed == 0
        assert len(await store.get_alerts(bob.id)) == 1


class TestResolutionProvenanceAndUndo:
    """Which exit closed an alert is recorded, because it is the only way to ever
    learn whether most alerts are acknowledgements.

    T0 (`experiments/alert_ack_value/`) could not answer that from history: the
    field did not exist, so every close looked like a conversation close. These
    tests pin the field to the route, and the undo that makes a one-click close
    safe to offer.
    """

    @staticmethod
    async def _slots(store: MemoryStore, alert_id: int) -> dict[str, str]:
        return {s.key: s.value for s in await store.get_slots_for_frame(alert_id)}

    @pytest.mark.asyncio
    async def test_acknowledge_records_its_provenance(self, store: MemoryStore):
        alert = await store.create_alert(
            user_id=1, type="task_alert", title="Something", message="m"
        )

        assert await store.acknowledge_alert(alert.id, 1) is True

        slots = await self._slots(store, alert.id)
        assert slots["status"] == "resolved"
        assert slots["resolved_by"] == "acknowledged"
        assert slots["resolved_at"], "an acknowledgement must be dated"

    @pytest.mark.asyncio
    async def test_a_conversation_close_is_recorded_as_one(self, store: MemoryStore):
        """The backstop's close is `conversation`, and is distinguishable from a
        deliberate acknowledgement — the whole point of recording the exit."""
        alert = await store.create_alert(
            user_id=1, type="task_alert", title="Something", message="m"
        )
        await store.create_session_if_missing("conv_shared", 1)
        await store.attach_alert_to_conversation(alert.id, 1, "conv_shared")

        assert await store.resolve_alerts_for_session("conv_shared") == 1

        assert (await self._slots(store, alert.id))["resolved_by"] == "conversation"

    @pytest.mark.asyncio
    async def test_bulk_is_recorded_as_bulk(self, store: MemoryStore):
        await store.create_alert(user_id=1, type="task_alert", title="A", message="m")
        await store.create_alert(user_id=1, type="task_alert", title="B", message="m")

        assert await store.mark_all_alerts_read(1) == 2

        for alert in await store.get_alerts(1, include_resolved=True, limit=10):
            assert (await self._slots(store, alert.id))["resolved_by"] == "bulk"

    @pytest.mark.asyncio
    async def test_acknowledge_starts_no_conversation(self, store: MemoryStore):
        """The "no thread per alert" rule survives the button."""
        alert = await store.create_alert(
            user_id=1, type="task_alert", title="Something", message="m"
        )

        await store.acknowledge_alert(alert.id, 1)

        sessions = await store.get_sessions_for_user(1)
        assert [s["id"] for s in sessions if str(s["id"]).startswith("conv_alert_")] == []

    @pytest.mark.asyncio
    async def test_acknowledge_is_scoped_to_the_owner(self, store: MemoryStore):
        alert = await store.create_alert(
            user_id=1, type="task_alert", title="Something", message="m"
        )

        assert await store.acknowledge_alert(alert.id, 2) is False
        assert [a.id for a in await store.get_alerts(1)] == [alert.id]
        assert "resolved_by" not in await self._slots(store, alert.id)

    @pytest.mark.asyncio
    async def test_reopen_puts_it_back_and_forgets_how_it_closed(self, store: MemoryStore):
        alert = await store.create_alert(
            user_id=1, type="task_alert", title="Something", message="m"
        )
        await store.acknowledge_alert(alert.id, 1)

        assert await store.reopen_alert(alert.id, 1) is True

        assert [a.id for a in await store.get_alerts(1)] == [alert.id]
        slots = await self._slots(store, alert.id)
        assert slots["status"] == "new"
        assert "resolved_by" not in slots, "a reopened alert must not claim an exit"
        assert "resolved_at" not in slots

    @pytest.mark.asyncio
    async def test_reopen_is_scoped_to_the_owner(self, store: MemoryStore):
        alert = await store.create_alert(
            user_id=1, type="task_alert", title="Something", message="m"
        )
        await store.acknowledge_alert(alert.id, 1)

        assert await store.reopen_alert(alert.id, 2) is False
        assert (await self._slots(store, alert.id))["status"] == "resolved"

    @pytest.mark.asyncio
    async def test_reopen_ignores_a_frame_that_is_not_an_alert(self, store: MemoryStore):
        frame = await store.create_frame("not_an_alert", "entity", owner_user_id=1)

        assert await store.reopen_alert(frame.id, 1) is False


class TestTheReadFlagIsGone:
    """`is_read`/`read_at` were served but never read, and meant "resolved" while
    resolved rows are filtered out of the list — a field that could only be
    misleading. Removed rather than implemented."""

    def test_the_alert_model_has_no_read_flag(self):
        from assistant.backend.memory.models import Alert

        assert "is_read" not in Alert.model_fields
        assert "read_at" not in Alert.model_fields

    def test_the_response_model_has_no_read_flag(self):
        from assistant.backend.main import AlertResponse

        assert "is_read" not in AlertResponse.model_fields
        assert "read_at" not in AlertResponse.model_fields
