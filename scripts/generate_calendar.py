#!/usr/bin/env python3
"""Generate an RFC 5545 iCalendar (.ics) feed for DuckDB releases.

Combines:
  - Planned releases from duckdb/duckdb-web (_data/upcoming_releases.json)
  - Shipped releases from duckdb.org (/data/duckdb-releases.csv)

Tracks date changes in state.json so that:
  - Deterministic UIDs keep slipped events moving in place rather than duplicating.
  - SEQUENCE increments cleanly on updates.
  - Slip history accumulated while a release was upcoming is preserved after it ships.
  - Non-exact upcoming dates (e.g. "H1 2027") are skipped until a YYYY-MM-DD date exists.
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import html
import io
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_UPCOMING_URL = (
    "https://raw.githubusercontent.com/duckdb/duckdb-web/main/_data/upcoming_releases.json"
)
DEFAULT_PAST_CSV_URL = "https://duckdb.org/data/duckdb-releases.csv"
RELEASE_CALENDAR_URL = "https://duckdb.org/release_calendar"
UID_DOMAIN = "duckdb-release-calendar.noorts.github.io"
PAGES_BASE_URL = "https://noorts.github.io/duckdb-release-calendar"
ICS_FILENAME = "duckdb-releases.ics"

SCHEMA_VERSION = 1
MIN_EXPECTED_PAST_RELEASES = 50
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

NON_RELEASE_KEYWORDS_RE = re.compile(
    r"\b(freeze|candidate|rc\d*|beta|alpha|preview|eol|end[- ]of[- ]life|support)\b",
    re.IGNORECASE,
)
RELEASE_VERSION_RE = re.compile(
    r"\b(?:release\s+v?|duckdb\s+v?)(\d+\.\d+\.\d+)\b",
    re.IGNORECASE,
)
BARE_VERSION_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$", re.IGNORECASE)


class UpstreamDataError(RuntimeError):
    """Raised when upstream release data is missing or malformed."""


def parse_iso_date(value: Any) -> dt.date | None:
    """Return a datetime.date if value is a strict YYYY-MM-DD calendar date, else None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not ISO_DATE_RE.match(text):
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def slugify(text: str) -> str:
    """Turn arbitrary event text into a stable lowercase ASCII slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "event"


def extract_release_version(title: str) -> str | None:
    """Extract X.Y.Z version when an upcoming event unambiguously represents one release."""
    cleaned = title.strip()
    if NON_RELEASE_KEYWORDS_RE.search(cleaned):
        return None
    versions = re.findall(r"\b\d+\.\d+\.\d+\b", cleaned)
    if len(versions) != 1:
        return None
    match = RELEASE_VERSION_RE.search(cleaned)
    if match:
        return match.group(1)
    bare = BARE_VERSION_RE.match(cleaned)
    if bare:
        return bare.group(1)
    return None


def make_event_identity(title: str, version: str | None = None) -> tuple[str, str]:
    """Return (event_key, uid) independent of the scheduled date."""
    resolved_version = version or extract_release_version(title)
    if resolved_version:
        key = f"release-{resolved_version}"
    else:
        key = f"event-{slugify(title)}"
    return key, f"duckdb-{key}@{UID_DOMAIN}"


def fetch_text(url: str, timeout: int = 30) -> str:
    """Fetch UTF-8 text from an HTTP(S) URL or a local file path."""
    if url.startswith(("http://", "https://")):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "duckdb-release-calendar/1.0 (+https://github.com/Noorts/duckdb-release-calendar)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    return Path(url).read_text(encoding="utf-8")


def parse_upcoming_json(raw_json: str) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Parse _data/upcoming_releases.json into dated upcoming entries and skipped fuzzy entries."""
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise UpstreamDataError(f"Invalid JSON in upcoming releases: {exc}") from exc

    if not isinstance(data, list):
        raise UpstreamDataError("Expected upcoming releases JSON root to be a list")

    dated_events: list[dict[str, Any]] = []
    skipped_events: list[dict[str, str]] = []

    for idx, item in enumerate(data):
        if not isinstance(item, dict):
            raise UpstreamDataError(f"Upcoming release item #{idx} is not an object")
        if "title" not in item or "start_date" not in item:
            raise UpstreamDataError(
                f"Upcoming release item #{idx} missing 'title' or 'start_date'"
            )
        title = str(item["title"]).strip()
        raw_start = str(item["start_date"]).strip()
        if not title:
            raise UpstreamDataError(f"Upcoming release item #{idx} has an empty title")

        start_date = parse_iso_date(raw_start)
        if start_date is None:
            skipped_events.append({"title": title, "start_date": raw_start})
            continue

        end_date_val: dt.date | None = None
        if item.get("end_date"):
            parsed_end = parse_iso_date(str(item["end_date"]))
            if parsed_end is not None and parsed_end >= start_date:
                end_date_val = parsed_end

        version = extract_release_version(title)
        key, uid = make_event_identity(title, version=version)
        dated_events.append(
            {
                "key": key,
                "uid": uid,
                "title": title,
                "version": version,
                "date": start_date.isoformat(),
                "end_date": end_date_val.isoformat() if end_date_val else None,
            }
        )

    return dated_events, skipped_events


