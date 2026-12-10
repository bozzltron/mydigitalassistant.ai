"""iCalendar (`.ics`) parsing for the calendar view.

The file in the sandbox is the source of truth. This module turns it into the
JSON the page renders; it does not write, and it does not expand recurrences —
an `RRULE` event is returned once with `recurring: true`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from assistant.backend.timeutil import local_tz

MAX_EVENTS = 2000


class CalendarParseError(ValueError):
    """The file is not a valid iCalendar document."""


@dataclass(frozen=True)
class CalendarEvent:
    uid: str
    summary: str
    description: str | None
    location: str | None
    start: str
    end: str | None
    all_day: bool
    recurring: bool


def _iso(value: date | datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _text(component, name: str) -> str | None:
    value = component.get(name)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_ics(text: str) -> tuple[list[CalendarEvent], bool]:
    """Parse an iCalendar document. Returns (events, truncated).

    Raises CalendarParseError when the document cannot be parsed at all. An
    empty calendar is valid and returns no events.
    """
    from icalendar import Calendar

    # `icalendar` tolerates a bare VEVENT; the file contract (and the writer)
    # is a VCALENDAR. Refusing the fragment keeps a hand-written mistake visible
    # instead of silently presenting one event as the whole calendar.
    if "BEGIN:VCALENDAR" not in text.upper():
        raise CalendarParseError("not a VCALENDAR document")
    try:
        calendar = Calendar.from_ical(text)
    except Exception as exc:
        raise CalendarParseError(str(exc)) from exc

    events: list[CalendarEvent] = []
    for index, component in enumerate(calendar.walk("VEVENT")):
        try:
            start_prop = component.get("DTSTART")
            start = start_prop.dt if start_prop is not None else None
            if start is None:
                # An event without a start cannot be placed on a calendar; skip
                # it rather than inventing a date.
                continue
            end_prop = component.get("DTEND")
            end = end_prop.dt if end_prop is not None else None
            if end is None:
                duration = component.get("DURATION")
                if duration is not None:
                    end = start + duration.dt
            all_day = isinstance(start, date) and not isinstance(start, datetime)
            uid = _text(component, "UID") or f"event-{index}"
            events.append(
                CalendarEvent(
                    uid=uid,
                    summary=_text(component, "SUMMARY") or "(untitled)",
                    description=_text(component, "DESCRIPTION"),
                    location=_text(component, "LOCATION"),
                    start=_iso(start) or "",
                    end=_iso(end),
                    all_day=all_day,
                    recurring=component.get("RRULE") is not None,
                )
            )
        except Exception as exc:
            # A bad property (month 13, a TEXT-typed DTSTART, a broken DURATION)
            # surfaces from `icalendar` as a subclass of Exception rather than a
            # parse error. One bad line must be a 422 naming the file, not a 500.
            raise CalendarParseError(
                f"event {index} has an invalid property: {exc}"
            ) from exc

    events.sort(key=_sort_key)
    truncated = len(events) > MAX_EVENTS
    return events[:MAX_EVENTS], truncated


def _sort_key(event: CalendarEvent) -> datetime:
    """Actual instant, so mixed offsets order correctly.

    Sorting the ISO strings puts a `-06:00` 09:00 event before a `12:00Z` event
    that is really earlier; that is what the first version did.
    """
    try:
        if event.all_day:
            # An all-day event starts at the user's local midnight, not UTC's;
            # a 20:00 local event the night before is earlier, not later.
            return datetime.combine(
                date.fromisoformat(event.start), time.min, tzinfo=local_tz()
            ).astimezone(UTC)
        value = datetime.fromisoformat(event.start)
        if value.tzinfo is None:
            # A floating time is the user's local clock, not UTC. Treating it as
            # UTC put a Chicago 09:00 (15:00Z) before a 12:00Z event.
            value = value.replace(tzinfo=local_tz())
        return value.astimezone(UTC)
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
