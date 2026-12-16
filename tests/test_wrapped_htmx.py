"""The /wrapped page's htmx contract (routes/wrapped.py, templates/wrapped.html,
templates/_wrapped_results.html, static/js/wrapped.js).

Modelled on tests/test_history_htmx.py, which pins the seam every migrated page
copies:

- the second request is marked by the ``HX-Request`` header, where it used to be
  ``?ajax=true``, and it is answered with an HTML FRAGMENT rather than the
  ``{"topSongsHtml": ..., "timeSeries": ...}`` envelope. htmx swaps response
  bodies, so an envelope would land in the page verbatim.
- a logged-out swap gets ``HX-Redirect``, not a 302 the swap would inline.
- the URL updates via ``hx-replace-url``, never ``hx-push-url``.

Two things are specific to this page and have no counterpart on /history:

- /wrapped renders its data on the FIRST GET (it is not a two-phase shell), and
  the regions a filter change touches are not contiguous - the hero title and
  the year badges sit above the filter form, the export button inside it, the
  share panel inside the modal. Those ride along as out-of-band swaps, so one
  response still updates all of them. TestOutOfBandRegions is that contract.
- the page has a PUBLIC twin at /shared/<token> rendered through
  layout_public.html, which is not behind @requiresUser. An expired or revoked
  share token is a 404, not a session problem, and must NOT acquire an
  HX-Redirect to /login - see TestSharedWrappedHtmx.

The logged-out contract for this page is NOT here. HX-Redirect instead of a
302, an empty body, and the filters preserved through the login round-trip
are one app-wide rule with one implementation (app.py's
unauthenticatedResponse), so it is asserted once, parametrized over every
htmx page, in tests/test_ajax_unauthenticated.py. Eight copies of it lived
here and in the sibling files, and only half checked all three things.
"""
import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from test_share_link_routes import (
    ShareLinkRoutesTestCase, PublicSharedWrappedTestCase, _ts,
)
from conftest import wrappedCachedRow

#< what htmx puts on every request it makes
HX_HEADERS = {"HX-Request": "true"}

#< the container everything year-scoped is swapped into, and the ids of the
#  regions that ride along out of band because they sit outside it
RESULTS_ID = "wrappedResults"
OOB_IDS = ("wrappedHero", "wrappedYearBadges", "wrappedYearField", "exportWrappedBtn",
           "shareLinkPanelBody")

#< the keys the retired JSON envelope was read by (see the deleted
#  _buildWrappedAjaxResponse) - their absence is the point of the migration
RETIRED_ENVELOPE_KEYS = ("topSongsHtml", "topArtistsHtml", "topAlbumsHtml",
                         "discoveredSongsHtml", "topGenresHtml", "sharePanelHtml")


def _song(trackId, name):
    return {
        "id": trackId, "name": name, "url": "https://open.spotify.com/track/" + trackId,
        "imageId": "img1", "duration": 0, "explicit": False, "isrc": "",
        "discNumber": 1, "trackNumber": 1, "releaseDate": 0,
        "album": {"id": "alb1", "name": "Album", "url": "u", "imageId": "img1", "imageUrl": "",
                  "totalTracks": 1, "releaseDate": 0},
        "artists": [], "plays": 5, "totalTimeListened": 5000, "firstListenedAt": 0,
    }


class WrappedHtmxTestCase(ShareLinkRoutesTestCase):
    """A logged-in owner whose history reaches back to 2023, so every year
    badge from 2023 to the frozen 2026 is selectable."""

    def setUp(self):
        super().setUp()
        self.db = self._makeDb()
        self.db.getEntriesFromOld.return_value = [{"playedAt": _ts(2023), "timePlayed": 1}]
        self.client = self._loginAs("alice", "alice@example.com", db=self.db)

    def _page(self, query=""):
        return self.client.get("/wrapped" + query).get_data(as_text=True)

    def _fragment(self, query=""):
        return self.client.get("/wrapped" + query, headers=HX_HEADERS).get_data(as_text=True)