def parse_past_csv(raw_csv: str, min_expected: int = MIN_EXPECTED_PAST_RELEASES) -> list[dict[str, Any]]:
    """Parse duckdb-releases.csv into structured released event dicts."""
    reader = csv.DictReader(io.StringIO(raw_csv))
    if not reader.fieldnames:
        raise UpstreamDataError("Past releases CSV is empty or missing header")

    required_cols = {"release_date", "version_number"}
    missing = required_cols - set(reader.fieldnames)
    if missing:
        raise UpstreamDataError(f"Past releases CSV missing required columns: {sorted(missing)}")

    releases: list[dict[str, Any]] = []
    for row_num, row in enumerate(reader, start=2):
        version = (row.get("version_number") or "").strip()
        raw_date = (row.get("release_date") or "").strip()
        parsed_date = parse_iso_date(raw_date)
        if not version or parsed_date is None:
            raise UpstreamDataError(
                f"Past releases CSV row {row_num} has invalid version/date: {version!r} / {raw_date!r}"
            )

        key, uid = make_event_identity(f"Release {version}", version=version)
        lts_raw = (row.get("lts") or "").strip().lower()
        releases.append(
            {
                "key": key,
                "uid": uid,
                "version": version,
                "date": parsed_date.isoformat(),
                "end_date": None,
                "lts": lts_raw == "true",
                "codename": (row.get("codename") or "").strip(),
                "duck_species_primary": (row.get("duck_species_primary") or "").strip(),
                "duck_species_secondary": (row.get("duck_species_secondary") or "").strip(),
                "duck_wikipage": (row.get("duck_wikipage") or "").strip(),
                "blog_post": (row.get("blog_post") or "").strip(),
                "end_of_life": (row.get("end_of_life") or "").strip(),
            }
        )

    if len(releases) < min_expected:
        raise UpstreamDataError(
            f"Past releases CSV returned only {len(releases)} rows (expected >= {min_expected})"
        )

    return releases


def load_state(path: Path) -> dict[str, Any]:
    """Load existing state.json or return an empty state structure."""
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION, "events": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("events"), dict):
        raise ValueError(f"Invalid state file format at {path}")
    return data


def _format_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_to_ical(ts_iso: str) -> str:
    parsed = dt.datetime.strptime(ts_iso, "%Y-%m-%dT%H:%M:%SZ")
    return parsed.strftime("%Y%m%dT%H%M%SZ")


def _build_event_payload(source_kind: str, item: dict[str, Any]) -> dict[str, Any]:
    """Build the comparable content fields for an event."""
    if source_kind == "released":
        return {
            "status": "released",
            "active": True,
            "title": f"Release {item['version']}",
            "version": item["version"],
            "date": item["date"],
            "end_date": None,
            "lts": bool(item.get("lts")),
            "codename": item.get("codename", ""),
            "duck_species_primary": item.get("duck_species_primary", ""),
            "duck_species_secondary": item.get("duck_species_secondary", ""),
            "duck_wikipage": item.get("duck_wikipage", ""),
            "blog_post": item.get("blog_post", ""),
            "end_of_life": item.get("end_of_life", ""),
        }
    return {
        "status": "upcoming",
        "active": True,
        "title": item["title"],
        "version": item.get("version"),
        "date": item["date"],
        "end_date": item.get("end_date"),
        "lts": False,
        "codename": "",
        "duck_species_primary": "",
        "duck_species_secondary": "",
        "duck_wikipage": "",
        "blog_post": "",
        "end_of_life": "",
    }


