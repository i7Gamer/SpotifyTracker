"""Local-timezone chart bucketing (services/time_buckets.py).

Pure layout logic tested against plain lists of pre-aggregated bucket rows -
no DB - mirroring test_listening_calendar.py. Database.database's
getGenreTrends/getArtistTrend/getHourOfDayHeatmap/getGenreHourOfDayHeatmap/
getListeningTimeSeries wiring into these is covered by the existing
chart/heatmap/trend route and Database-level tests (test_chart_stats.py,
test_trends.py, test_trend_buckets.py, test_repository_genre_trend.py, ...) -
this file is the pure-function net underneath them, with hand-computed
oracles (a property test needs an oracle recomputed a different way, not the
formula under test read back at itself)."""
import os
import sys
import datetime
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import services.time_buckets as timeBucketsModule
from services.time_buckets import (
    bucketKey, bucketRowsByKey, fillHeatmapGrid, buildTimeSeries,
    MAX_TIME_SERIES_BUCKETS, TIME_SERIES_MIN_BUCKET_DAYS,
)

_UTC = datetime.timezone.utc
_NY = ZoneInfo("America/New_York")
#< Europe/Berlin: clocks spring forward 02:00->03:00 CET->CEST on
#  2026-03-29 (that local hour never happens) and fall back 03:00->02:00
#  CEST->CET on 2026-10-25 (that local hour happens twice) - hand-verified
#  against the zoneinfo data itself (utcoffset()/fold), independent of the
#  bucketing code under test.
_BERLIN = ZoneInfo("Europe/Berlin")


def _row(ts, totalTimeListened=1000, plays=1, skips=0, **extra):
    row = {"bucketStartTs": ts, "totalTimeListened": totalTimeListened, "plays": plays}
    if skips is not None:
        row["skips"] = skips
    row.update(extra)
    return row


class TestBucketKey(unittest.TestCase):
    """2026-07-22 is a Wednesday; the Monday of its week is 2026-07-20 (hand
    verified against a calendar, independent of the code under test)."""

    _WEDNESDAY = datetime.datetime(2026, 7, 22, 14, 35, 9, tzinfo=_UTC)

    def test_day_groupby_is_the_local_calendar_date(self):
        self.assertEqual(bucketKey(self._WEDNESDAY, "day", _UTC), "2026-07-22")

    def test_unknown_groupby_falls_back_to_day(self):
        self.assertEqual(bucketKey(self._WEDNESDAY, "not-a-real-groupby", _UTC), "2026-07-22")

    def test_week_groupby_is_the_monday_of_that_week(self):
        self.assertEqual(bucketKey(self._WEDNESDAY, "week", _UTC), "2026-07-20")

    def test_hour_groupby_truncates_to_the_hour(self):
        self.assertEqual(bucketKey(self._WEDNESDAY, "hour", _UTC), "2026-07-22 14:00")

    def test_month_groupby_is_year_and_month(self):
        self.assertEqual(bucketKey(self._WEDNESDAY, "month", _UTC), "2026-07")

    def test_keys_are_lexically_sortable_across_the_month_seam(self):
        """getGenreTrends/getArtistTrend sort the bucket-key union directly -
        no date parsing - so "2026-08" must sort after "2026-07-31"."""
        july31 = datetime.datetime(2026, 7, 31, tzinfo=_UTC)
        august1 = datetime.datetime(2026, 8, 1, tzinfo=_UTC)
        self.assertLess(bucketKey(july31, "day", _UTC), bucketKey(august1, "day", _UTC))

    def test_a_non_utc_timezone_shifts_the_day_boundary(self):
        """23:30 UTC on the 22nd is 19:30 the same day in New York (UTC-4 in
        July, DST) - not yet past midnight there, unlike a naive UTC read."""
        lateUtc = datetime.datetime(2026, 7, 22, 23, 30, tzinfo=_UTC)
        self.assertEqual(bucketKey(lateUtc, "day", _NY), "2026-07-22")
        stillLater = datetime.datetime(2026, 7, 23, 3, 30, tzinfo=_UTC)   #< 23:30 EDT on the 22nd
        self.assertEqual(bucketKey(stillLater, "day", _NY), "2026-07-22")