class TestFragmentBranch(WrappedHtmxTestCase):
    def test_an_hx_request_gets_html_not_json(self):
        resp = self.client.get("/wrapped", headers=HX_HEADERS)

        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.headers.get("Content-Type", ""))
        self.assertIsNone(resp.get_json(silent=True))

    def test_the_fragment_is_the_year_scoped_content_itself(self):
        self.db.repo.getCachedWrapped.return_value = wrappedCachedRow(topSongs=[_song("song1", "A Recorded Song")])

        body = self._fragment()

        self.assertIn("A Recorded Song", body)
        self.assertIn('class="track-summary-grid"', body)

    def test_streak_unit_is_grammatical_on_the_page_and_fragment(self):
        for streak, unit in ((0, "days"), (1, "day"), (2, "days")):
            self.db.repo.getCachedWrapped.return_value = wrappedCachedRow(longestStreak=streak)

            for render in (self._page, self._fragment):
                with self.subTest(streak=streak, render=render.__name__):
                    body = render()
                    self.assertIn(f'<p class="summary-value">{streak} {unit}</p>', body)

    def test_the_fragment_carries_the_chart_canvas(self):
        """It is swapped in as one unit with the lists - the canvas is a new
        element every time, which is why the re-render is an afterSettle
        listener in static/js/wrapped.js rather than anything htmx owns."""
        body = self._fragment()

        self.assertIn('id="timeSeriesChart"', body)

    def test_the_fragment_carries_the_time_series_for_the_redraw(self):
        """The chart data used to arrive as a JSON key; it now rides in the
        same data island the full render uses, which the afterSettle listener
        re-parses."""
        body = self._fragment()

        self.assertIn('id="wrapped-bootstrap"', body)

    def test_the_fragment_is_not_a_whole_document(self):
        """htmx puts this response INSIDE #wrappedResults. A full page here
        would nest a second <html>/<body> and the site chrome inside it."""
        body = self._fragment()

        self.assertNotIn("<html", body.lower())
        self.assertNotIn("<body", body.lower())

    def test_the_old_json_envelope_is_gone(self):
        """The keys the previous fetch() layer read. Their absence is the
        point: htmx would swap the literal JSON into the page."""
        body = self._fragment()

        for key in RETIRED_ENVELOPE_KEYS:
            with self.subTest(key=key):
                self.assertNotIn(key, body)

    def test_ajax_true_alone_no_longer_triggers_the_fragment(self):
        """?ajax=true was the old marker. Without HX-Request it is just an
        unknown query param, and the page renders in full."""
        resp = self.client.get("/wrapped?ajax=true")

        self.assertIsNone(resp.get_json(silent=True))
        self.assertIn('id="%s"' % RESULTS_ID, resp.get_data(as_text=True))

    def test_the_fragment_honours_the_requested_year(self):
        self.db.repo.getCachedWrapped.return_value = wrappedCachedRow(topSongs=[_song("song1", "A Recorded Song")])

        body = self._fragment("?year=2024")

        self.assertIn("2024", body)
        self.db.repo.getCachedWrapped.assert_called_with(self.db.user, 2024)


class TestStatsFilterPressedState(WrappedHtmxTestCase):
    """The category pills are toggle buttons whose state used to be a class
    alone - a screen reader heard seven identical buttons. The fragment now
    renders aria-pressed on every pill, true on exactly the one showing
    (2026-09-02 review, UI-03; wrapped.js keeps it in step on click)."""

    def test_every_pill_carries_aria_pressed_and_all_stats_is_the_one_pressed(self):
        import bs4

        pills = bs4.BeautifulSoup(self._fragment(), "html.parser").select(".stats-filter-button")

        self.assertTrue(pills)
        self.assertTrue(all(pill.has_attr("aria-pressed") for pill in pills))
        self.assertEqual([pill["data-filter"] for pill in pills if pill["aria-pressed"] == "true"], ["all"])


