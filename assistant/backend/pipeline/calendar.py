"""iCalendar (`.ics`) parsing for the calendar view.

The file in the sandbox is the source of truth. This module turns it into the
JSON the page renders; it does not write, and it does not expand recurrences —
an `RRULE` event is returned once with `recurring: true`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime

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
        start_prop = component.get("DTSTART")
        start = start_prop.dt if start_prop is not None else None
        if start is None:
            # An event without a start cannot be placed on a calendar; skip it
            # rather than inventing a date.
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
        if len(events) >= MAX_EVENTS:
            return events, True

    events.sort(key=lambda event: event.start)
    return events, False
