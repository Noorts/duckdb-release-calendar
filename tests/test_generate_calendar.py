import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import generate_calendar as gc  # noqa: E402


SAMPLE_CSV_HEADER = (
    "release_date,version_number,lts,codename,duck_species_primary,"
    "duck_species_secondary,duck_wikipage,blog_post,end_of_life\n"
)

SAMPLE_PAST_CSV = (
    SAMPLE_CSV_HEADER
    + "2026-11-20,2.0.1,true,,,,,https://duckdb.org/2026/11/20/announcing-duckdb-201,\n"
    + "2026-10-21,2.0.0,true,Cinnamon Teal,Spatula cyanoptera,Cinnamon teal,"
    + "https://en.wikipedia.org/wiki/Cinnamon_teal,https://duckdb.org/2026/10/21/announcing-duckdb-200,2027-10-22\n"
    + "2025-07-08,1.3.2,false,,,,,,\n"
)


def unfold_ics(ics_text: str) -> list[str]:
    """Unfold RFC 5545 CRLF-folded lines."""
    assert "\r\n" in ics_text
    # Ensure no bare LF exists.
    assert "\n" not in ics_text.replace("\r\n", "")
    unfolded = ics_text.replace("\r\n ", "").replace("\r\n\t", "")
    return [line for line in unfolded.split("\r\n") if line]


def extract_vevents(ics_text: str) -> list[dict[str, str]]:
    """Parse VEVENT blocks into dicts keyed by property name."""
    lines = unfold_ics(ics_text)
    events: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for line in lines:
        if line == "BEGIN:VEVENT":
            current = {}
        elif line == "END:VEVENT":
            assert current is not None
            events.append(current)
            current = None
        elif current is not None:
            key, _, val = line.partition(":")
            current[key] = val
    return events


class TestParsing(unittest.TestCase):
    def test_parse_upcoming_skips_fuzzy_dates(self):
        raw = json.dumps(
            [
                {"title": "Release 2.0.2", "start_date": "2027-01-13"},
                {"title": "Release 2.1.0", "start_date": "H1 2027"},
                {"title": "Release 2.2.0", "start_date": "2027 H2"},
                {"title": "Release 2.3.0", "start_date": "TBD"},
                {"title": "Feature freeze for 2.1.0", "start_date": "2027-03-01"},
            ]
        )
        dated, skipped = gc.parse_upcoming_json(raw)
        self.assertEqual(len(dated), 2)
        self.assertEqual(dated[0]["key"], "release-2.0.2")
        self.assertEqual(dated[0]["date"], "2027-01-13")
        self.assertEqual(dated[1]["key"], "event-feature-freeze-for-2-1-0")
        self.assertIsNone(dated[1]["version"])
        self.assertEqual(
            [s["start_date"] for s in skipped],
            ["H1 2027", "2027 H2", "TBD"],
        )

    def test_parse_upcoming_empty_list_is_valid(self):
        dated, skipped = gc.parse_upcoming_json("[]")
        self.assertEqual(dated, [])
        self.assertEqual(skipped, [])

    def test_parse_upcoming_multi_version_title_does_not_collide(self):
        raw = json.dumps([{"title": "Release 1.4.6 and 2.0.2", "start_date": "2027-01-15"}])
        dated, _ = gc.parse_upcoming_json(raw)
        self.assertEqual(dated[0]["key"], "event-release-1-4-6-and-2-0-2")
        self.assertIsNone(dated[0]["version"])

    def test_parse_upcoming_malformed_raises(self):
        with self.assertRaises(gc.UpstreamDataError):
            gc.parse_upcoming_json("{not valid json")
        with self.assertRaises(gc.UpstreamDataError):
            gc.parse_upcoming_json('{"not": "a list"}')
        with self.assertRaises(gc.UpstreamDataError):
            gc.parse_upcoming_json('[{"title": "Missing date"}]')

    def test_parse_past_csv_malformed_or_too_small_raises(self):
        with self.assertRaises(gc.UpstreamDataError):
            gc.parse_past_csv("wrong,headers\n1,2\n", min_expected=1)
        with self.assertRaises(gc.UpstreamDataError):
            gc.parse_past_csv(SAMPLE_PAST_CSV, min_expected=50)


