# DuckDB Release Calendar

Auto-updated iCalendar (`.ics`) subscription feed for planned and past [DuckDB releases](https://duckdb.org/release_calendar), published via GitHub Actions and GitHub Pages.

## Subscribe

* **iCalendar feed URL:** `https://noorts.github.io/duckdb-release-calendar/duckdb-releases.ics`
* **Apple Calendar / Webcal:** `webcal://noorts.github.io/duckdb-release-calendar/duckdb-releases.ics`
* **Google Calendar:** [Add via URL](https://calendar.google.com/calendar/render?cid=webcal://noorts.github.io/duckdb-release-calendar/duckdb-releases.ics)
* **Overview page:** https://noorts.github.io/duckdb-release-calendar/

## How It Works

Vibe-coded.

Once per day, [`.github/workflows/update-calendar.yml`](.github/workflows/update-calendar.yml) runs [`scripts/generate_calendar.py`](scripts/generate_calendar.py) (stdlib-only Python) to combine two official DuckDB sources:

1. **Upcoming releases:** [`_data/upcoming_releases.json`](https://github.com/duckdb/duckdb-web/blob/main/_data/upcoming_releases.json) (the data file behind `duckdb.org/release_calendar`).
2. **Past releases:** [`duckdb-releases.csv`](https://duckdb.org/data/duckdb-releases.csv).

Key behaviors:

* **Slip tracking & stable UIDs:** Each release gets a deterministic `UID` tied to its version (not its date) and tracks changes in `state.json`. When a planned release slips, its calendar event moves in place (`SEQUENCE` increments) and its `DESCRIPTION` records the date history and slip delta.
* **Seamless transition on release:** Once an upcoming release ships and moves to `duckdb-releases.csv`, it keeps the same `UID` and all accumulated slip history while transitioning from `TENTATIVE` to `CONFIRMED` with codename, LTS status, and announcement links.
* **Fuzzy dates skipped:** Non-exact entries such as `H1 2027` or `TBD` are ignored until an exact `YYYY-MM-DD` target date is posted.
* **Calendar-friendly events:** All-day (`VALUE=DATE`), marked Free (`TRANSP:TRANSPARENT`), RFC 5545 compliant (CRLF + 75-octet UTF-8 line folding).
* **Safe failure & keep-alive:** Malformed upstream responses abort before overwriting the published `.ics`. A 45-day keep-alive prevents GitHub from disabling the scheduled workflow during quiet periods.

## Local Usage & Tests

```bash
python3 -m unittest discover -s tests -v
python3 scripts/generate_calendar.py
```
