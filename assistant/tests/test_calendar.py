"""P7 — the `.ics` read path: parsing, the route, and task projection."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from assistant.backend.config import settings
from assistant.backend.main import _state, app, get_orchestrator, get_store
from assistant.backend.memory.retrieval import Retriever
from assistant.backend.pipeline.calendar import CalendarParseError, parse_ics
from assistant.backend.pipeline.orchestrator import Orchestrator, OrchestratorDeps
from assistant.tests.conftest import SignedInClient

CALENDAR_PATH = Path("/app/data/calendar.ics")

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VEVENT
UID:one
SUMMARY:Standup
DTSTART;TZID=America/Chicago:20261210T090000
DTEND;TZID=America/Chicago:20261210T093000
LOCATION:Room 1
DESCRIPTION:Daily sync
END:VEVENT
BEGIN:VEVENT
UID:two
SUMMARY:Holiday
DTSTART;VALUE=DATE:20261225
END:VEVENT
BEGIN:VEVENT
UID:three
SUMMARY:Weekly review
DTSTART:20261211T120000Z
DURATION:PT1H
RRULE:FREQ=WEEKLY
END:VEVENT
END:VCALENDAR
"""


class TestParse:
    def test_timed_all_day_duration_and_recurrence(self):
        events, truncated = parse_ics(ICS)

        assert truncated is False
        assert [event.summary for event in events] == [
            "Standup",
            "Weekly review",
            "Holiday",
        ]
        standup = events[0]
        assert standup.all_day is False
        assert standup.start.startswith("2026-12-10T09:00:00")
        assert standup.end is not None and standup.end.startswith("2026-12-10T09:30:00")
        assert standup.location == "Room 1"
        assert standup.description == "Daily sync"

        weekly = events[1]
        assert weekly.recurring is True
        assert weekly.end == "2026-12-11T13:00:00+00:00"

        holiday = events[2]
        assert holiday.all_day is True
        assert holiday.start == "2026-12-25"
        assert holiday.end is None

    def test_a_bare_vevent_is_not_a_calendar(self):
        with pytest.raises(CalendarParseError):
            parse_ics("BEGIN:VEVENT\nSUMMARY:x\nEND:VEVENT")

    def test_garbage_is_a_parse_error(self):
        with pytest.raises(CalendarParseError):
            parse_ics("not a calendar at all")

    def test_an_event_without_a_start_is_skipped(self):
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:x
SUMMARY:No start
END:VEVENT
BEGIN:VEVENT
UID:y
SUMMARY:Good
DTSTART:20261210T090000Z
END:VEVENT
END:VCALENDAR"""
        events, _ = parse_ics(text)
        assert [event.summary for event in events] == ["Good"]


@pytest.fixture
async def client(store, stub_llm, stub_search):
    retriever = Retriever(store=store, llm_client=stub_llm)
    orchestrator = Orchestrator(
        deps=OrchestratorDeps(
            store=store,
            retriever=retriever,
            llm_client=stub_llm,
            search_tool=stub_search,
        )
    )
    app.dependency_overrides[get_store] = lambda: store
    app.dependency_overrides[get_orchestrator] = lambda: orchestrator
    _state["store"] = store
    _state["llm_client"] = stub_llm
    _state["retriever"] = retriever
    _state["orchestrator"] = orchestrator
    _state["search_tool"] = stub_search

    user = await store.create_user("cal")

    original_db_path = settings.database_path
    original_scheduler = settings.scheduler_enabled
    settings.database_path = store.db_path
    settings.scheduler_enabled = False
    try:
        with TestClient(app) as c:
            _state["llm_client"] = stub_llm
            _state["search_tool"] = stub_search
            yield SignedInClient(c, user.id), store
    finally:
        settings.database_path = original_db_path
        settings.scheduler_enabled = original_scheduler
        app.dependency_overrides.clear()
        _state.clear()


@pytest.fixture(autouse=True)
def _clean_calendar_file():
    def clean() -> None:
        if CALENDAR_PATH.is_dir():
            CALENDAR_PATH.rmdir()
        else:
            CALENDAR_PATH.unlink(missing_ok=True)

    clean()
    yield
    clean()


class TestCalendarApi:
    async def test_a_missing_file_is_an_empty_calendar(self, client):
        api, _ = client
        r = api.get("/calendar")
        assert r.status_code == 200
        body = r.json()
        assert body["file"] == "calendar.ics"
        assert body["events"] == []
        assert body["tasks"] == []

    async def test_an_ics_file_is_parsed_into_events(self, client):
        api, _ = client
        CALENDAR_PATH.write_text(ICS, encoding="utf-8")
        r = api.get("/calendar")
        assert r.status_code == 200
        body = r.json()
        assert [event["summary"] for event in body["events"]] == [
            "Standup",
            "Weekly review",
            "Holiday",
        ]
        assert body["events"][0]["location"] == "Room 1"

    async def test_a_scheduled_task_is_projected_as_a_task(self, client):
        api, store = client
        await store.upsert_scheduled_task(
            name="briefing",
            description="",
            schedule_cron="daily",
            prompt="summarise",
            owner_user_id=api.user_id,
            next_run="2026-12-10T09:00:00+00:00",
        )
        r = api.get("/calendar")
        tasks = r.json()["tasks"]
        assert [task["name"] for task in tasks] == ["briefing"]
        assert tasks[0]["next_run"] == "2026-12-10T09:00:00+00:00"

    async def test_another_members_task_is_not_projected(self, client):
        api, store = client
        other = await store.create_user("other")
        await store.upsert_scheduled_task(
            name="theirs",
            description="",
            schedule_cron="daily",
            prompt="x",
            owner_user_id=other.id,
        )
        r = api.get("/calendar")
        assert r.json()["tasks"] == []

    async def test_a_malformed_file_is_a_422_naming_it(self, client):
        api, _ = client
        CALENDAR_PATH.write_text("this is not ical", encoding="utf-8")
        r = api.get("/calendar")
        assert r.status_code == 422
        assert "calendar.ics" in r.json()["detail"]

    async def test_a_non_ics_name_is_refused(self, client):
        api, _ = client
        assert api.get("/calendar", params={"file": "notes.txt"}).status_code == 422
        assert api.get("/calendar", params={"file": "../x.ics"}).status_code == 422
        assert api.get("/calendar", params={"file": "/etc/x.ics"}).status_code == 422

    async def test_the_user_id_is_required(self, client):
        api, _ = client
        r = api.raw.get("/calendar")
        assert r.status_code == 422


class TestMalformedInputs:
    async def test_a_malformed_property_is_a_422_naming_the_file(self, client):
        api, _ = client
        CALENDAR_PATH.write_text(
            """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:bad