class TestSlipTrackingAndMerge(unittest.TestCase):
    def test_slip_history_preserved_from_upcoming_to_released(self):
        t1 = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)
        t2 = dt.datetime(2027, 1, 10, 12, 0, tzinfo=dt.timezone.utc)
        t3 = dt.datetime(2027, 1, 18, 12, 0, tzinfo=dt.timezone.utc)
        t4 = dt.datetime(2027, 1, 22, 12, 0, tzinfo=dt.timezone.utc)

        past_initial = gc.parse_past_csv(SAMPLE_PAST_CSV, min_expected=1)

        # Day 1: 2.0.2 initially planned for 2027-01-13
        up1, _ = gc.parse_upcoming_json(
            json.dumps([{"title": "Release 2.0.2", "start_date": "2027-01-13"}])
        )
        state1, changed1 = gc.merge_state({"schema_version": 1, "events": {}}, up1, past_initial, t1)
        self.assertTrue(changed1)
        ev1 = state1["events"]["release-2.0.2"]
        uid = ev1["uid"]
        self.assertEqual(ev1["status"], "upcoming")
        self.assertEqual(ev1["sequence"], 0)
        self.assertEqual(len(ev1["date_history"]), 1)

        # Idempotent re-run with no changes at a later timestamp
        state1_repeat, changed_repeat = gc.merge_state(state1, up1, past_initial, t2)
        self.assertFalse(changed_repeat)
        self.assertEqual(state1_repeat, state1)
        self.assertEqual(gc.render_ics(state1_repeat), gc.render_ics(state1))

        # Day 2: 2.0.2 slips by 7 days to 2027-01-20
        up2, _ = gc.parse_upcoming_json(
            json.dumps([{"title": "Release 2.0.2", "start_date": "2027-01-20"}])
        )
        state2, changed2 = gc.merge_state(state1, up2, past_initial, t2)
        self.assertTrue(changed2)
        ev2 = state2["events"]["release-2.0.2"]
        self.assertEqual(ev2["uid"], uid)
        self.assertEqual(ev2["sequence"], 1)
        self.assertEqual([h["date"] for h in ev2["date_history"]], ["2027-01-13", "2027-01-20"])

        # Day 3: temporarily changes to TBD (skipped), then disappears from active ICS
        up3, skipped3 = gc.parse_upcoming_json(
            json.dumps([{"title": "Release 2.0.2", "start_date": "TBD"}])
        )
        self.assertEqual(len(skipped3), 1)
        state3, changed3 = gc.merge_state(state2, up3, past_initial, t3)
        self.assertTrue(changed3)
        self.assertFalse(state3["events"]["release-2.0.2"]["active"])
        ics3_events = extract_vevents(gc.render_ics(state3))
        self.assertNotIn(uid, [e["UID"] for e in ics3_events])

        # Day 4: 2.0.2 actually ships on 2027-01-22 in duckdb-releases.csv
        past_after = gc.parse_past_csv(
            SAMPLE_CSV_HEADER
            + "2027-01-22,2.0.2,true,,,,,https://duckdb.org/2027/01/22/announcing-duckdb-202,\n"
            + SAMPLE_PAST_CSV[len(SAMPLE_CSV_HEADER) :],
            min_expected=1,
        )
        state4, changed4 = gc.merge_state(state3, [], past_after, t4)
        self.assertTrue(changed4)
        ev4 = state4["events"]["release-2.0.2"]
        self.assertEqual(ev4["uid"], uid)
        self.assertTrue(ev4["active"])
        self.assertEqual(ev4["status"], "released")
        self.assertEqual(ev4["date"], "2027-01-22")
        self.assertGreater(ev4["sequence"], ev2["sequence"])
        self.assertEqual(
            [(h["date"], h["kind"]) for h in ev4["date_history"]],
            [
                ("2027-01-13", "planned"),
                ("2027-01-20", "planned"),
                ("2027-01-22", "released"),
            ],
        )

        # Verify rendered ICS preserves UID and slip history
        ics4 = gc.render_ics(state4)
        by_uid = {e["UID"]: e for e in extract_vevents(ics4)}
        self.assertIn(uid, by_uid)
        v = by_uid[uid]
        self.assertEqual(v["STATUS"], "CONFIRMED")
        self.assertEqual(v["DTSTART;VALUE=DATE"], "20270122")
        self.assertEqual(v["DTEND;VALUE=DATE"], "20270123")
        self.assertEqual(v["SUMMARY"], "DuckDB v2.0.2 (LTS)")
        self.assertEqual(v["URL"], "https://duckdb.org/2027/01/22/announcing-duckdb-202")
        self.assertIn("slipped +9 days from initial target 2027-01-13", v["DESCRIPTION"])
        self.assertIn("2027-01-20 (planned\\, seen 2027-01-10) [+7 days]", v["DESCRIPTION"])
        self.assertIn("2027-01-22 (released) [+2 days]", v["DESCRIPTION"])

    def test_released_takes_precedence_if_in_both_sources(self):
        now = dt.datetime(2026, 11, 20, 12, 0, tzinfo=dt.timezone.utc)
        up, _ = gc.parse_upcoming_json(
            json.dumps([{"title": "Release 2.0.1", "start_date": "2026-11-20"}])
        )
        past = gc.parse_past_csv(SAMPLE_PAST_CSV, min_expected=1)
        state, _ = gc.merge_state({"schema_version": 1, "events": {}}, up, past, now)
        self.assertEqual(state["events"]["release-2.0.1"]["status"], "released")