class TestShell(WrappedHtmxTestCase):
    def test_the_page_serves_htmx_from_this_origin(self):
        """config.py's Content-Security-Policy allows script-src 'self' only,
        so a CDN tag would be blocked and every filter change would silently
        do nothing. See NOTICE for the pinned version."""
        self.assertIn("js/vendor/htmx.min.js", self._page())

    def test_the_page_wires_the_swap_target(self):
        body = self._page()

        self.assertIn('hx-target="#%s"' % RESULTS_ID, body)
        self.assertIn('hx-swap="innerHTML"', body)

    def test_filter_changes_replace_the_url_and_never_push_it(self):
        """The invariant the hand-written replaceState in wrapped.js existed
        for: an in-page filter change must not stack a history entry, so Back
        leaves the page instead of stepping through every year that was
        looked at."""
        body = self._page()

        self.assertIn('hx-replace-url="true"', body)
        self.assertNotIn("hx-push-url", body)

    def test_a_superseded_request_is_aborted(self):
        """hx-sync ...:replace is what activeWrappedLoad's AbortController
        bookkeeping did by hand - without it, a slow year switch can land on
        top of a newer one."""
        body = self._page()

        self.assertIn("hx-sync=", body)
        self.assertIn(":replace", body)

    def test_every_swap_dims_the_content_while_it_loads(self):
        """setWrappedFade's replacement. The indicator has to name the
        container on BOTH request sources - the filter form and the year
        badges - or a badge click would mark the badge itself busy and the
        page would sit there looking settled while the next year loaded."""
        body = self._page()

        self.assertEqual(body.count('hx-indicator="#%s"' % RESULTS_ID), 2)
        self.assertIn('class="htmx-fade-target"', body)

    def test_the_year_badges_are_boosted_rather_than_hand_intercepted(self):
        """The badges are links with the whole filter state in their href, so
        hx-boost covers them - that is the delegated click listener that used
        to preventDefault, re-read the three selects and rebuild the URL."""
        body = self._page()

        self.assertIn('hx-boost="true"', body)

    def test_a_year_badge_carries_the_filters_currently_in_effect(self):
        """The boosted href IS the request, and hx-replace-url writes it to
        the address bar - so switching year while sorted by name has to keep
        the sort, the way the old handler's re-read of the selects did."""
        body = self._page("?sortBy=name&limit=25")

        self.assertIn("sortBy=name", body)
        self.assertIn("limit=25", body)

    def test_a_badge_href_leaves_out_an_unset_trend_bucket(self):
        """Auto is the empty value. url_for would spell it `groupBy=`, and a
        boosted click would then replace the address bar with that - the
        hand-written builder dropped it, so the shared link stayed clean."""
        body = self._page()

        self.assertNotIn("groupBy=&", body)
        #< the same param sitting last in a href, i.e. `...&groupBy="`. The
        #  select's own `name="groupBy"` and `for="groupBy"` do not match.
        self.assertNotIn('groupBy="', body)

    def test_the_page_still_renders_its_data_on_the_first_get(self):
        """/wrapped is NOT a two-phase shell like /history - a plain GET is
        the whole recap. Nothing here may turn it into a placeholder."""
        self.db.repo.getCachedWrapped.return_value = wrappedCachedRow(topSongs=[_song("song1", "A Recorded Song")])

        body = self._page()

        self.assertIn("A Recorded Song", body)
        self.assertNotIn('hx-trigger="load"', body)


