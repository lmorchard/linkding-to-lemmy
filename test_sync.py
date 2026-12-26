"""Unit tests for linkding-to-lemmy."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import lemmy_api  # noqa: E402
import rss_source  # noqa: E402
import sync  # noqa: E402


SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>blog.lmorchard.com</title>
    <item>
      <title>New Post &amp; Stuff</title>
      <link>https://blog.lmorchard.com/2026/12/20/new-post/</link>
      <pubDate>Sun, 20 Dec 2026 18:00:00 +0000</pubDate>
      <description><![CDATA[<p>TL;DR: Built a <a href="https://example.com">thing</a>.</p>
<!--more-->
<p>Long body below the fold.</p>]]></description>
      <category>golang</category>
    </item>
    <item>
      <title>Old Post</title>
      <link>https://blog.lmorchard.com/2026/12/10/old-post/</link>
      <pubDate>Thu, 10 Dec 2026 12:00:00 +0000</pubDate>
      <description><![CDATA[<p>Old summary</p>]]></description>
    </item>
  </channel>
</rss>
"""


class FakeLemmyClient:
    def __init__(self, remote_urls=None, fail_auth=False):
        self.remote_urls = list(remote_urls or [])
        self.fail_auth = fail_auth
        self.created = []

    def resolve_community_id(self, name):
        return 2068273

    def recent_community_urls(self, community_id, limit=25):
        return list(self.remote_urls)

    def create_post(self, community_id, name, url, body=None, language_id=37):
        if self.fail_auth:
            raise lemmy_api.LemmyAuthError("bad jwt")
        idx = len(self.created) + 100
        self.created.append(
            {
                "community_id": community_id,
                "name": name,
                "url": url,
                "body": body,
                "language_id": language_id,
            }
        )
        return {
            "post_id": idx,
            "post_url": f"https://lemmy.world/post/{idx}",
            "ap_id": f"https://lemmy.world/post/{idx}",
        }