class TestRFC5545Formatting(unittest.TestCase):
    def test_fold_ical_line_respects_75_utf8_octets(self):
        # Mix ASCII and multi-byte UTF-8 characters (e.g., curly quotes and accented letters).
        line = "DESCRIPTION:" + ("DuckDB “Islandica” café release — " * 5)
        folded = gc.fold_ical_line(line)
        segments = folded.split("\r\n")
        for seg in segments:
            self.assertLessEqual(len(seg.encode("utf-8")), 75)
        # Unfolding recovers exact original string.
        self.assertEqual(folded.replace("\r\n ", ""), line)

    def test_end_to_end_run_idempotency(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            up_file = tmp / "upcoming.json"
            past_file = tmp / "past.csv"
            state_file = tmp / "state.json"
            ics_file = tmp / "docs" / "duckdb-releases.ics"
            html_file = tmp / "docs" / "index.html"

            up_file.write_text(
                json.dumps(
                    [
                        {"title": "Release 2.0.2", "start_date": "2027-01-13"},
                        {"title": "Release 2.1.0", "start_date": "H1 2027"},
                    ]
                ),
                encoding="utf-8",
            )
            past_file.write_text(SAMPLE_PAST_CSV, encoding="utf-8")

            t1 = dt.datetime(2026, 12, 26, 14, 0, tzinfo=dt.timezone.utc)
            t2 = dt.datetime(2026, 12, 27, 14, 0, tzinfo=dt.timezone.utc)

            res1 = gc.run(
                str(up_file),
                str(past_file),
                state_file,
                ics_file,
                html_file,
                now=t1,
                min_expected_past=1,
            )
            self.assertTrue(res1["state_changed"])
            self.assertTrue(res1["ics_changed"])
            self.assertTrue(res1["html_changed"])
            self.assertEqual(res1["upcoming_count"], 1)
            self.assertEqual(res1["skipped_count"], 1)
            self.assertEqual(res1["past_count"], 3)

            ics_first = ics_file.read_bytes()
            html_first = html_file.read_text(encoding="utf-8")
            self.assertIn("H1 2027", html_first)

            # Second run with same upstream data produces zero changes.
            res2 = gc.run(
                str(up_file),
                str(past_file),
                state_file,
                ics_file,
                html_file,
                now=t2,
                min_expected_past=1,
            )
            self.assertFalse(res2["state_changed"])
            self.assertFalse(res2["ics_changed"])
            self.assertFalse(res2["html_changed"])
            self.assertEqual(ics_file.read_bytes(), ics_first)

            # Check fallback GitHub URL for older release without blog_post (1.3.2).
            events = {e["UID"]: e for e in extract_vevents(ics_first.decode("utf-8"))}
            v132 = events[f"duckdb-release-1.3.2@{gc.UID_DOMAIN}"]
            self.assertEqual(v132["URL"], "https://github.com/duckdb/duckdb/releases/tag/v1.3.2")
            self.assertEqual(v132["TRANSP"], "TRANSPARENT")

            # Check LTS + codename + EOL formatting (2.0.0).
            v200 = events[f"duckdb-release-2.0.0@{gc.UID_DOMAIN}"]
            self.assertEqual(v200["SUMMARY"], 'DuckDB v2.0.0 "Cinnamon Teal" (LTS)')
            self.assertIn("End of life: 2027-10-22.", v200["DESCRIPTION"])


if __name__ == "__main__":
    unittest.main()
