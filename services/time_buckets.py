# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Local-timezone bucketing for the trend/heatmap/time-series charts.

Pure layout logic (no DB, no Flask) so it unit-tests against plain lists of
pre-aggregated bucket rows - mirroring services/listening_calendar.py, which
took the same shape for the streak calendar (Database.getListeningCalendar
gathers per-day counts and calls buildListeningCalendar; the pattern here is
identical). Database.database's getGenreTrends, getArtistTrend,
getHourOfDayHeatmap, getGenreHourOfDayHeatmap and getListeningTimeSeries each
reduce to one call into here, behind a same-named one-line delegation -
Database instances are still the caller everywhere else in the app, and the
test suite's `patch("Database.database.X")` sites need those names to keep
existing.

Every function here takes the caller's IANA tz explicitly rather than reading
it off a Database instance - the row->local-date mapping is a per-user
question (see Database.utils' own note on the same point), so a helper that
defaulted to the app-global timezone would re-base a play into the wrong
day/week for any user whose profile timezone differs from it."""
import datetime
import logging
import math

from Database.utils import convertToDatetime, dateToString, startOfDay, startOfMonth, startOfWeek

logger = logging.getLogger(__name__)

# Hard ceiling on buildTimeSeries' gap-fill: an unvalidated custom range used
# to emit one zero bucket per day across centuries (~740k dicts, seconds of
# CPU, a >100MB payload). The route layer's own guards (_resolveGroupBy's
# explicit-choice cap, the custom-range year bounds) keep every real request
# far below this; this is the query-layer backstop.
MAX_TIME_SERIES_BUCKETS = 12_000
# The fewest days one bucket of each groupBy can span, so
# `MAX_TIME_SERIES_BUCKETS * minBucketDays` bounds the clamp above in days
# regardless of which bucket size the caller asked for.
TIME_SERIES_MIN_BUCKET_DAYS = {"hour": 1 / 24, "day": 1, "week": 7, "month": 28}


def bucketKey(date: datetime.datetime, groupBy: str, tz) -> str:
    """The chart-bucket label for one already-local `date` - lexically
    sortable at every groupBy, so a sorted union of keys stays chronological
    (getGenreTrends and getArtistTrend both rely on that).

    `date` must already be in `tz`; startOfDay/startOfWeek/dateToString
    default to the app-global TZ, which would re-base the datetime onto the
    server's calendar and shift midnight-adjacent plays into the wrong
    day/week for any user whose profile timezone differs from it - so `tz`
    is threaded through explicitly rather than relied on as a default."""
    if groupBy == "week":
        return dateToString(startOfWeek(date, tz=tz), tz=tz)
    elif groupBy == "hour":
        return date.strftime("%Y-%m-%d %H:00")
    elif groupBy == "month":
        return date.strftime("%Y-%m")
    else:
        return dateToString(startOfDay(date, tz=tz), tz=tz)


def bucketRowsByKey(rows, tz, groupBy: str) -> list[tuple[str, dict]]:
    """[(bucketKey, row), ...] for every row, in the given order.

    Many rows share the same 15-minute `bucketStartTs` (one per genre/artist
    active in it), so the local-timezone conversion + bucket-key mapping is
    memoized per distinct bucketStartTs rather than recomputed per row - on a
    large library this collapsed ~77k getArtistTrend rows to ~21k
    conversions. Shared by getGenreTrends and getArtistTrend, which each do
    their own aggregation on top (a genre's per-bucket totals; an artist's
    plus its top-N/click-through pick), so this stops at the per-row mapping
    rather than folding in either one's aggregation."""
    cache: dict = {}
    result = []
    for row in rows:
        bucketStartTs = row["bucketStartTs"]
        key = cache.get(bucketStartTs)
        if key is None:
            key = bucketKey(convertToDatetime(bucketStartTs, tz=tz), groupBy, tz)
            cache[bucketStartTs] = key
        result.append((key, row))
    return result


def fillHeatmapGrid(rows, tz) -> list[list[dict]]:
    """7x24 grid (rows Monday=0..Sunday=6, columns hour-of-day 0-23) of total
    listening time and play count - the 'when do I listen' heatmap shared
    (byte-identical, before this extraction) by getHourOfDayHeatmap and
    getGenreHourOfDayHeatmap. `rows` are pre-aggregated 15-minute buckets
    (Repository.getBucketedPlayTotals / getGenreBucketedPlayTotals); each
    maps to one local weekday/hour cell."""
    grid = [[{"totalTimeListened": 0, "plays": 0} for _ in range(24)] for _ in range(7)]
    for row in rows:
        date = convertToDatetime(row["bucketStartTs"], tz=tz)
        cell = grid[date.weekday()][date.hour]
        cell["totalTimeListened"] += row["totalTimeListened"]
        cell["plays"] += row["plays"]
    return grid


def _hourLabels(start, end, tz):
    """Unique local hours that actually occur in the half-open interval."""
    utc = datetime.timezone.utc
    cursor, end = start.astimezone(utc), end.astimezone(utc)
    cap = datetime.timedelta(hours=MAX_TIME_SERIES_BUCKETS)
    if end - cursor > cap:
        logger.warning("Clamping hourly time series to the newest %d hours", MAX_TIME_SERIES_BUCKETS)
        cursor = end - cap

    labels = set()
    while cursor < end:
        local = cursor.astimezone(tz)
        labels.add(bucketKey(local, "hour", tz))
        remainder = datetime.timedelta(minutes=local.minute, seconds=local.second, microseconds=local.microsecond)
        following = min(end, cursor + (datetime.timedelta(hours=1) - remainder))
        offset = local.utcoffset()
        if following.astimezone(tz).utcoffset() != offset:
            # The offset changed before the next whole wall hour. Visit the
            # change itself: e.g. 02:44:59 -> 03:45 in the Chatham Islands.
            # IANA transitions are on whole UTC seconds; only these rare
            # steps need a search. At most one change occurs within an hour.
            low, high = math.floor(cursor.timestamp()), math.ceil(following.timestamp())
            while high - low > 1:
                middle = (low + high) // 2
                if datetime.datetime.fromtimestamp(middle, tz).utcoffset() == offset:
                    low = middle
                else:
                    high = middle
            following = min(following, datetime.datetime.fromtimestamp(high, utc))
        cursor = following
    # A backward jump can revisit a nonadjacent label. Combine both folds in
    # one bar and keep the chart in local-clock order.
    return sorted(labels)


def buildTimeSeries(rows, tz, groupBy: str = "day",
                     startDate: datetime.datetime | None = None,
                     endDate: datetime.datetime | None = None) -> list[dict]:
    """Total listening time and play count per day/week/hour/month,
    gap-filled with zero-value buckets so a bar chart shows a continuous
    timeline - getListeningTimeSeries' body, minus fetching `rows`
    (Repository.getBucketedPlayTotals, via Database.getPlayBuckets).

    `startDate`/`endDate` bound the gap-fill when both are given; otherwise
    it's bounded by the first/last row's bucket (rows are ordered by bucket
    start, so those bound the same chart buckets the raw plays would).
    Empty `rows` with no explicit range returns []."""
    buckets = {}
    for row in rows:
        date = convertToDatetime(row["bucketStartTs"], tz=tz)
        key = bucketKey(date, groupBy, tz)
        bucket = buckets.setdefault(key, {"label": key, "totalTimeListened": 0, "plays": 0, "skips": 0})
        bucket["totalTimeListened"] += row["totalTimeListened"]
        bucket["plays"] += row["plays"]
        bucket["skips"] += row.get("skips", 0)

    if startDate is not None and endDate is not None:
        rangeStart, rangeEnd = startDate, endDate
    elif rows:
        # rows are ordered by bucket start; the first/last bucket start in
        # local time bounds the same chart buckets the raw plays would.
        rangeStart = convertToDatetime(rows[0]["bucketStartTs"], tz=tz)
        last = convertToDatetime(rows[-1]["bucketStartTs"], tz=tz)
        # Adding in wall time would reset fold=1 to fold=0 during a repeat.
        rangeEnd = (last.astimezone(datetime.timezone.utc) if groupBy == "hour" else last) + datetime.timedelta(seconds=1)
    else:
        return []

    def gapFilled(key):
        return buckets.get(key, {"label": key, "totalTimeListened": 0, "plays": 0, "skips": 0})

    if groupBy == "hour":
        return [gapFilled(key) for key in _hourLabels(rangeStart, rangeEnd, tz)]

    # The aligner walks the same local calendar bucketKey labels by, so it
    # takes the caller's timezone too - otherwise the gap-filled timeline
    # emits server-local bucket labels a play bucket can never match.
    if groupBy == "week":
        align = lambda d: startOfWeek(d, tz=tz)
        advance = lambda d: d + datetime.timedelta(days=7)
        minBucketDays = TIME_SERIES_MIN_BUCKET_DAYS["week"]
    elif groupBy == "month":
        # A fixed timedelta step doesn't work here since months vary in
        # length - advance to the 1st of the next calendar month instead.
        align = lambda d: startOfMonth(d, tz=tz)
        advance = lambda d: d.replace(year=d.year + 1, month=1) if d.month == 12 else d.replace(month=d.month + 1)
        minBucketDays = TIME_SERIES_MIN_BUCKET_DAYS["month"]
    else:
        align = lambda d: startOfDay(d, tz=tz)
        advance = lambda d: d + datetime.timedelta(days=1)
        minBucketDays = TIME_SERIES_MIN_BUCKET_DAYS["day"]
    cursor = align(rangeStart)

    # Backstop bound on the gap-fill (see MAX_TIME_SERIES_BUCKETS): when the
    # requested range implies more buckets than the cap, the START is
    # clamped up - the newest buckets are what a chart is about - and
    # re-aligned onto the same bucket grid. The route layer's own guards
    # keep every real request far below this; only a caller passing
    # unvalidated dates straight in can trip it.
    try:
        earliestStart = rangeEnd - datetime.timedelta(days=MAX_TIME_SERIES_BUCKETS * minBucketDays)
    except OverflowError:
        earliestStart = None   #< rangeEnd within the cap of datetime.min - the range itself is small
    if earliestStart is not None and cursor < earliestStart:
        logger.warning(
            "Time-series range %s..%s implies more than %d %s buckets - clamping the range start",
            rangeStart, rangeEnd, MAX_TIME_SERIES_BUCKETS, groupBy,
        )
        cursor = align(earliestStart)

    result = []
    while cursor < rangeEnd:
        key = bucketKey(cursor, groupBy, tz)
        result.append(gapFilled(key))
        cursor = advance(cursor)
    return result