class TestOutOfBandRegions(WrappedHtmxTestCase):
    """The regions a year switch has to update that do not sit inside the swap
    container: the hero title above the filter form, the year badges above it,
    the form's own hidden year field, the export button's dataset inside it,
    and the share modal's panel beside it. Each was a
    document.querySelector(...).innerHTML = ... line in wrapped.js."""

    def test_the_fragment_marks_every_outside_region_out_of_band(self):
        body = self._fragment()

        for elementId in OOB_IDS:
            with self.subTest(elementId=elementId):
                self.assertIn('id="%s"' % elementId, body)
        self.assertEqual(body.count("hx-swap-oob"), len(OOB_IDS))

    def test_the_full_render_carries_no_out_of_band_markers(self):
        """The same partials render both ways. An hx-swap-oob left on the page
        itself would make htmx try to swap the element into itself on the next
        response that happened to contain it."""
        self.assertNotIn("hx-swap-oob", self._page())

    def test_the_hero_follows_the_year(self):
        body = self._fragment("?year=2024")

        hero = body[body.index('id="wrappedHero"'):]
        self.assertIn("2024 Year in Review", hero[:hero.index("</section>")])

    def test_the_year_badges_come_back_with_the_new_one_active(self):
        """The old handler moved the `active` class by hand; the server knows
        which year it just rendered, so the swapped-in nav carries it."""
        body = self._fragment("?year=2024")

        self.assertIn('wrapped-year-badge active"', body)
        badges = body[body.index('id="wrappedYearBadges"'):]
        active = badges[badges.index('wrapped-year-badge active"'):]
        self.assertIn(">2024<", active[:active.index("</a>") + len("</a>")])

    def test_the_year_badges_mark_the_current_year_with_aria_current(self):
        """The active badge was colour alone inside a <nav aria-label="Select
        year"> (2026-09-02 review, UI-04); the topbar and profile sub-nav
        already say aria-current, and now so does this picker."""
        import bs4

        body = self._fragment("?year=2024")
        current = bs4.BeautifulSoup(body, "html.parser").select("#wrappedYearBadges a[aria-current]")

        self.assertEqual([badge.get_text(strip=True) for badge in current], ["2024"])

    def test_every_year_badge_carries_an_id_derived_from_its_year(self):
        """htmx restores keyboard focus after a swap by matching the focused
        element up again BY ID, and that is the only mechanism covering this
        nav: it rides along out of band, while HtmxFilters' focus-restore pair
        only looks inside evt.detail.target - which for a badge click is
        #wrappedResults. Without ids, switching year with the keyboard dropped
        focus to <body> every time. _compare_user_badges.html already does this
        and says why; these are the same control.

        Keyed on the YEAR rather than the loop index so the id survives a year
        entering or leaving availableYears between two renders."""
        import bs4

        badges = bs4.BeautifulSoup(self._fragment("?year=2024"), "html.parser")             .select("#wrappedYearBadges a")

        self.assertTrue(badges, "the picker must render at least one badge")
        self.assertEqual([badge.get("id") for badge in badges],
                         ["wrappedYearBadge" + badge.get_text(strip=True) for badge in badges])

    def test_the_badge_ids_are_the_same_on_the_full_page(self):
        """The focused element has to be found by the id it ALREADY had, so the
        first render and the swapped-in copy must agree."""
        import bs4

        for body, label in ((self._page("?year=2024"), "page"),
                            (self._fragment("?year=2024"), "fragment")):
            with self.subTest(render=label):
                badges = bs4.BeautifulSoup(body, "html.parser").select("#wrappedYearBadges a")
                self.assertIn("wrappedYearBadge2024", [badge.get("id") for badge in badges])

    def test_the_forms_hidden_year_field_follows_the_year(self):
        """A later change to Items per category serializes the form, so a
        stale year field would silently ask for the year the user just left
        (the `hiddenYear.value = year` line in the old loader)."""
        body = self._fragment("?year=2024")

        field = body[body.index('id="wrappedYearField"'):]
        self.assertIn('value="2024"', field[:field.index(">")])

    def test_the_export_buttons_dataset_follows_the_year(self):
        """The PNG is drawn entirely from these data-* attributes, so an
        un-updated button exports the previous year's card under the new
        year's heading."""
        body = self._fragment("?year=2024")

        button = body[body.index('id="exportWrappedBtn"'):]
        self.assertIn('data-year="2024"', button[:button.index(">")])

    def test_the_share_panel_is_rebuilt_for_the_new_year(self):
        """Regression the old sharePanelHtml key existed for: the modal's
        create-form action URL, its revoke form's hidden year and which link
        counts as "current" are all year-scoped."""
        token = self.dash.repo.createShareLink(
            "alice", self.dash.repo.SHARE_LINK_KIND_WRAPPED, 2025, None)

        body = self._fragment("?year=2025")

        panel = body[body.index('id="shareLinkPanelBody"'):]
        self.assertIn("/shared/%s" % token, panel)
        self.assertIn("Revoke", panel)

    def test_no_share_panel_when_the_admin_has_disabled_share_links(self):
        """Matching the full render, which hides the whole modal - an
        out-of-band swap for an element that is not on the page is an
        htmx:oobErrorNoTarget, not a no-op."""
        self.dash.repo.setShareLinksEnabled(False)

        body = self._fragment()

        self.assertNotIn('id="shareLinkPanelBody"', body)


