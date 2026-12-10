# Calendar (P7)

The calendar is a **read-only view over an iCalendar file in the sandbox**, plus the
scheduled tasks projected from memory. The file is the source of truth; the page does
not write it.

- Page: `/schedule` (the nav says **Calendar**). The path is not `/calendar` because
  `/calendar` is the API path — a page route and an API path must not share a path.
- API: `GET /calendar?user_id=<id>[&file=calendar.ics]`.
- File: `calendar.ics` in the account's sandbox (account 1's sandbox root; other
  accounts under `users/<id>/`).

## What the agent does

The agent already creates and edits calendars in chat with its file tools:

```
write_file("calendar.ics", "<a complete VCALENDAR document>")
read_file("calendar.ics")     # raw ICS
edit_file(...)                # text edits
```

`write_file` accepts a complete `VCALENDAR` document and re-serializes it with
`icalendar`; it does not wrap the document in a single event. A bare `VEVENT` is not a
calendar and is refused by the reader.

## The API

`GET /calendar` returns:

```json
{
  "file": "calendar.ics",
  "events": [
    {"uid": "...", "summary": "...", "description": "...", "location": "...",
     "start": "2026-12-10T09:00:00-06:00", "end": "...", "all_day": false,
     "recurring": false}
  ],
  "tasks": [
    {"id": 12, "name": "briefing", "next_run": "...", "last_run": null, "enabled": true}
  ],
  "truncated": false
}
```

- A missing file is an empty calendar (tasks still appear).
- A malformed file is a `422` naming it.
- All-day events carry a date (`YYYY-MM-DD`); timed events carry an ISO datetime with
  its offset. `DTEND` is exclusive for all-day events.
- Recurring events (`RRULE`) are returned **once** with `recurring: true`. Expansion
  is a later pass.
- The response is capped at 2,000 events; `truncated` says so.

## The page

- Month grid with month navigation, today marker, event chips (first three per day)
  and a task layer (first two per day), "+N more" switching to the agenda.
- Agenda: the next 30 days with at least one event or task.
- Clicking an event opens a read-only detail panel (time, location, description).
- Tasks link to `/tasks`; they are not duplicated into the ICS.
- The page owns the viewport like `/files` and `/tasks`: the header is fixed to
  the top, the month stretches over the remaining height, and the agenda scrolls
  inside it.
- The month is a real `<table>`, named by `aria-label` (not a `<caption>`: a
  positioned caption made WebKit reserve a ~300px slot above the first week) and
  with weekday column headers, so a screen reader gets row and column navigation
  without custom key handling. Event chips are buttons, task chips are links, and
  both are reached with Tab.

## Limits (this pass)

- **Read-only.** The agent writes the ICS; the page only reads.
- **No recurrence expansion.** A weekly event shows once with a ↻ marker.
- **One calendar file.** Multiple files and a picker are a later pass.
- **Browser-local time.** Timed events are rendered in the browser's zone; all-day
  dates are parsed as local dates so they never shift. A floating time (no TZID) is
  the user's local clock.
- **A single event spans at most a year** on the grid; a longer all-day span is cut
  at 366 days.
- **No Proton Calendar sync.** The ICS is the store; exporting to Proton is a later,
  one-way option (see the portfolio, P7).