class TestBucketRowsByKey(unittest.TestCase):
    def test_pairs_each_row_with_its_bucket_key_in_order(self):
        ts1 = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=_UTC).timestamp()
        ts2 = datetime.datetime(2026, 7, 21, 10, 0, tzinfo=_UTC).timestamp()
        rows = [_row(ts1, plays=3), _row(ts2, plays=5)]

        result = bucketRowsByKey(rows, _UTC, "day")

        self.assertEqual([key for key, _ in result], ["2026-07-20", "2026-07-21"])
        self.assertEqual([row["plays"] for _, row in result], [3, 5])

    def test_rows_sharing_a_bucketStartTs_get_the_same_key(self):
        ts = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=_UTC).timestamp()
        rows = [_row(ts, plays=1), _row(ts, plays=2)]

        result = bucketRowsByKey(rows, _UTC, "week")

        self.assertEqual([key for key, _ in result], ["2026-07-20", "2026-07-20"])

    def test_the_timezone_conversion_is_memoized_per_distinct_timestamp(self):
        """The whole point of the cache: 5 rows sharing one bucketStartTs must
        convert it to a local datetime once, not 5 times (bucketKeyCache's
        original justification - ~77k rows collapsing to ~21k conversions on
        a large library)."""
        ts = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=_UTC).timestamp()
        rows = [_row(ts) for _ in range(5)]

        with patch.object(timeBucketsModule, "convertToDatetime",
                          wraps=timeBucketsModule.convertToDatetime) as spy:
            bucketRowsByKey(rows, _UTC, "day")

        self.assertEqual(spy.call_count, 1)

    def test_empty_rows_returns_empty(self):
        self.assertEqual(bucketRowsByKey([], _UTC, "day"), [])


class TestFillHeatmapGrid(unittest.TestCase):
    """2026-07-20 00:00 UTC is a Monday (weekday()==0) - hand-verified via
    datetime.timestamp()/fromtimestamp(), independent of the bucketing code."""

    def test_returns_a_7_by_24_grid_of_zeroed_cells_for_no_rows(self):
        grid = fillHeatmapGrid([], _UTC)

        self.assertEqual(len(grid), 7)
        self.assertTrue(all(len(row) == 24 for row in grid))
        self.assertEqual(grid[0][0], {"totalTimeListened": 0, "plays": 0})

    def test_a_row_lands_in_its_local_weekday_and_hour_cell(self):
        monday3am = datetime.datetime(2026, 7, 20, 3, 0, tzinfo=_UTC)
        self.assertEqual(monday3am.weekday(), 0)   #< Monday, hand check
        ts = monday3am.timestamp()

        grid = fillHeatmapGrid([_row(ts, totalTimeListened=5000, plays=2)], _UTC)

        self.assertEqual(grid[0][3], {"totalTimeListened": 5000, "plays": 2})
        # Every other cell stays at zero.
        self.assertEqual(grid[0][4], {"totalTimeListened": 0, "plays": 0})
        self.assertEqual(grid[1][3], {"totalTimeListened": 0, "plays": 0})

    def test_two_rows_in_the_same_cell_accumulate(self):
        monday3am = datetime.datetime(2026, 7, 20, 3, 0, tzinfo=_UTC).timestamp()
        monday3_15am = datetime.datetime(2026, 7, 20, 3, 15, tzinfo=_UTC).timestamp()

        grid = fillHeatmapGrid(
            [_row(monday3am, totalTimeListened=1000, plays=1),
             _row(monday3_15am, totalTimeListened=2000, plays=3)],
            _UTC)

        self.assertEqual(grid[0][3], {"totalTimeListened": 3000, "plays": 4})

    def test_a_non_utc_timezone_shifts_the_weekday_and_hour(self):
        """23:30 UTC on Sunday the 19th is 19:30 EDT the same Sunday in New
        York (UTC-4 in July) - both land on Sunday (weekday 6), but at
        different hours."""
        sundayLateUtc = datetime.datetime(2026, 7, 19, 23, 30, tzinfo=_UTC)
        self.assertEqual(sundayLateUtc.weekday(), 6)   #< Sunday, hand check
        ts = sundayLateUtc.timestamp()

        gridUtc = fillHeatmapGrid([_row(ts)], _UTC)
        gridNy = fillHeatmapGrid([_row(ts)], _NY)

        self.assertEqual(gridUtc[6][23]["plays"], 1)   #< Sunday 23:30 UTC
        self.assertEqual(gridNy[6][19]["plays"], 1)    #< Sunday 19:30 in New York