class TestShareLinkRowStructure(WrappedHtmxTestCase):
    """The current/all-years list (_share_link_panel.html:10-25) and the
    other-years list (:40-57) used to hand-duplicate their row markup
    (2026-09-02 review, WP-6). Both now go through one shareLinkRow macro;
    this pins that a link in either list still renders the same row - one
    revoke form (the class wrapped.js's confirm() gating keys off) and one
    Copy button, each carrying that link's own id/token."""

    def test_a_current_year_link_and_an_other_year_link_render_the_same_row(self):
        currentToken = self.dash.repo.createShareLink(
            "alice", self.dash.repo.SHARE_LINK_KIND_WRAPPED, 2026, None)
        otherToken = self.dash.repo.createShareLink(
            "alice", self.dash.repo.SHARE_LINK_KIND_WRAPPED, 2024, None)
        currentId = self.dash.repo.getShareLink(currentToken)["id"]
        otherId = self.dash.repo.getShareLink(otherToken)["id"]

        body = self._page("?year=2026")

        self.assertEqual(body.count('class="share-link-revoke-form"'), 2)
        self.assertEqual(body.count('onclick="copyShareLink(this)"'), 2)
        self.assertEqual(body.count(f'action="/profile/share-links/{currentId}"'), 1)
        self.assertEqual(body.count(f'action="/profile/share-links/{otherId}"'), 1)
        self.assertRegex(body, rf'data-url="https?://[^"]*/shared/{currentToken}"')
        self.assertRegex(body, rf'data-url="https?://[^"]*/shared/{otherToken}"')


class TestGenreCardIsNotRecomputedPerFilterChange(WrappedHtmxTestCase):
    """Same-year presentation filters preserve the genre card's last rendering.

    Library coverage and settings can change while that card is on screen.
    The accepted cost/freshness tradeoff skips its two aggregations on filter
    changes and recomputes on reload or year navigation. The card is never read
    from user_wrapped, and a full render must never emit a hollow preserve stub.
    """

    #< what the form sends, and only the form: see wrapped.html's hx-headers
    FILTER_CHANGE = dict(HX_HEADERS, **{"X-Wrapped-Filter-Change": "1"})

    def test_a_filter_change_runs_no_genre_queries(self):
        self.db.getGenreCoverage.reset_mock()
        self.db.getGenreDistribution.reset_mock()

        self.client.get("/wrapped?groupBy=week&sortBy=name", headers=self.FILTER_CHANGE)

        self.db.getGenreCoverage.assert_not_called()
        self.db.getGenreDistribution.assert_not_called()

    def test_a_filter_change_preserves_the_card_already_on_the_page(self):
        """An innerHTML swap would otherwise delete it - skipping the queries
        without this would blank the card instead of leaving it alone."""
        body = self._fragmentFilterChange("?groupBy=week")

        self.assertIn('id="wrappedGenresCard"', body)
        self.assertIn("hx-preserve", body)

    def test_a_year_change_does_run_them_and_sends_real_content(self):
        """The one thing that CAN move the card. A year badge is a boosted link
        outside the form, so it carries no filter-change marker."""
        self.db.getGenreCoverage.reset_mock()

        body = self._fragment("?year=2024")

        self.db.getGenreCoverage.assert_called()
        self.assertIn('id="wrappedGenresCard"', body)
        self.assertNotIn("hx-preserve", body)

    def test_a_full_page_render_always_computes_them(self):
        """No card is on the page yet, so there is nothing to preserve - and a
        stub here would render the recap with a permanently empty genre card."""
        self.db.getGenreCoverage.reset_mock()

        body = self._page()

        self.db.getGenreCoverage.assert_called()
        self.assertNotIn("hx-preserve", body)

    def test_the_marker_alone_does_not_strip_the_card_from_a_full_render(self):
        """The header is only meaningful for a swap. A plain GET carrying it
        (a crafted request, a proxy replaying headers) must still render a whole
        usable page rather than one with a hollow card."""
        body = self.client.get("/wrapped", headers={"X-Wrapped-Filter-Change": "1"}).get_data(as_text=True)

        self.assertNotIn("hx-preserve", body)
        self.db.getGenreCoverage.assert_called()

    def test_the_form_still_cannot_change_the_year(self):
        """The whole inference rests on this. The form carries the year only as
        the hidden field that gets rewritten out of band; if a visible year
        control is ever added to it, a filter change COULD move the year and
        preserving the card would show the wrong year's genres."""
        page = self._page()
        #< from the filter form's own id, not from the first </form> on the page
        #  - layout.html's logout form closes long before this one opens
        start = page.index('id="wrappedFilters"')
        form = page[start:page.index("</form>", start)]

        self.assertIn('type="hidden" name="year"', form)
        #< the only year input in the form is that hidden one
        self.assertEqual(form.count('name="year"'), 1)
        self.assertNotIn("<select id=\"year\"", form)

    def _fragmentFilterChange(self, query=""):
        return self.client.get("/wrapped" + query,
                               headers=self.FILTER_CHANGE).get_data(as_text=True)