class TestHelpers(unittest.TestCase):
    def test_normalize_url(self):
        self.assertEqual(
            sync.normalize_url("HTTPS://Blog.lmorchard.com/2026/12/20/post/#comments"),
            "https://blog.lmorchard.com/2026/12/20/post",
        )
        self.assertEqual(
            sync.normalize_url("https://blog.lmorchard.com/2026/12/20/post"),
            sync.normalize_url("https://blog.lmorchard.com/2026/12/20/post/"),
        )

    def test_truncate_utf16_handles_emoji_and_long_titles(self):
        title = "A" * 250
        truncated = sync.clean_title(title)
        self.assertEqual(len(truncated), 200)
        self.assertTrue(truncated.endswith("..."))

        emoji_title = "🐱" * 120  # 240 UTF-16 code units
        truncated_emoji = sync.clean_title(emoji_title)
        self.assertLessEqual(len(truncated_emoji.encode("utf-16-le")) // 2, 200)
        self.assertTrue(truncated_emoji.endswith("..."))

    def test_parse_rss_and_extract_excerpt(self):
        items = rss_source.parse_feed(SAMPLE_RSS)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["title"], "New Post & Stuff")
        self.assertEqual(items[0]["excerpt"], "TL;DR: Built a [thing](https://example.com).")
        self.assertNotIn("Long body", items[0]["excerpt"])

    def test_totp_generation_rfc6238_and_otpauth(self):
        # RFC 6238 Appendix B SHA1 vector: secret = "12345678901234567890"
        b32 = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        self.assertEqual(lemmy_api.generate_totp(b32, now=59, digits=8), "94287082")
        self.assertEqual(lemmy_api.generate_totp(b32, now=59, digits=6), "287082")
        self.assertEqual(lemmy_api.generate_totp(b32, now=1111111109, digits=6), "081804")
        # Spaces/lowercase/missing padding and otpauth:// URI
        self.assertEqual(
            lemmy_api.resolve_totp_code(totp_token="gezd gnbv gy3t qojq gezd gnbv gy3t qojq", now=59),
            "287082",
        )
        self.assertEqual(
            lemmy_api.resolve_totp_code(
                totp_secret=f"otpauth://totp/Lemmy:lmorchard?secret={b32}&issuer=Lemmy",
                now=59,
            ),
            "287082",
        )
        # Explicit 6-digit token passes through verbatim
        self.assertEqual(
            lemmy_api.resolve_totp_code(totp_token="042199", now=59),
            "042199",
        )

    def test_login_http_400_raises_auth_error(self):
        import io
        import urllib.error

        client = lemmy_api.Client(username="u", password="p", totp_token="123456")

        def fail_request(*args, **kwargs):
            raise urllib.error.HTTPError(
                "https://lemmy.world/api/v3/user/login",
                400,
                "Bad Request",
                {},
                io.BytesIO(b'{"error":"incorrect_totp_token"}'),
            )

        orig_urlopen = lemmy_api.urllib.request.urlopen
        lemmy_api.urllib.request.urlopen = fail_request
        try:
            with self.assertRaises(lemmy_api.LemmyAuthError):
                client.login()
        finally:
            lemmy_api.urllib.request.urlopen = orig_urlopen

    def test_expired_cached_jwt_refreshes_once_and_retries(self):
        import io
        import urllib.error

        class FakeResp:
            def __init__(self, payload):
                self._payload = json.dumps(payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._payload

        client = lemmy_api.Client(
            instance_url="https://lemmy.world",
            username="u",
            password="p",
            jwt="stale-jwt",
        )
        calls = []

        def mock_urlopen(req, timeout=30):
            calls.append((req.full_url, req.headers.get("Authorization")))
            if req.full_url.endswith("/api/v3/post"):
                if req.headers.get("Authorization") == "Bearer stale-jwt":
                    raise urllib.error.HTTPError(
                        req.full_url,
                        400,
                        "Bad Request",
                        {},
                        io.BytesIO(b'{"error":"not_logged_in"}'),
                    )
                return FakeResp({"post_view": {"post": {"id": 999, "ap_id": "https://lemmy.world/post/999"}}})
            if req.full_url.endswith("/api/v3/user/login"):
                return FakeResp({"jwt": "fresh-jwt"})
            raise AssertionError(f"Unexpected URL: {req.full_url}")

        orig_urlopen = lemmy_api.urllib.request.urlopen
        lemmy_api.urllib.request.urlopen = mock_urlopen
        try:
            res = client.create_post(community_id=1, name="Title", url="https://example.com")
        finally:
            lemmy_api.urllib.request.urlopen = orig_urlopen

        self.assertEqual(res["post_id"], 999)
        self.assertEqual(client.jwt, "fresh-jwt")
        self.assertTrue(client.logged_in_this_run)
        self.assertEqual(
            [u for u, _ in calls],
            [
                "https://lemmy.world/api/v3/post",
                "https://lemmy.world/api/v3/user/login",
                "https://lemmy.world/api/v3/post",
            ],
        )


class TestSync(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.state_file = os.path.join(self.dir, "state.json")
        self._env_backup = dict(os.environ)
        os.environ["LEMMY_STATE_FILE"] = self.state_file
        os.environ["LEMMY_COMMUNITY"] = "lmorchard"
        os.environ["LEMMY_MAX_PER_RUN"] = "5"
        os.environ["LEMMY_LINKDING_MAX_PER_DAY"] = "2"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env_backup)
        for name in os.listdir(self.dir):
            os.unlink(os.path.join(self.dir, name))
        os.rmdir(self.dir)

    def test_first_run_without_since_initializes_watermark_and_does_not_backfill(self):
        os.environ.pop("LEMMY_SINCE", None)
        now = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
        fake = FakeLemmyClient()
        bookmarks = [
            {
                "id": 1,
                "url": "https://example.com/old",
                "title": "Old",
                "notes": "Great read",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-19T12:00:00Z",
            }
        ]
        rc = sync.run_sync(
            now=now,
            lemmy_client=fake,
            blog_items_override=rss_source.parse_feed(SAMPLE_RSS),
            bookmarks_override=bookmarks,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(fake.created, [])
        saved = sync.load_state(self.state_file)
        self.assertEqual(saved["since"], "2026-12-20T21:00:00Z")

    def test_filters_and_cross_source_dedup_and_daily_cap(self):
        os.environ["LEMMY_SINCE"] = "2026-12-20T00:00:00Z"
        os.environ["LEMMY_REQUIRE_NOTES"] = "true"
        now = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
        fake = FakeLemmyClient()
        bookmarks = [
            # Valid 1
            {
                "id": 1,
                "url": "https://example.com/one",
                "title": "One",
                "notes": "First note",
                "shared": True,
                "is_archived": False,
                "tag_names": ["rss"],
                "date_added": "2026-12-20T01:00:00Z",
            },
            # Excluded: not shared
            {
                "id": 2,
                "url": "https://example.com/private",
                "title": "Private",
                "notes": "Secret",
                "shared": False,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T02:00:00Z",
            },
            # Excluded: empty notes
            {
                "id": 3,
                "url": "https://example.com/nonotes",
                "title": "No notes",
                "notes": "   ",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T03:00:00Z",
            },
            # Excluded: tag
            {
                "id": 4,
                "url": "https://youtube.com/@foo",
                "title": "YT",
                "notes": "Channel",
                "shared": True,
                "is_archived": False,
                "tag_names": ["youtube-channel"],
                "date_added": "2026-12-20T04:00:00Z",
            },
            # Duplicate of blog post
            {
                "id": 5,
                "url": "https://blog.lmorchard.com/2026/12/20/new-post",
                "title": "Dup blog",
                "notes": "My own post",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T19:00:00Z",
            },
            # Valid 2
            {
                "id": 6,
                "url": "https://example.com/two",
                "title": "Two",
                "notes": "Second note",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T05:00:00Z",
            },
            # Valid 3 (deferred by daily Linkding cap of 2)
            {
                "id": 7,
                "url": "https://example.com/three",
                "title": "Three",
                "notes": "Third note",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T06:00:00Z",
            },
        ]

        rc = sync.run_sync(
            now=now,
            lemmy_client=fake,
            blog_items_override=rss_source.parse_feed(SAMPLE_RSS),
            bookmarks_override=bookmarks,
        )
        self.assertEqual(rc, 0)
        urls = [c["url"] for c in fake.created]
        self.assertEqual(
            urls,
            [
                "https://blog.lmorchard.com/2026/12/20/new-post/",
                "https://example.com/three",
                "https://example.com/two",
            ],
        )

        # Next day, the oldest deferred bookmark should go out without re-posting the earlier ones.
        next_day = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        rc2 = sync.run_sync(
            now=next_day,
            lemmy_client=fake,
            blog_items_override=rss_source.parse_feed(SAMPLE_RSS),
            bookmarks_override=bookmarks,
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(
            [c["url"] for c in fake.created],
            [
                "https://blog.lmorchard.com/2026/12/20/new-post/",
                "https://example.com/three",
                "https://example.com/two",
                "https://example.com/one",
            ],
        )

    def test_posts_shared_bookmark_without_notes_uses_description_fallback(self):
        os.environ["LEMMY_SINCE"] = "2026-12-20T00:00:00Z"
        os.environ.pop("LEMMY_REQUIRE_NOTES", None)
        now = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
        fake = FakeLemmyClient()
        bookmarks = [
            {
                "id": 1,
                "url": "https://example.com/bare",
                "title": "Bare Link",
                "description": "",
                "website_description": "",
                "notes": "   ",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T02:00:00Z",
            },
            {
                "id": 2,
                "url": "https://example.com/desc",
                "title": "Described Link",
                "description": "Linkding bookmark description",
                "website_description": "Fallback website description",
                "notes": "   ",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T03:00:00Z",
            },
            {
                "id": 3,
                "url": "https://example.com/noted",
                "title": "Noted Link",
                "description": "Ignored desc",
                "notes": "My own commentary",
                "shared": True,
                "is_archived": False,
                "tag_names": [],
                "date_added": "2026-12-20T04:00:00Z",
            },
        ]
        rc = sync.run_sync(
            now=now,
            lemmy_client=fake,
            blog_items_override=[],
            bookmarks_override=bookmarks,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(fake.created), 2)
        self.assertEqual(fake.created[0]["url"], "https://example.com/noted")
        self.assertEqual(fake.created[0]["body"], "My own commentary")
        self.assertEqual(fake.created[1]["url"], "https://example.com/desc")
        self.assertEqual(fake.created[1]["body"], "Linkding bookmark description")

        # Next day, bare link (no notes or description) posts with body=None.
        next_day = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)
        rc2 = sync.run_sync(
            now=next_day,
            lemmy_client=fake,
            blog_items_override=[],
            bookmarks_override=bookmarks,
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(len(fake.created), 3)
        self.assertEqual(fake.created[2]["url"], "https://example.com/bare")
        self.assertIsNone(fake.created[2]["body"])

    def test_remote_dedup_prevents_double_post_on_lost_state(self):
        os.environ["LEMMY_SINCE"] = "2026-12-20T00:00:00Z"
        now = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
        fake = FakeLemmyClient(
            remote_urls=["https://blog.lmorchard.com/2026/12/20/new-post"]
        )
        rc = sync.run_sync(
            now=now,
            lemmy_client=fake,
            blog_items_override=rss_source.parse_feed(SAMPLE_RSS),
            bookmarks_override=[],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(fake.created, [])
        saved = sync.load_state(self.state_file)
        self.assertIn("https://blog.lmorchard.com/2026/12/20/new-post", saved["posted"])

    def test_auth_error_aborts_without_recording_failure(self):
        os.environ["LEMMY_SINCE"] = "2026-12-20T00:00:00Z"
        now = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
        fake = FakeLemmyClient(fail_auth=True)
        with self.assertRaises(lemmy_api.LemmyAuthError):
            sync.run_sync(
                now=now,
                lemmy_client=fake,
                blog_items_override=rss_source.parse_feed(SAMPLE_RSS),
                bookmarks_override=[],
            )
        saved = sync.load_state(self.state_file)
        self.assertEqual(saved["posted"], {})
        self.assertEqual(saved["failures"], {})

    def test_jwt_cached_in_state_and_reused_across_runs(self):
        os.environ["LEMMY_SINCE"] = "2026-12-20T00:00:00Z"
        os.environ["LEMMY_INSTANCE"] = "https://lemmy.world"
        os.environ["LEMMY_USERNAME"] = "lmorchard"
        os.environ["LEMMY_PASSWORD"] = "secret"
        os.environ.pop("LEMMY_JWT", None)

        now = datetime(2026, 12, 20, 21, 0, 0, tzinfo=timezone.utc)
        seen_jwts = []
        login_calls = []

        class CachingFakeClient(FakeLemmyClient):
            def __init__(self, instance_url=None, username=None, jwt=None):
                super().__init__()
                self.base = (instance_url or "https://lemmy.world").rstrip("/")
                self.username = username
                self.jwt = jwt
                self.logged_in_this_run = False
                seen_jwts.append(jwt)

            def create_post(self, community_id, name, url, body=None, language_id=37):
                if not self.jwt:
                    login_calls.append(True)
                    self.jwt = "issued-jwt-1"
                    self.logged_in_this_run = True
                return super().create_post(community_id, name, url, body, language_id)

        orig_client_cls = lemmy_api.Client
        lemmy_api.Client = CachingFakeClient
        try:
            # First run: no cached JWT -> logs in once and caches token at 0600.
            rc1 = sync.run_sync(
                now=now,
                blog_items_override=rss_source.parse_feed(SAMPLE_RSS),
                bookmarks_override=[],
            )
            self.assertEqual(rc1, 0)
            self.assertEqual(seen_jwts, [None])
            self.assertEqual(len(login_calls), 1)
            saved = sync.load_state(self.state_file)
            self.assertEqual(saved["auth"]["jwt"], "issued-jwt-1")
            mode = os.stat(self.state_file).st_mode & 0o777
            self.assertEqual(mode, 0o600)

            # Second run with a new blog item: reuses cached JWT without login.
            rss2 = SAMPLE_RSS.replace(b"new-post", b"newer-post")
            rc2 = sync.run_sync(
                now=now,
                blog_items_override=rss_source.parse_feed(rss2),
                bookmarks_override=[],
            )
            self.assertEqual(rc2, 0)
            self.assertEqual(seen_jwts, [None, "issued-jwt-1"])
            self.assertEqual(len(login_calls), 1)

            # Changing LEMMY_USERNAME invalidates the cached JWT.
            os.environ["LEMMY_USERNAME"] = "otheruser"
            rss3 = SAMPLE_RSS.replace(b"new-post", b"newest-post")
            rc3 = sync.run_sync(
                now=now,
                blog_items_override=rss_source.parse_feed(rss3),
                bookmarks_override=[],
            )
            self.assertEqual(rc3, 0)
            self.assertEqual(seen_jwts, [None, "issued-jwt-1", None])
            self.assertEqual(len(login_calls), 2)
        finally:
            lemmy_api.Client = orig_client_cls


if __name__ == "__main__":
    unittest.main(verbosity=2)