def _record_date_history(
    history: list[dict[str, str]],
    new_date: str,
    kind: str,
    seen_date: str,
) -> list[dict[str, str]]:
    """Append to date_history when the date changes or status transitions to released."""
    updated = list(history)
    if not updated:
        updated.append({"date": new_date, "first_seen": seen_date, "kind": kind})
        return updated

    last = updated[-1]
    if last["date"] != new_date or (kind == "released" and last["kind"] != "released"):
        updated.append({"date": new_date, "first_seen": seen_date, "kind": kind})
    return updated


def merge_state(
    existing_state: dict[str, Any],
    upcoming_events: list[dict[str, Any]],
    past_releases: list[dict[str, Any]],
    now: dt.datetime,
) -> tuple[dict[str, Any], bool]:
    """Merge upstream upcoming and past releases into persistent state.

    Returns (new_state, changed).
    """
    now_iso = _format_utc(now)
    today_iso = now.astimezone(dt.timezone.utc).date().isoformat()

    old_events: dict[str, dict[str, Any]] = existing_state.get("events", {})
    new_events: dict[str, dict[str, Any]] = {}

    # Released entries take precedence over upcoming entries with the same key.
    incoming: dict[str, tuple[str, dict[str, Any]]] = {}
    for item in upcoming_events:
        incoming[item["key"]] = ("upcoming", item)
    for item in past_releases:
        incoming[item["key"]] = ("released", item)

    changed = False

    # Process all incoming active events.
    for key, (source_kind, item) in incoming.items():
        payload = _build_event_payload(source_kind, item)
        history_kind = "released" if source_kind == "released" else "planned"
        prev = old_events.get(key)

        if prev is None:
            changed = True
            new_events[key] = {
                "uid": item["uid"],
                **payload,
                "sequence": 0,
                "created_at": now_iso,
                "last_modified": now_iso,
                "date_history": [
                    {
                        "date": payload["date"],
                        "first_seen": today_iso,
                        "kind": history_kind,
                    }
                ],
            }
            continue

        prev_comparable = {k: prev.get(k) for k in payload}
        prev_history = list(prev.get("date_history", []))
        next_history = _record_date_history(
            prev_history,
            new_date=payload["date"],
            kind=history_kind,
            seen_date=today_iso,
        )

        if prev_comparable == payload and prev_history == next_history:
            new_events[key] = prev
        else:
            changed = True
            new_events[key] = {
                "uid": prev.get("uid", item["uid"]),
                **payload,
                "sequence": int(prev.get("sequence", 0)) + 1,
                "created_at": prev.get("created_at", now_iso),
                "last_modified": now_iso,
                "date_history": next_history,
            }

    # Retain previously tracked events that disappeared from upstream as inactive
    # so slip history and monotonic SEQUENCE are preserved if they reappear later.
    for key, prev in old_events.items():
        if key in new_events:
            continue
        if prev.get("active", True):
            changed = True
            archived = dict(prev)
            archived["active"] = False
            archived["sequence"] = int(prev.get("sequence", 0)) + 1
            archived["last_modified"] = now_iso
            new_events[key] = archived
        else:
            new_events[key] = prev

    sorted_events = dict(sorted(new_events.items()))
    new_state = {
        "schema_version": SCHEMA_VERSION,
        "events": sorted_events,
    }
    return new_state, changed