class TestSharedWrappedHtmx(PublicSharedWrappedTestCase):
    """The public twin. It renders through layout_public.html, which this
    migration must not edit - so the htmx tag has to come from wrapped.html's
    own content block, and both layouts have to keep loading ajax-status.js
    (the public one shipped without it once, which silently swallowed every
    error the page tried to report)."""

    def _sharedFragment(self, token, query="", db=None):
        client = self.dash.app.test_client()
        with patch.object(self.dash, '_getReadOnlyUserDb', return_value=db or self._makeDb()):
            return client.get("/shared/%s%s" % (token, query), headers=HX_HEADERS)

    def test_the_public_page_serves_htmx_from_this_origin(self):
        """layout_public.html is off limits, so the tag rides in the page's own
        block - which is also what keeps the two layouts in step."""
        token = self._createLink()

        body = self._getShared(token).get_data(as_text=True)

        self.assertIn("js/vendor/htmx.min.js", body)

    def test_the_public_page_still_loads_ajax_status(self):
        """It is a hard dependency of the failure banner the swap error
        handler renders, not an optional nicety."""
        token = self._createLink()

        body = self._getShared(token).get_data(as_text=True)

        self.assertIn("js/ajax-status.js", body)

    def test_an_hx_request_gets_the_fragment(self):
        token = self._createLink()

        resp = self._sharedFragment(token)

        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(resp.get_json(silent=True))
        self.assertNotIn("<html", resp.get_data(as_text=True).lower())

    def test_the_public_fragment_never_carries_a_share_panel(self):
        """Safety regression: an anonymous visitor must never receive
        share-panel data (create-link forms, existing tokens) for the owner's
        account, on any path."""
        token = self._createLink()

        body = self._sharedFragment(token).get_data(as_text=True)

        self.assertNotIn("shareLinkPanelBody", body)
        self.assertNotIn("Share this Wrapped", body)

    def test_the_public_fragment_has_no_export_button_either(self):
        token = self._createLink()

        body = self._sharedFragment(token).get_data(as_text=True)

        self.assertNotIn("exportWrappedBtn", body)

    def test_the_public_fragment_keeps_the_token_keyed_image_route(self):
        """An anonymous viewer can't authorize against /img/<owner>/..., so a
        swapped-in card falling back to it shows placeholder artwork."""
        token = self._createLink()
        db = self._makeDb()
        db.repo.getCachedWrapped.return_value = wrappedCachedRow(topSongs=[_song("song1", "Song")])

        body = self._sharedFragment(token, db=db).get_data(as_text=True)

        self.assertIn('src="/shared/%s/img/tracks/img1.jpeg"' % token, body)
        self.assertNotIn('src="/img/alice/', body)

    def test_a_single_year_link_sends_no_year_badge_swap(self):
        """Its badges are never rendered, so an out-of-band nav in the
        response would have nothing to swap into (htmx:oobErrorNoTarget)."""
        token = self._createLink(year=2026)

        body = self._sharedFragment(token).get_data(as_text=True)

        self.assertNotIn("wrappedYearBadges", body)

    def test_a_multi_year_link_does_send_one(self):
        token = self._createLink(year=None)
        db = self._makeDb()
        db.getEntriesFromOld.return_value = [{"playedAt": _ts(2023), "timePlayed": 1}]

        body = self._sharedFragment(token, db=db).get_data(as_text=True)

        self.assertIn('id="wrappedYearBadges"', body)
        self.assertIn("hx-swap-oob", body)

    def test_a_revoked_token_still_404s_for_an_htmx_request(self):
        """This route is NOT behind @requiresUser: a dead share token is a
        missing page, not an expired session. Answering it with the shared
        HX-Redirect would send an anonymous visitor to a login screen for an
        account that is not theirs."""
        token = self._createLink()
        self.dash.repo.revokeShareLink(self.dash.repo.getShareLink(token)["id"], "alice")

        resp = self._sharedFragment(token)

        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("HX-Redirect", resp.headers)

    def test_an_unknown_token_404s_for_an_htmx_request_too(self):
        resp = self._sharedFragment("does-not-exist")

        self.assertEqual(resp.status_code, 404)
        self.assertNotIn("HX-Redirect", resp.headers)

    def test_a_plain_get_on_a_dead_token_is_unchanged(self):
        """Control for the two above: the non-htmx path keeps the same 404."""
        resp = self._getShared("does-not-exist")

        self.assertEqual(resp.status_code, 404)


