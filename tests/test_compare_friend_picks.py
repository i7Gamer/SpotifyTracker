# SPDX-FileCopyrightText: 2026 i7Gamer
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Real Compare requests over isolated play histories. No listener or network."""
from unittest.mock import patch

from bs4 import BeautifulSoup

from _app_factory import AppTestCase
from _compare_fragment import HX_HEADERS, fetchComparison
from conftest import normalizeTrackForTest


class TestCompareFriendPicks(AppTestCase):
    def setUp(self):
        self.dash = self._makeApp()
        self.repo = self.dash.repo
        self.dbs = {}
        for user in ("alice", "bob", "carol", "dave"):
            self.repo.upsertUser(user, f"{user}@example.com")
            if user != "dave":
                self.repo.setUserCookies(user, {"sp_dc": "test"})
            self.dbs[user] = self.dash._getReadOnlyUserDb(user)
        self.tick = 1700000000  # November 2023

    def _accept(self, other="bob"):
        self.repo.createShareRequest("alice", other)
        share = self.repo.getPendingIncomingShares(other)[0]["id"]
        self.repo.respondToShareRequest(share, other, accept=True)
        return share

    def _play(self, user, tid, *, artists=("Artist",), name=None, isrc="", count=1,
              ms=60000, skipped=False, old=False, url=None):
        self.repo.upsertTrack(normalizeTrackForTest({
            "id": tid, "name": name or tid, "duration": 240000, "isrc": isrc,
            "artists": [{"id": aid, "name": aid} for aid in artists],
            "url": f"https://open.spotify.com/track/{tid}" if url is None else url,
        }))
        for _ in range(count):
            self.tick += 1
            self.repo.insertPlay(user, tid, self.tick - (3 * 365 * 86400 if old else 0), ms, is_skip=int(skipped))
        self.repo.commit()

    def _picks(self, client, other="bob", query="interval="):
        resp, data = fetchComparison(client, f"/compare?with={other}&{query}")
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(data["friendPicksHtml"])
        return BeautifulSoup(data["friendPicksHtml"], "html.parser")

    def _titles(self, *args, **kwargs):
        picks = self._picks(*args, **kwargs)
        return [item.find(string=True, recursive=False).strip() for item in picks.select("li a, li strong")]

    def test_viewer_only_both_directions_and_blend_stays_shared(self):
        self._accept()
        self._play("alice", "Mine")
        self._play("bob", "Theirs")
        for user in ("alice", "bob"):
            self._play(user, "Together")
        alice = self._loginAs("alice")
        self.assertEqual(self._titles(alice), ["Theirs"])
        blend = alice.get("/compare/blend?with=bob&interval=")
        self.assertEqual(blend.status_code, 200)
        self.assertIn(b"Together", blend.data)
        self.assertNotIn(b"Theirs", blend.data)
        self.assertNotIn(b"Mine", blend.data)
        self.assertEqual(self._titles(self._loginAs("bob"), other="alice"), ["Mine"])

    def test_no_filler_when_neither_side_has_plays_or_there_is_no_match(self):
        self._accept()
        client = self._loginAs()
        self.assertIn("No new songs", self._picks(client).get_text())
        self._play("bob", "OnlyThem")
        self.assertEqual(self._titles(client), [])
        self._play("alice", "OnlyMe", artists=("NotShared",))
        self.assertEqual(self._titles(client), [])
        self._play("alice", "OnlyThem")
        self.assertEqual(self._titles(client), [])

    def test_history_is_all_time_even_when_friend_list_is_filtered(self):
        self._accept()
        self._play("alice", "Already", old=True)
        self._play("bob", "Already")
        self._play("bob", "Outside", old=True)
        self._play("bob", "New")
        client = self._loginAs()
        self.assertEqual(self._titles(client, query="interval=custom&startDate=2023-11-01&endDate=2023-11-30"), ["New"])
        self.assertEqual(self._titles(client), ["New", "Outside"])

    def test_merged_sibling_and_unmerged_isrc_are_not_new(self):
        self._accept()
        self._play("alice", "Sibling")
        self._play("bob", "Canonical")
        self.repo._conn().execute("UPDATE tracks SET canonical_id='Canonical' WHERE id='Sibling'")
        self._play("alice", "Single", isrc="USABC2300001")
        self._play("bob", "Deluxe", isrc="USABC2300001")
        self._play("bob", "Remix", isrc="USABC2300002")
        self.assertEqual(self._titles(self._loginAs()), ["Remix"])

    def _merge(self, sibling, canonical):
        self.repo._conn().execute("UPDATE tracks SET canonical_id=? WHERE id=?", (canonical, sibling))
        self.repo.commit()

    def test_played_sibling_without_isrc_excludes_unmerged_release_via_canonical(self):
        self._accept()
        self._play("alice", "Raw", old=True)
        self._play("alice", "Canonical", count=0, isrc="USABC2300006")
        self._merge("Raw", "Canonical")
        self._play("bob", "Other", isrc="USABC2300006")
        self._play("bob", "Unheard")
        self.assertEqual(self._titles(self._loginAs()), ["Unheard"])

    def test_visible_canonical_without_isrc_uses_siblings_code_for_exclusion_and_dedup(self):
        self._accept()
        self._play("alice", "KnownArtist")
        self._play("bob", "Canonical", count=0)
        self._play("bob", "Raw", count=3, isrc="USABC2300007")
        self._merge("Raw", "Canonical")
        self._play("bob", "Standalone", count=2, isrc="USABC2300007")
        self._play("bob", "Fresh")
        client = self._loginAs()
        self.assertEqual(self._titles(client), ["Canonical", "Fresh"])
        self._play("alice", "Already", isrc="USABC2300007")
        self.assertEqual(self._titles(client, query="interval=&scope=sortable"), ["Fresh"])

    def test_transitive_unplayed_bridges_never_become_suggestions_or_expose_other_plays(self):
        self._accept()
        self._play("alice", "KnownArtist")
        self._play("bob", "Lead", isrc="USABC2300008", count=4)
        self._play("bob", "Edition", isrc="USABC2300010", count=3)
        self._play("bob", "DistinctA", isrc="  ")
        self._play("bob", "DistinctB", isrc="  ")
        # Neither bridge has a play by either participant. Carol's history
        # must not disqualify a song or add a recommendation.
        for i in (8, 9):
            self._play("carol", f"C{i}", isrc=f"USABC23{i:05d}", count=0)
            self._play("carol", f"S{i}", isrc=f"USABC23{i+1:05d}", count=0)
            self._merge(f"S{i}", f"C{i}")
        self._play("carol", "Private", isrc="USABC2300009")
        self._play("alice", "Skipped", isrc="USABC2300010", skipped=True)
        client = self._loginAs()
        self.assertEqual(self._titles(client), ["Lead", "DistinctA", "DistinctB"])
        self._play("alice", "Played", isrc="USABC2300010")
        self.assertEqual(self._titles(client), ["DistinctA", "DistinctB"])

    def test_dedup_before_cap_stable_play_time_name_and_id_order(self):
        self._accept()
        self._play("alice", "Known")
        self._play("bob", "Edition", count=4, isrc="USABC2300003")
        self._play("bob", "Reissue", count=3, isrc="USABC2300003")
        self._play("bob", "Z", count=2, ms=90000)
        self._play("bob", "B", count=2, name="Tie")
        self._play("bob", "A", count=2, name="Tie")
        self._play("bob", "U", count=2)
        client = self._loginAs()
        for query in ("interval=", "interval=&scope=sortable&sortBy=name"):
            picks = self._picks(client, query=query)
            self.assertEqual([a["href"].split("/")[-1] for a in picks.select("li a")], ["Edition", "Z", "A"])

    def test_guest_credits_count_but_skips_placeholders_and_namesakes_do_not(self):
        self._accept()
        self._play("alice", "Known", artists=("Other", "Guest", "synth_unknown", "artist_unknown"))
        self._play("bob", "Collaboration", artists=("Lead", "Guest"))
        self._play("bob", "Skipped", artists=("Guest",), skipped=True)
        self._play("bob", "Placeholder", artists=("synth_unknown",))
        self._play("bob", "Unresolved", artists=("artist_unknown",))
        self._play("bob", "Namesake", artists=("AnotherGuest",))
        self.repo._conn().execute("UPDATE artists SET name='Guest' WHERE id='AnotherGuest'")
        self.repo.commit()
        self.assertEqual(self._titles(self._loginAs()), ["Collaboration"])

    def test_only_displayed_songs_across_both_scopes(self):
        self._accept()
        self._play("alice", "Known")
        self._play("bob", "BelowCut", ms=220000)
        for index in range(10):
            self._play("bob", f"Filler{index}", count=2, artists=("Unshared",))
        client = self._loginAs()
        self.assertEqual(self._titles(client), [])
        self.assertEqual(self._titles(client, query="interval=&limit=25"), ["BelowCut"])
        for scope in ("", "&scope=sortable"):
            self.assertEqual(self._titles(client, query="interval=&sortBy=totalTimeListened" + scope), ["BelowCut"])
        self.assertEqual(self._titles(client, query="interval=&scope=sortable&sortBy=plays"), [])

    def test_no_fake_links_and_no_extra_requests_for_suggestions(self):
        self._accept()
        self._play("alice", "Known")
        self._play("bob", "Gone", url="", name="<Unavailable>")
        self._play("bob", "Local", url="https://example.com/local")
        self._play("bob", "Available")
        client = self._loginAs()
        shell = client.get("/compare?with=bob&interval=")
        self.assertNotIn(b"Available", shell.data)
        picks = self._picks(client)
        self.assertIn("<Unavailable>", picks.get_text())
        self.assertIsNone(picks.select_one("unavailable"))
        self.assertEqual([a["href"] for a in picks.select("a")], ["https://open.spotify.com/track/Available"])
        self.assertIn("noreferrer", picks.a["rel"])
        self.assertTrue(all(img["src"].startswith("/img/alice/") for img in picks.select("img")))
        self.assertFalse(picks.select("form, button, [hx-get], [hx-post]"))

    def test_pending_cookie_less_disabled_and_anonymous_cannot_see_picks(self):
        self._accept("dave")
        self.repo.createShareRequest("alice", "bob")
        self._play("alice", "Known")
        self._play("bob", "PendingPrivate")
        self._play("dave", "NoCookiesPrivate")
        path = "/compare?with=bob&interval="
        anon = self.dash.app.test_client().get(path, headers=HX_HEADERS)
        self.assertNotIn(b"compareFriendPicks", anon.data)
        client = self._loginAs()
        with patch.object(self.dash, "_friendPicks") as build:
            for other in ("bob", "dave", "carol"):
                resp = client.get(f"/compare?with={other}&interval=", headers=HX_HEADERS)
                self.assertEqual(resp.status_code, 204)
                self.assertEqual(resp.headers["HX-Redirect"], "/compare")
                self.assertFalse(resp.data)
            self._accept("carol")
            self.repo.setDataSharingEnabled(False)
            self.assertEqual(client.get("/compare?with=carol&interval=", headers=HX_HEADERS).status_code, 404)
            build.assert_not_called()

    def test_revocation_and_untrusted_with_never_return_the_private_picks(self):
        bob = self._accept()
        carol = self._accept("carol")
        self._play("alice", "Known")
        self._play("bob", "BobPrivate")
        self._play("carol", "CarolPrivate")
        client = self._loginAs()
        self.assertEqual(self._titles(client), ["BobPrivate"])
        self.repo.revokeShare(bob, "bob")
        for scope in ("", "&scope=sortable"):
            resp = client.get("/compare?with=bob&interval=" + scope, headers=HX_HEADERS)
            self.assertNotIn(b"BobPrivate", resp.data)
            self.assertIn(b"CarolPrivate", resp.data)
        self.repo.revokeShare(carol, "alice")
        resp = client.get("/compare?with=carol&interval=&scope=sortable", headers=HX_HEADERS)
        self.assertEqual(resp.status_code, 204)
        self.assertEqual(resp.headers["HX-Redirect"], "/compare")
        self.assertFalse(resp.data)

    def test_new_history_is_reflected_without_reloading_and_isrc_queries_are_batched(self):
        self._accept()
        self._play("alice", "Known")
        self._play("bob", "SongA", isrc="USABC2300004")
        self._play("bob", "SongB", isrc="USABC2300005")
        client = self._loginAs()
        viewerRepo = self.dbs["alice"].repo
        with patch.object(viewerRepo, "getRecordingEvidence", wraps=viewerRepo.getRecordingEvidence) as lookup:
            self.assertEqual(self._titles(client), ["SongA", "SongB"])
            lookup.assert_called_once_with("alice", ["SongA", "SongB"])
        self._play("alice", "OtherEdition", isrc="USABC2300004")
        self.assertEqual(self._titles(client, query="interval=&scope=sortable"), ["SongB"])

    def test_full_size_list_uses_one_identity_query_and_no_unrelated_rows(self):
        self._accept()
        self._play("alice", "ArtistMatch")
        for i in range(102):
            self._play("bob", f"Title{i:03d}", isrc=f"USABC24{i:05d}")
        self._play("carol", "Unrelated")
        self._play("carol", "UnrelatedSibling")
        self._merge("UnrelatedSibling", "Unrelated")
        client = self._loginAs()
        viewerRepo = self.dbs["alice"].repo
        with patch.object(viewerRepo, "getRecordingEvidence", wraps=viewerRepo.getRecordingEvidence) as lookup:
            self.assertEqual(self._titles(client, query="interval=&limit=100"), ["Title000", "Title001", "Title002"])
            lookup.assert_called_once_with("alice", [f"Title{i:03d}" for i in range(100)])
        conn = viewerRepo._conn()
        queries = []
        conn.set_trace_callback(queries.append)
        try:
            evidence = viewerRepo.getRecordingEvidence("alice", ["Title000", "Title001"])
            self.assertEqual(viewerRepo.getRecordingEvidence("alice", []), [])
        finally:
            conn.set_trace_callback(None)
        self.assertEqual(len(queries), 1)
        self.assertEqual({row["id"] for row in evidence}, {"Title000", "Title001"})

    def test_canonical_releases_in_friend_history_count_once_and_skips_do_not_create_affinity(self):
        self._accept()
        self._play("bob", "Original")
        self._play("bob", "Remastered")
        self.repo._conn().execute("UPDATE tracks SET canonical_id='Original' WHERE id='Remastered'")
        self._play("alice", "Skip", skipped=True)
        client = self._loginAs()
        self.assertEqual(self._titles(client), [])
        self._play("alice", "Played")
        self.assertEqual(self._titles(client), ["Original"])