class TestBuildTimeSeries(unittest.TestCase):
    def test_empty_rows_with_no_explicit_range_is_empty(self):
        self.assertEqual(buildTimeSeries([], _UTC, "day"), [])

    def test_a_single_row_produces_one_bucket_when_the_range_is_implicit(self):
        ts = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=_UTC).timestamp()

        result = buildTimeSeries([_row(ts, totalTimeListened=4000, plays=2)], _UTC, "day")

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0], {"label": "2026-07-20", "totalTimeListened": 4000,
                                     "plays": 2, "skips": 0})

    def test_gaps_between_rows_are_zero_filled(self):
        """A play on the 20th and one on the 23rd must gap-fill the 21st and
        22nd as zero buckets, not skip straight from one to the other."""
        ts1 = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=_UTC).timestamp()
        ts2 = datetime.datetime(2026, 7, 23, 10, 0, tzinfo=_UTC).timestamp()

        result = buildTimeSeries([_row(ts1, plays=1), _row(ts2, plays=1)], _UTC, "day")

        self.assertEqual([b["label"] for b in result],
                         ["2026-07-20", "2026-07-21", "2026-07-22", "2026-07-23"])
        self.assertEqual([b["plays"] for b in result], [1, 0, 0, 1])

    def test_skips_default_to_zero_when_the_row_omits_them(self):
        ts = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=_UTC).timestamp()
        row = _row(ts, skips=None)   #< _row omits the "skips" key entirely when skips=None

        result = buildTimeSeries([row], _UTC, "day")

        self.assertEqual(result[0]["skips"], 0)

    def test_explicit_start_and_end_bound_the_gap_fill_beyond_the_rows(self):
        ts = datetime.datetime(2026, 7, 21, 10, 0, tzinfo=_UTC).timestamp()
        start = datetime.datetime(2026, 7, 20, tzinfo=_UTC)
        end = datetime.datetime(2026, 7, 24, tzinfo=_UTC)   #< half-open, so up to the 23rd

        result = buildTimeSeries([_row(ts, plays=9)], _UTC, "day", startDate=start, endDate=end)

        self.assertEqual([b["label"] for b in result],
                         ["2026-07-20", "2026-07-21", "2026-07-22", "2026-07-23"])
        self.assertEqual([b["plays"] for b in result], [0, 9, 0, 0])

    def test_week_groupby_buckets_by_monday(self):
        ts1 = datetime.datetime(2026, 7, 22, tzinfo=_UTC).timestamp()   #< Wed, week of 7/20
        ts2 = datetime.datetime(2026, 7, 29, tzinfo=_UTC).timestamp()   #< Wed, week of 7/27

        result = buildTimeSeries([_row(ts1, plays=1), _row(ts2, plays=1)], _UTC, "week")

        self.assertEqual([b["label"] for b in result], ["2026-07-20", "2026-07-27"])

    def test_month_groupby_advances_a_calendar_month_not_a_fixed_span(self):
        ts1 = datetime.datetime(2026, 1, 31, tzinfo=_UTC).timestamp()
        ts2 = datetime.datetime(2026, 3, 1, tzinfo=_UTC).timestamp()

        result = buildTimeSeries([_row(ts1, plays=1), _row(ts2, plays=1)], _UTC, "month")

        #< Jan (31 days) then Feb (28) must each count as ONE bucket, not
        #  however many 31-day steps it'd take a fixed timedelta to cross them
        self.assertEqual([b["label"] for b in result], ["2026-01", "2026-02", "2026-03"])

    def test_hour_groupby_advances_by_one_hour(self):
        ts1 = datetime.datetime(2026, 7, 20, 10, 0, tzinfo=_UTC).timestamp()
        ts2 = datetime.datetime(2026, 7, 20, 12, 0, tzinfo=_UTC).timestamp()

        result = buildTimeSeries([_row(ts1, plays=1), _row(ts2, plays=1)], _UTC, "hour")

        self.assertEqual([b["label"] for b in result],
                         ["2026-07-20 10:00", "2026-07-20 11:00", "2026-07-20 12:00"])
        self.assertEqual([b["plays"] for b in result], [1, 0, 1])

    def test_a_range_implying_more_than_the_cap_is_clamped_to_the_newest_end(self):
        """MAX_TIME_SERIES_BUCKETS is the gap-fill's hard ceiling (an
        unvalidated centuries-long range must not emit one bucket per day
        across it) - the START is clamped up so the newest data survives."""
        ts = datetime.datetime(2023, 11, 14, tzinfo=_UTC).timestamp()
        start = datetime.datetime(1200, 1, 1, tzinfo=_UTC)
        end = datetime.datetime(2024, 1, 1, tzinfo=_UTC)

        result = buildTimeSeries([_row(ts, plays=1)], _UTC, "day", startDate=start, endDate=end)

        #< +1: re-aligning the clamped start onto the bucket grid can add one
        self.assertLessEqual(len(result), MAX_TIME_SERIES_BUCKETS + 1)
        self.assertEqual(sum(b["plays"] for b in result), 1)
        self.assertEqual(result[-1]["label"], "2023-12-31")

    def test_a_normal_range_is_not_clamped(self):
        ts = datetime.datetime(2026, 7, 20, tzinfo=_UTC).timestamp()
        start = datetime.datetime(2026, 7, 1, tzinfo=_UTC)
        end = datetime.datetime(2026, 7, 31, tzinfo=_UTC)

        result = buildTimeSeries([_row(ts, plays=1)], _UTC, "day", startDate=start, endDate=end)

        self.assertEqual(len(result), 30)

    def test_a_non_utc_timezone_buckets_by_the_local_day(self):
        """23:30 UTC on the 22nd is still the 22nd in New York (EDT,
        UTC-4) - a UTC-only bucketer would put it on the 23rd instead."""
        ts = datetime.datetime(2026, 7, 22, 23, 30, tzinfo=_UTC).timestamp()

        resultUtc = buildTimeSeries([_row(ts, plays=1)], _UTC, "day")
        resultNy = buildTimeSeries([_row(ts, plays=1)], _NY, "day")

        self.assertEqual(resultUtc[0]["label"], "2026-07-22")
        self.assertEqual(resultNy[0]["label"], "2026-07-22")