if __name__ == "__main__":
    unittest.main()


class TestTheExportButtonIsNotASubmitButton(WrappedHtmxTestCase):
    """The Export Summary Card button lives INSIDE the #wrappedFilters form
    (it comes back out of band with every filter swap, so that is where it has
    to sit), and a <button> with no type attribute defaults to type=submit. Its
    click handler (wrapped.js) never preventDefaults, and htmx only intercepts
    the events named in hx-trigger - which is `change` here, not `submit` - so
    the browser followed every export click with a NATIVE GET of the form: a
    full reload that reset the stats filter, scrolled to the top and wrote the
    raw serialized query (empty groupBy= included) into the address bar.

    The 2026-09-02 review found it as the only untyped <button> inside a
    <form> on any rendered page. The second test keeps it that way for the one
    form that hosts non-submit buttons: inside #wrappedFilters, only the
    <noscript> Apply button may submit."""

    def _filterForm(self):
        body = self._page()
        start = body.index('id="wrappedFilters"')
        start = body.rindex("<form", 0, start)
        end = body.index("</form>", start)
        return body[start:end]

    def test_the_export_button_carries_type_button(self):
        form = self._filterForm()
        tagStart = form.index('id="exportWrappedBtn"')
        tag = form[form.rindex("<button", 0, tagStart):form.index(">", tagStart)]
        self.assertIn('type="button"', tag)

    def test_only_the_noscript_apply_button_may_submit_the_filter_form(self):
        form = self._filterForm()
        noscriptStart = form.index("<noscript>")
        noscriptEnd = form.index("</noscript>", noscriptStart)
        position = 0
        offenders = []
        while True:
            position = form.find("<button", position)
            if position < 0:
                break
            tag = form[position:form.index(">", position)]
            insideNoscript = noscriptStart < position < noscriptEnd
            if 'type="button"' not in tag and not insideNoscript:
                offenders.append(tag)
            position += len("<button")
        self.assertEqual(offenders, [])