def escape_ical_text(text: str) -> str:
    """Escape RFC 5545 TEXT values."""
    return (
        text.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def fold_ical_line(line: str, max_octets: int = 75) -> str:
    """Fold an iCalendar content line to <= 75 UTF-8 octets per RFC 5545 Section 3.1."""
    if len(line.encode("utf-8")) <= max_octets:
        return line

    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0
    limit = max_octets

    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if current and current_bytes + ch_bytes > limit:
            chunks.append("".join(current))
            current = [ch]
            current_bytes = ch_bytes
            # Subsequent folded lines start with a single leading space (1 octet).
            limit = max_octets - 1
        else:
            current.append(ch)
            current_bytes += ch_bytes

    if current:
        chunks.append("".join(current))

    return "\r\n ".join(chunks)


def _format_day_delta(days: int) -> str:
    sign = "+" if days > 0 else ""
    unit = "day" if abs(days) == 1 else "days"
    return f"{sign}{days} {unit}"


def format_date_history_lines(event: dict[str, Any]) -> list[str]:
    """Build human-readable date/slip history lines for an event."""
    history: list[dict[str, str]] = event.get("date_history", [])
    if len(history) <= 1:
        return []

    first_date = dt.date.fromisoformat(history[0]["date"])
    last_date = dt.date.fromisoformat(history[-1]["date"])
    total_delta = (last_date - first_date).days

    if event.get("status") == "released":
        if total_delta == 0:
            header = f"Date history (released on initial target {first_date.isoformat()}):"
        elif total_delta > 0:
            header = (
                f"Date history (slipped {_format_day_delta(total_delta)} "
                f"from initial target {first_date.isoformat()}):"
            )
        else:
            header = (
                f"Date history (moved {_format_day_delta(total_delta)} "
                f"from initial target {first_date.isoformat()}):"
            )
    else:
        if total_delta > 0:
            header = (
                f"Date history (slipped {_format_day_delta(total_delta)} "
                f"from initial target {first_date.isoformat()}):"
            )
        elif total_delta < 0:
            header = (
                f"Date history (moved {_format_day_delta(total_delta)} "
                f"from initial target {first_date.isoformat()}):"
            )
        else:
            header = "Date history:"

    lines = [header]
    prev_date: dt.date | None = None
    for entry in history:
        entry_date = dt.date.fromisoformat(entry["date"])
        kind = entry.get("kind", "planned")
        first_seen = entry.get("first_seen")
        if kind == "released":
            label = "released"
        elif first_seen:
            label = f"{kind}, seen {first_seen}"
        else:
            label = kind

        delta_suffix = ""
        if prev_date is not None:
            step_delta = (entry_date - prev_date).days
            if step_delta != 0:
                delta_suffix = f" [{_format_day_delta(step_delta)}]"

        lines.append(f"- {entry['date']} ({label}){delta_suffix}")
        prev_date = entry_date

    return lines


def format_event_summary(event: dict[str, Any]) -> str:
    """Build the calendar event SUMMARY."""
    version = event.get("version")
    if event.get("status") == "released":
        base = f"DuckDB v{version}" if version else event["title"]
        if event.get("codename"):
            base += f' "{event["codename"]}"'
        if event.get("lts"):
            base += " (LTS)"
        return base

    if version:
        return f"DuckDB v{version} (Planned)"
    title = event["title"]
    if title.lower().startswith("duckdb"):
        return f"{title} (Planned)"
    return f"DuckDB: {title} (Planned)"


def format_event_url(event: dict[str, Any]) -> str:
    """Return the canonical URL for an event."""
    if event.get("status") == "released":
        if event.get("blog_post"):
            return event["blog_post"]
        if event.get("version"):
            return f"https://github.com/duckdb/duckdb/releases/tag/v{event['version']}"
    return RELEASE_CALENDAR_URL


def format_event_description(event: dict[str, Any]) -> str:
    """Build the calendar event DESCRIPTION including slip history if present."""
    paragraphs: list[str] = []
    version = event.get("version")

    if event.get("status") == "released":
        headline = format_event_summary(event)
        intro = f"{headline} released on {event['date']}."
        if event.get("duck_species_primary"):
            species = event["duck_species_primary"]
            if event.get("duck_species_secondary"):
                species = f"{species} ({event['duck_species_secondary']})"
            intro += f"\nNamed after: {species}."
        if event.get("end_of_life"):
            intro += f"\nEnd of life: {event['end_of_life']}."
        paragraphs.append(intro)

        links: list[str] = []
        if event.get("blog_post"):
            links.append(f"Announcement: {event['blog_post']}")
        if version:
            links.append(f"GitHub release: https://github.com/duckdb/duckdb/releases/tag/v{version}")
        if links:
            paragraphs.append("\n".join(links))
    else:
        if version:
            intro = f"Tentative release of DuckDB v{version}."
        else:
            intro = f"Tentative DuckDB milestone: {event['title']}."
        intro += "\nDates on the DuckDB release calendar are tentative and may slip."
        paragraphs.append(intro)

    history_lines = format_date_history_lines(event)
    if history_lines:
        paragraphs.append("\n".join(history_lines))

    paragraphs.append(f"Release calendar: {RELEASE_CALENDAR_URL}")
    return "\n\n".join(paragraphs)


def render_ics(state: dict[str, Any]) -> str:
    """Render all active events in state as an RFC 5545 .ics string with CRLF line endings."""
    active_events = [
        ev for ev in state.get("events", {}).values() if ev.get("active", True)
    ]
    active_events.sort(key=lambda ev: (ev["date"], ev["uid"]))

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Noorts//DuckDB Release Calendar//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "NAME:DuckDB Release Calendar",
        "X-WR-CALNAME:DuckDB Release Calendar",
        "X-WR-CALDESC:Planned and past DuckDB releases from duckdb.org/release_calendar",
        "REFRESH-INTERVAL;VALUE=DURATION:PT12H",
        "X-PUBLISHED-TTL:PT12H",
    ]

    for ev in active_events:
        start = dt.date.fromisoformat(ev["date"])
        if ev.get("end_date"):
            end_exclusive = dt.date.fromisoformat(ev["end_date"]) + dt.timedelta(days=1)
        else:
            end_exclusive = start + dt.timedelta(days=1)

        summary = format_event_summary(ev)
        description = format_event_description(ev)
        url = format_event_url(ev)
        status = "CONFIRMED" if ev.get("status") == "released" else "TENTATIVE"

        categories = ["DuckDB"]
        if ev.get("status") == "released":
            categories.append("Release")
            if ev.get("lts"):
                categories.append("LTS")
        else:
            categories.append("Upcoming Release")

        vevent_lines = [
            "BEGIN:VEVENT",
            f"UID:{ev['uid']}",
            f"DTSTAMP:{_utc_to_ical(ev['last_modified'])}",
            f"CREATED:{_utc_to_ical(ev['created_at'])}",
            f"LAST-MODIFIED:{_utc_to_ical(ev['last_modified'])}",
            f"SEQUENCE:{int(ev.get('sequence', 0))}",
            f"DTSTART;VALUE=DATE:{start.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{end_exclusive.strftime('%Y%m%d')}",
            f"SUMMARY:{escape_ical_text(summary)}",
            f"DESCRIPTION:{escape_ical_text(description)}",
            f"URL:{url}",
            f"STATUS:{status}",
            "TRANSP:TRANSPARENT",
            f"CATEGORIES:{','.join(categories)}",
            "END:VEVENT",
        ]
        lines.extend(vevent_lines)

    lines.append("END:VCALENDAR")
    folded = [fold_ical_line(line) for line in lines]
    return "\r\n".join(folded) + "\r\n"