SUMMARY:Bad date
DTSTART:20261301T090000
END:VEVENT
END:VCALENDAR""",
            encoding="utf-8",
        )
        r = api.get("/calendar")
        assert r.status_code == 422
        assert "calendar.ics" in r.json()["detail"]

    async def test_a_directory_named_calendar_is_a_422(self, client):
        api, _ = client
        CALENDAR_PATH.mkdir()
        r = api.get("/calendar")
        assert r.status_code == 422
        assert "could not be read" in r.json()["detail"]


class TestOrdering:
    def test_events_sort_by_instant_not_by_string(self):
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:a
SUMMARY:Nine Chicago
DTSTART;TZID=America/Chicago:20261210T090000
END:VEVENT
BEGIN:VEVENT
UID:b
SUMMARY:Noon UTC
DTSTART:20261210T120000Z
END:VEVENT
END:VCALENDAR"""
        events, _ = parse_ics(text)
        # 09:00-06:00 is 15:00Z, so the noon UTC event is earlier.
        assert [event.summary for event in events] == ["Noon UTC", "Nine Chicago"]

    def test_the_cap_keeps_the_earliest_events(self, monkeypatch):
        from assistant.backend.pipeline import calendar as calendar_module

        monkeypatch.setattr(calendar_module, "MAX_EVENTS", 2)
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:a
SUMMARY:Late
DTSTART:20261210T120000Z
END:VEVENT
BEGIN:VEVENT
UID:b
SUMMARY:Early
DTSTART:20261210T090000Z
END:VEVENT
BEGIN:VEVENT
UID:c
SUMMARY:Middle
DTSTART:20261210T100000Z
END:VEVENT
END:VCALENDAR"""
        events, truncated = parse_ics(text)
        assert truncated is True
        assert [event.summary for event in events] == ["Early", "Middle"]


    def test_a_floating_time_uses_the_local_zone(self, monkeypatch):
        from zoneinfo import ZoneInfo

        from assistant.backend.pipeline import calendar as calendar_module

        monkeypatch.setattr(calendar_module, "local_tz", lambda: ZoneInfo("America/Chicago"))
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:a
SUMMARY:Nine local
DTSTART:20261210T090000
END:VEVENT
BEGIN:VEVENT
UID:b
SUMMARY:Noon UTC
DTSTART:20261210T120000Z
END:VEVENT
END:VCALENDAR"""
        events, _ = parse_ics(text)
        # 09:00 Chicago is 15:00Z, so noon UTC is earlier.
        assert [event.summary for event in events] == ["Noon UTC", "Nine local"]


    def test_an_all_day_event_sorts_at_local_midnight(self, monkeypatch):
        from zoneinfo import ZoneInfo

        from assistant.backend.pipeline import calendar as calendar_module

        monkeypatch.setattr(calendar_module, "local_tz", lambda: ZoneInfo("America/Chicago"))
        text = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:a
SUMMARY:All day
DTSTART;VALUE=DATE:20261210
END:VEVENT
BEGIN:VEVENT
UID:b
SUMMARY:Evening
DTSTART;TZID=America/Chicago:20261209T200000
END:VEVENT
END:VCALENDAR"""
        events, _ = parse_ics(text)
        # 20:00 Chicago on the 9th (02:00Z on the 10th) precedes local midnight.
        assert [event.summary for event in events] == ["Evening", "All day"]
