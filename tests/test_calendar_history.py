"""Follow a day through the real dashboard, History shell and htmx list."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from _app_factory import AppTestCase
from conftest import makeDatabaseWithData, normalizeTrackForTest


class TestCalendarHistory(AppTestCase):
    def setUp(self):
        self.dash = self._makeApp()
        tmp = self.enterContext(TemporaryDirectory())
        self.db = makeDatabaseWithData(Path(tmp) / "calendar.db", {}, [], username="alice")
        self.addCleanup(self.db.repo.connectionManager.close)
        self.db.tz = ZoneInfo("Europe/Zurich")
        self.dbs = {"alice": self.db}
        self.client = self._loginAs()

    def _calendar(self, today):
        calendar = self.db.getListeningCalendar(now=today, weeks=2)
        with patch.object(self.db, "getListeningCalendar", return_value=calendar) as fetch:
            body = self.client.get("/?interval=month")
            fetch.assert_called_once_with()
        return BeautifulSoup(body.data, "html.parser").select_one(".streak-calendar-grid")

    def _history(self, link):
        shell = BeautifulSoup(self.client.get(link).data, "html.parser")
        url = shell.select_one("#historyResults [hx-get]")["hx-get"]
        response = self.client.get(url, headers={"HX-Request": "true"})
        self.assertEqual(response.status_code, 200)
        return response.get_data(as_text=True)

    def test_one_tab_stop_quiet_days_open_and_future_cells_are_inert(self):
        grid = self._calendar(datetime(2026, 7, 23, tzinfo=self.db.tz))  # Thursday
        self.assertEqual(grid["role"], "toolbar")
        self.assertEqual(len(grid.select("a")), 11)
        self.assertEqual(len(grid.select('a[tabindex="-1"]')), 10)
        self.assertEqual(grid.select_one('a[tabindex="0"]')["data-date"], "2026-07-23")
        self.assertEqual(len(grid.select(".is-future")), 3)
        self.assertFalse(grid.select(".is-future:is([href], [data-date], [tabindex])"))
        quiet = grid.select_one('[data-date="2026-07-22"]')
        self.assertIn("0 plays", quiet["aria-label"])
        self.assertIn("No matches for this filter.", self._history(quiet["href"]))

    def test_history_keeps_its_full_play_default_when_calendar_counts_a_partial(self):
        when = datetime(2026, 7, 23, 12, tzinfo=self.db.tz)
        for key, ms, skip in (("Partial", 10_000, 0), ("Skipped", 1_000, 1)):
            track = normalizeTrackForTest({"id": key, "name": f"Song {key}", "duration": 200_000})
            self.db.repo.upsertTrack(track)
            self.db.repo.insertPlay("alice", key, when.timestamp() + ms / 1000, ms, is_skip=skip)
        self.db.repo.commit()

        cell = self._calendar(when).select_one('[data-date="2026-07-23"]')
        self.assertEqual(cell["data-count"], "1")
        self.assertIn("No matches for this filter.", self._history(cell["href"]))
        unfiltered = self._history(cell["href"] + "&fullOnly=0")
        self.assertIn("Song Partial", unfiltered)
        self.assertIn("Song Skipped", unfiltered)

    def test_the_profile_day_is_midnight_to_next_midnight_even_across_dst(self):
        for month, day, hours in ((3, 29, 23), (10, 25, 25)):
            with self.subTest(hours=hours):
                midnight = datetime(2026, month, day, tzinfo=self.db.tz)
                start = midnight.timestamp()
                end = start + hours * 3600
                for key, at in (("Before", start - 1), ("First", start), ("Last", end - 1), ("After", end)):
                    self.db.repo.upsertTrack(normalizeTrackForTest({"id": key, "name": f"Song {key}"}))
                    self.db.repo.insertPlay("alice", key, at, 60_000)
                self.db.repo.commit()

                date = midnight.date().isoformat()
                cell = self._calendar(midnight + timedelta(days=1)).select_one(f'[data-date="{date}"]')
                self.assertEqual(cell["data-count"], "2")
                self.assertIn("2 plays, 2m", cell["aria-label"])
                self.assertEqual(cell["href"], f"/history?interval=custom&startDate={date}&endDate={date}")
                body = self._history(cell["href"])
                self.assertIn("Song First", body)
                self.assertIn("Song Last", body)
                self.assertNotIn("Song Before", body)
                self.assertNotIn("Song After", body)