def render_index_html(
    state: dict[str, Any],
    skipped_events: list[dict[str, str]],
    pages_base_url: str = PAGES_BASE_URL,
) -> str:
    """Render a lightweight GitHub Pages landing page with subscription links and schedule."""
    ics_url = f"{pages_base_url.rstrip('/')}/{ICS_FILENAME}"
    webcal_url = re.sub(r"^https?://", "webcal://", ics_url)
    gcal_url = f"https://calendar.google.com/calendar/render?cid={webcal_url}"

    active_events = [
        ev for ev in state.get("events", {}).values() if ev.get("active", True)
    ]
    upcoming = sorted(
        [ev for ev in active_events if ev.get("status") == "upcoming"],
        key=lambda ev: (ev["date"], ev["uid"]),
    )
    past = sorted(
        [ev for ev in active_events if ev.get("status") == "released"],
        key=lambda ev: (ev["date"], ev["uid"]),
        reverse=True,
    )[:15]

    def _slip_note(ev: dict[str, Any]) -> str:
        history = ev.get("date_history", [])
        if len(history) <= 1:
            return ""
        first_date = dt.date.fromisoformat(history[0]["date"])
        last_date = dt.date.fromisoformat(history[-1]["date"])
        delta = (last_date - first_date).days
        if delta == 0:
            return " (on schedule)"
        return f" (initially {first_date.isoformat()}, {_format_day_delta(delta)})"

    upcoming_rows: list[str] = []
    for ev in upcoming:
        summary = html.escape(format_event_summary(ev))
        slip = html.escape(_slip_note(ev))
        upcoming_rows.append(
            f"        <tr><td><code>{html.escape(ev['date'])}</code></td>"
            f"<td>{summary}{slip}</td></tr>"
        )
    if not upcoming_rows:
        upcoming_rows.append(
            '        <tr><td colspan="2"><em>No dated upcoming releases at the moment.</em></td></tr>'
        )

    skipped_block = ""
    if skipped_events:
        skipped_items = "\n".join(
            f"      <li><strong>{html.escape(item['title'])}</strong> — "
            f"<code>{html.escape(item['start_date'])}</code> (skipped until an exact YYYY-MM-DD date is posted)</li>"
            for item in skipped_events
        )
        skipped_block = (
            "    <h3>Tentative (No Exact Date Yet)</h3>\n"
            "    <ul>\n"
            f"{skipped_items}\n"
            "    </ul>\n"
        )

    past_rows: list[str] = []
    for ev in past:
        summary = html.escape(format_event_summary(ev))
        url = html.escape(format_event_url(ev))
        slip = html.escape(_slip_note(ev))
        past_rows.append(
            f"        <tr><td><code>{html.escape(ev['date'])}</code></td>"
            f'<td><a href="{url}">{summary}</a>{slip}</td></tr>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>DuckDB Release Calendar (.ics)</title>
  <style>
    :root {{
      color-scheme: light dark;
      --fg: #1f2328;
      --muted: #59636e;
      --bg: #ffffff;
      --card: #f6f8fa;
      --border: #d0d7de;
      --accent: #0969da;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --fg: #e6edf3;
        --muted: #8b949e;
        --bg: #0d1117;
        --card: #161b22;
        --border: #30363d;
        --accent: #58a6ff;
      }}
    }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
      max-width: 760px;
      margin: 2rem auto;
      padding: 0 1.25rem;
      line-height: 1.6;
      color: var(--fg);
      background: var(--bg);
    }}
    a {{ color: var(--accent); }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 1rem 1.25rem;
      margin: 1.25rem 0;
    }}
    .buttons {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.75rem;
      margin-top: 0.75rem;
    }}
    .btn {{
      display: inline-block;
      padding: 0.5rem 0.9rem;
      border-radius: 6px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--fg);
      text-decoration: none;
      font-weight: 500;
    }}
    .btn:hover {{ border-color: var(--accent); }}
    table {{
      width: 100%;
      border-collapse: collapse;
      margin: 0.75rem 0 1.5rem;
    }}
    th, td {{
      text-align: left;
      padding: 0.5rem 0.6rem;
      border-bottom: 1px solid var(--border);
    }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.9em;
    }}
    .muted {{ color: var(--muted); font-size: 0.92em; }}
  </style>