class TestBuildTimeSeriesHourAcrossDST(unittest.TestCase):
    """2026-09-04 review, F-C-3: the "hour" gap-fill used to advance the
    cursor by a naive `timedelta(hours=1)` on a zoneinfo-aware datetime,
    which only ever touches the naive wall-clock fields. On the two
    Europe/Berlin DST-transition days that walked straight over the local
    hour that never happened (spring-forward: a permanently-empty phantom
    "02:00" bar) and separately visited the doubled local hour only once,
    under whichever of its two instants the naive walk happened to land on
    (fall-back). Fixed by stepping a real elapsed hour via a UTC round-trip
    and deduping a repeated label (see buildTimeSeries's "hour" branch and
    the loop below it)."""

    def test_an_ordinary_day_still_yields_24_sequential_hour_buckets(self):
        """Control: a day with no DST transition, on the same tz the
        transition tests use, must be completely unaffected by the fix."""
        start = datetime.datetime(2026, 7, 15, 0, 0, tzinfo=_BERLIN)
        end = datetime.datetime(2026, 7, 16, 0, 0, tzinfo=_BERLIN)
        ts = datetime.datetime(2026, 7, 15, 9, 30, tzinfo=_BERLIN).timestamp()

        result = buildTimeSeries([_row(ts, plays=3)], _BERLIN, "hour",
                                 startDate=start, endDate=end)

        self.assertEqual(
            [b["label"] for b in result],
            [f"2026-07-15 {h:02d}:00" for h in range(24)])
        self.assertEqual(sum(b["plays"] for b in result), 3)

    def test_spring_forward_day_has_23_hour_buckets_and_no_phantom_hour(self):
        """2026-03-29: Europe/Berlin clocks jump 02:00 -> 03:00 CEST. That
        local hour never happens, so it must never be emitted - not as an
        always-empty bar."""
        start = datetime.datetime(2026, 3, 29, 0, 0, tzinfo=_BERLIN)
        end = datetime.datetime(2026, 3, 30, 0, 0, tzinfo=_BERLIN)
        #< a real play either side of the gap, so the walk has data to carry
        ts1 = datetime.datetime(2026, 3, 29, 1, 30, tzinfo=_BERLIN).timestamp()
        ts2 = datetime.datetime(2026, 3, 29, 3, 30, tzinfo=_BERLIN).timestamp()

        result = buildTimeSeries([_row(ts1, plays=1), _row(ts2, plays=1)],
                                 _BERLIN, "hour", startDate=start, endDate=end)

        labels = [b["label"] for b in result]
        self.assertEqual(len(labels), 23)
        self.assertNotIn("2026-03-29 02:00", labels)
        self.assertEqual(labels[:4],
                         ["2026-03-29 00:00", "2026-03-29 01:00",
                          "2026-03-29 03:00", "2026-03-29 04:00"])
        self.assertEqual(sum(b["plays"] for b in result), 2)

    def test_fall_back_day_has_24_hour_buckets_and_merges_the_doubled_hour(self):
        """2026-10-25: Europe/Berlin clocks fall back 03:00 -> 02:00, so local
        02:00-03:00 happens twice (fold=0, the earlier/CEST instant; fold=1,
        the later/CET one). Both must count in ONE "02:00" bucket - nothing
        lost, same as the day already reads today - not spill into a 25th
        bucket the rest of the chart's "24 hours" assumption doesn't expect."""
        start = datetime.datetime(2026, 10, 25, 0, 0, tzinfo=_BERLIN)
        end = datetime.datetime(2026, 10, 26, 0, 0, tzinfo=_BERLIN)
        earlyInstant = datetime.datetime(2026, 10, 25, 2, 30, fold=0, tzinfo=_BERLIN).timestamp()
        lateInstant = datetime.datetime(2026, 10, 25, 2, 30, fold=1, tzinfo=_BERLIN).timestamp()
        self.assertNotEqual(earlyInstant, lateInstant, "the two folds must be distinct real instants")

        result = buildTimeSeries([_row(earlyInstant, plays=1), _row(lateInstant, plays=1)],
                                 _BERLIN, "hour", startDate=start, endDate=end)

        labels = [b["label"] for b in result]
        self.assertEqual(len(labels), 24)
        self.assertEqual(labels, [f"2026-10-25 {h:02d}:00" for h in range(24)])
        twoAmBucket = result[labels.index("2026-10-25 02:00")]
        self.assertEqual(twoAmBucket["plays"], 2, "both real hours must land in the one bucket")

    def test_quarter_hour_transition_keeps_the_partial_hour_and_its_plays(self):
        # 02:45 jumps to 03:45. Both 02 and 03 therefore exist.
        zone = ZoneInfo("Pacific/Chatham")
        start = datetime.datetime(2026, 9, 27, tzinfo=zone)
        end = start + datetime.timedelta(days=1)
        play = datetime.datetime(2026, 9, 26, 14, tzinfo=_UTC)
        self.assertEqual(play.astimezone(zone).strftime("%H:%M"), "03:45")
        result = buildTimeSeries([_row(play.timestamp(), plays=3)], zone, "hour", start, end)
        self.assertEqual([b["label"] for b in result],
                         [f"2026-09-27 {h:02d}:00" for h in range(24)])
        self.assertEqual(result[3]["plays"], 3)

    def test_half_hour_jump_does_not_drop_the_last_play_in_an_unbounded_chart(self):
        zone = ZoneInfo("Australia/Lord_Howe")
        first = datetime.datetime(2026, 10, 4, 1, 45, tzinfo=zone)
        last = datetime.datetime(2026, 10, 4, 3, 0, tzinfo=zone)
        result = buildTimeSeries([_row(first.timestamp()), _row(last.timestamp())], zone, "hour")
        self.assertEqual([(b["label"], b["plays"]) for b in result],
                         [("2026-10-04 01:00", 1), ("2026-10-04 02:00", 0), ("2026-10-04 03:00", 1)])

    def test_both_local_hours_survive_a_short_interval_that_crosses_a_fold(self):
        # In Chatham's autumn change, 03:45 winds back to 02:45.
        zone = ZoneInfo("Pacific/Chatham")
        a = datetime.datetime(2026, 4, 4, 13, 45, tzinfo=_UTC)
        b = datetime.datetime(2026, 4, 4, 14, 0, tzinfo=_UTC)
        self.assertEqual([x.astimezone(zone).strftime("%H:%M") for x in (a, b)], ["03:30", "02:45"])
        result = buildTimeSeries([_row(a.timestamp(), plays=2), _row(b.timestamp(), plays=3)],
                                 zone, "hour")
        self.assertEqual([(bar["label"], bar["plays"]) for bar in result],
                         [("2026-04-05 02:00", 3), ("2026-04-05 03:00", 2)])

    def test_the_day_groupby_is_untouched_by_the_dst_walk_fix(self):
        """Control: "day" buckets by calendar date (dateToString/startOfDay),
        a code path this fix does not touch - must keep emitting exactly one
        label per calendar day straddling the spring-forward transition."""
        start = datetime.datetime(2026, 3, 28, 0, 0, tzinfo=_BERLIN)
        end = datetime.datetime(2026, 3, 31, 0, 0, tzinfo=_BERLIN)
        ts = datetime.datetime(2026, 3, 29, 1, 30, tzinfo=_BERLIN).timestamp()

        result = buildTimeSeries([_row(ts, plays=1)], _BERLIN, "day",
                                 startDate=start, endDate=end)

        self.assertEqual([b["label"] for b in result],
                         ["2026-03-28", "2026-03-29", "2026-03-30"])

    def test_the_week_groupby_is_untouched_by_the_dst_walk_fix(self):
        """Control: 2026-03-29 is a Sunday, the last day of the week of
        2026-03-23 (Monday) - the fold-back week's Monday label must still
        come out unaffected by the transition inside it."""
        ts = datetime.datetime(2026, 3, 29, 1, 30, tzinfo=_BERLIN).timestamp()

        result = buildTimeSeries([_row(ts, plays=1)], _BERLIN, "week")

        self.assertEqual([b["label"] for b in result], ["2026-03-23"])

    def test_the_month_groupby_is_untouched_by_the_dst_walk_fix(self):
        """Control: a play on the spring-forward day and one the following
        month must still produce exactly the two calendar-month buckets."""
        ts1 = datetime.datetime(2026, 3, 29, 1, 30, tzinfo=_BERLIN).timestamp()
        ts2 = datetime.datetime(2026, 4, 5, 12, 0, tzinfo=_BERLIN).timestamp()

        result = buildTimeSeries([_row(ts1, plays=1), _row(ts2, plays=1)], _BERLIN, "month")

        self.assertEqual([b["label"] for b in result], ["2026-03", "2026-04"])


class TestTimeSeriesMinBucketDaysTable(unittest.TestCase):
    """The clamp's sizing table - every groupBy buildTimeSeries branches on
    must have an entry, or the clamp computation KeyErrors instead of
    degrading gracefully."""

    def test_every_groupby_branch_has_an_entry(self):
        for groupBy in ("hour", "day", "week", "month"):
            self.assertIn(groupBy, TIME_SERIES_MIN_BUCKET_DAYS)