</head>
<body>
  <h1>DuckDB Release Calendar</h1>
  <p>
    Auto-updated iCalendar (<code>.ics</code>) feed tracking planned and past
    <a href="{RELEASE_CALENDAR_URL}">DuckDB releases</a>, including recorded date slip history.
  </p>

  <div class="card">
    <div><strong>Feed URL:</strong> <code>{html.escape(ics_url)}</code></div>
    <div class="buttons">
      <a class="btn" href="{html.escape(webcal_url)}">Subscribe (Apple / Webcal)</a>
      <a class="btn" href="{html.escape(gcal_url)}" target="_blank" rel="noopener">Subscribe in Google Calendar</a>
      <a class="btn" href="./{ICS_FILENAME}">Download .ics</a>
    </div>
  </div>

  <h2>Upcoming Releases</h2>
  <table>
    <thead>
      <tr><th>Planned Date</th><th>Event</th></tr>
    </thead>
    <tbody>
{chr(10).join(upcoming_rows)}
    </tbody>
  </table>
{skipped_block}
  <h2>Recent Past Releases</h2>
  <table>
    <thead>
      <tr><th>Release Date</th><th>Version</th></tr>
    </thead>
    <tbody>
{chr(10).join(past_rows)}
    </tbody>
  </table>

  <p class="muted">
    Generated automatically from
    <a href="https://github.com/duckdb/duckdb-web/blob/main/_data/upcoming_releases.json">upcoming_releases.json</a>
    and <a href="{DEFAULT_PAST_CSV_URL}">duckdb-releases.csv</a>.
    Source on <a href="https://github.com/Noorts/duckdb-release-calendar">GitHub</a>.
  </p>
</body>
</html>
"""


def run(
    upcoming_source: str,
    past_csv_source: str,
    state_path: Path,
    ics_output_path: Path,
    html_output_path: Path | None = None,
    now: dt.datetime | None = None,
    min_expected_past: int = MIN_EXPECTED_PAST_RELEASES,
) -> dict[str, Any]:
    """Fetch sources, merge state, and write state.json, .ics, and optional index.html."""
    current_time = now or dt.datetime.now(dt.timezone.utc)

    raw_upcoming = fetch_text(upcoming_source)
    raw_past = fetch_text(past_csv_source)

    upcoming_events, skipped_events = parse_upcoming_json(raw_upcoming)
    past_releases = parse_past_csv(raw_past, min_expected=min_expected_past)

    existing_state = load_state(state_path)
    new_state, state_changed = merge_state(
        existing_state=existing_state,
        upcoming_events=upcoming_events,
        past_releases=past_releases,
        now=current_time,
    )

    state_text = json.dumps(new_state, indent=2, sort_keys=True) + "\n"
    ics_text = render_ics(new_state)

    if state_changed or not state_path.exists():
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(state_text, encoding="utf-8")

    ics_output_path.parent.mkdir(parents=True, exist_ok=True)
    # Write binary to preserve exact CRLF line endings on all platforms.
    ics_bytes = ics_text.encode("utf-8")
    ics_changed = (not ics_output_path.exists()) or (ics_output_path.read_bytes() != ics_bytes)
    if ics_changed:
        ics_output_path.write_bytes(ics_bytes)

    html_changed = False
    if html_output_path is not None:
        html_text = render_index_html(new_state, skipped_events=skipped_events)
        html_output_path.parent.mkdir(parents=True, exist_ok=True)
        html_changed = (not html_output_path.exists()) or (
            html_output_path.read_text(encoding="utf-8") != html_text
        )
        if html_changed:
            html_output_path.write_text(html_text, encoding="utf-8")

    return {
        "upcoming_count": len(upcoming_events),
        "skipped_count": len(skipped_events),
        "past_count": len(past_releases),
        "state_changed": state_changed,
        "ics_changed": ics_changed,
        "html_changed": html_changed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate DuckDB release calendar .ics feed.")
    parser.add_argument(
        "--upcoming-source",
        default=DEFAULT_UPCOMING_URL,
        help="URL or local path to upcoming_releases.json",
    )
    parser.add_argument(
        "--past-csv-source",
        default=DEFAULT_PAST_CSV_URL,
        help="URL or local path to duckdb-releases.csv",
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path("state.json"),
        help="Path to persistent state.json file",
    )
    parser.add_argument(
        "--ics-out",
        type=Path,
        default=Path("docs") / ICS_FILENAME,
        help="Output path for generated .ics file",
    )
    parser.add_argument(
        "--html-out",
        type=Path,
        default=Path("docs") / "index.html",
        help="Output path for generated index.html (pass empty string to skip)",
    )
    args = parser.parse_args(argv)

    html_out = args.html_out if str(args.html_out).strip() else None
    summary = run(
        upcoming_source=args.upcoming_source,
        past_csv_source=args.past_csv_source,
        state_path=args.state,
        ics_output_path=args.ics_out,
        html_output_path=html_out,
    )
    print(
        f"Generated calendar: {summary['upcoming_count']} upcoming "
        f"({summary['skipped_count']} fuzzy skipped), "
        f"{summary['past_count']} past releases "
        f"(state_changed={summary['state_changed']}, ics_changed={summary['ics_changed']})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
