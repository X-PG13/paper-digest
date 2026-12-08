from __future__ import annotations

import gzip
import textwrap
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

from paper_digest.arxiv_client import Paper
from paper_digest.config import ConfigError, FeedConfig, RankingConfig, load_config
from paper_digest.digest import filter_papers
from paper_digest.syndication_client import (
    SyndicationClientError,
    build_github_feed_url,
    fetch_latest_github_papers,
    fetch_latest_rss_papers,
    github_feed_requests,
    parse_syndication_feed,
)

ATOM_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Release notes from codex</title>
  <entry>
    <id>tag:github.com,2008:Repository/1/v1.2.3</id>
    <updated>2026-12-08T04:16:16Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/openai/codex/releases/tag/v1.2.3"/>
    <link rel="self" href="https://github.com/openai/codex/releases.atom"/>
    <title>openai/codex: 1.2.3</title>
    <content type="html">&lt;b&gt;Release 1.2.3&lt;/b&gt;</content>
    <author><name>github-actions[bot]</name></author>
    <category term="coding-agent"/>
  </entry>
  <entry>
    <id>tag:github.com,2008:Repository/1/v1.2.2</id>
    <updated>2026-12-07T01:00:00Z</updated>
    <link rel="alternate" type="text/html" href="https://github.com/openai/codex/releases/tag/v1.2.2"/>
    <title>1.2.2</title>
    <content type="html">Earlier release</content>
  </entry>
  <entry>
    <updated>2026-12-06T01:00:00Z</updated>
    <link rel="alternate" type="application/pdf" href="https://example.com/notes.pdf?download=1"/>
    <title>pdf only</title>
  </entry>
  <entry>
    <id>skip-me</id>
    <link rel="self" href="https://example.com/self"/>
    <title>self only</title>
    <updated>2026-12-06T01:00:00Z</updated>
  </entry>
  <entry>
    <id>related-id</id>
    <title>related only</title>
    <updated>2026-12-04T00:00:00Z</updated>
    <link rel="related" href="https://example.com/related-post"/>
  </entry>
  <entry>
    <link rel="alternate" href="https://example.com/untitled"/>
    <title></title>
    <updated>2026-12-03T00:00:00Z</updated>
  </entry>
</feed>
"""

RSS_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:content="http://purl.org/rss/1.0/modules/content/">
  <channel>
    <title>OpenAI News</title>
    <item>
      <title>Introducing a multi-agent runtime</title>
      <link>https://openai.com/index/multi-agent</link>
      <link href=""></link>
      <guid isPermaLink="true">https://openai.com/index/multi-agent</guid>
      <description>Short note.</description>
      <content:encoded><![CDATA[Keep <script>secret()</script>
      longer agent note.]]></content:encoded>
      <category></category>
      <category>Agents</category>
      <pubDate>Sat, 05 Dec 2026 09:00:00 GMT</pubDate>
      <enclosure url="" type="application/pdf"/>
      <enclosure url="https://example.com/cover.png" type="image/png"/>
      <enclosure url="https://example.com/paper.pdf" type="application/pdf"/>
    </item>
    <item>
      <title>Plain author post</title>
      <link>https://example.com/plain</link>
      <description></description>
      <description>A plain post about agents and planning.</description>
      <author>Dana Example</author>
      <dc:creator>Alice Example, Bob Example,, Cara</dc:creator>
      <pubDate>Wed, 17 May 2023 10:52:00</pubDate>
    </item>
    <item>
      <title>Undated</title>
      <link>https://example.com/undated</link>
      <pubDate></pubDate>
      <description>No timestamp.</description>
    </item>
    <item>
      <title></title>
      <link>https://example.com/untitled</link>
      <pubDate>Sat, 05 Dec 2026 09:00:00 GMT</pubDate>
    </item>
  </channel>
</rss>
"""


class DummyHTTPResponse:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def __enter__(self) -> DummyHTTPResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self.payload


class SyndicationParseTests(unittest.TestCase):
    def test_parse_atom_feed_extracts_releases_and_skips_bad_entries(self) -> None:
        papers = parse_syndication_feed(
            ATOM_FEED,
            source="github",
            date_label="Released",
            fallback_authors=["openai"],
            extra_categories=["openai/codex"],
            title_prefix="openai/codex",
        )

        self.assertEqual(
            [paper.title for paper in papers],
            [
                "openai/codex: 1.2.3",
                "openai/codex: 1.2.2",
                "openai/codex: pdf only",
                "openai/codex: related only",
            ],
        )
        newest = papers[0]
        self.assertEqual(newest.summary, "Release 1.2.3")
        self.assertEqual(newest.authors, ["github-actions[bot]"])
        self.assertEqual(newest.categories, ["openai/codex", "coding-agent"])
        self.assertEqual(
            newest.canonical_id(),
            "github:tag:github.com,2008:repository/1/v1.2.3",
        )
        self.assertEqual(
            newest.published_at, datetime(2026, 12, 8, 4, 16, 16, tzinfo=UTC)
        )
        self.assertEqual(newest.date_label, "Released")
        self.assertEqual(papers[1].authors, ["openai"])
        self.assertEqual(
            papers[2].abstract_url, "https://example.com/notes.pdf?download=1"
        )
        self.assertEqual(papers[2].pdf_url, "https://example.com/notes.pdf?download=1")
        self.assertEqual(papers[3].abstract_url, "https://example.com/related-post")
        self.assertNotEqual(papers[0].canonical_id(), papers[1].canonical_id())

    def test_parse_rss_feed_prefers_longer_html_body_and_channel_author(self) -> None:
        papers = parse_syndication_feed(
            b"\xef\xbb\xbf" + RSS_FEED,
            source="rss",
            date_label="Published",
            extra_categories=["LLM Agents"],
        )

        self.assertEqual(papers[0].title, "Introducing a multi-agent runtime")
        self.assertIn("longer agent note", papers[0].summary)
        self.assertNotIn("secret", papers[0].summary)
        self.assertEqual(papers[0].authors, ["OpenAI News"])
        self.assertEqual(papers[0].categories, ["LLM Agents", "Agents"])
        self.assertEqual(papers[0].pdf_url, "https://example.com/paper.pdf")
        self.assertEqual(
            papers[0].published_at,
            datetime(2026, 12, 5, 9, 0, tzinfo=UTC),
        )
        self.assertEqual(
            papers[1].authors,
            ["Dana Example", "Alice Example", "Bob Example", "Cara"],
        )
        self.assertEqual(papers[1].published_at.tzinfo, UTC)
        self.assertEqual(len(papers), 2)

    def test_parse_rss_uses_short_summary_when_body_is_not_longer(self) -> None:
        payload = b"""<?xml version="1.0"?>
        <rss version="2.0">
          <channel>
            <item>
              <title>Nested markup</title>
              <link>https://example.com/nested</link>
              <description></description>
              <description>Keep <b>this</b> <script>secret()</script> end</description>
              <content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/"></content:encoded>
              <content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/">tiny</content:encoded>
              <pubDate>2026-12-07T00:00:00-08:00</pubDate>
              <dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/">Ada</dc:creator>
            </item>
          </channel>
        </rss>
        """

        papers = parse_syndication_feed(
            payload,
            source="rss",
            date_label="Published",
        )

        self.assertEqual(papers[0].summary, "Keep this end")
        self.assertEqual(
            papers[0].published_at,
            datetime(2026, 12, 7, 8, 0, tzinfo=UTC),
        )
        self.assertEqual(papers[0].authors, ["Ada"])

    def test_parse_long_summary_is_truncated_and_script_elements_are_skipped(
        self,
    ) -> None:
        long_text = "agent " * 400
        payload = f"""<?xml version="1.0"?>
        <rss version="2.0">
          <channel>
            <item>
              <title>Long post</title>
              <link>https://example.com/long</link>
              <description>Lead <script>secret()</script>{long_text}</description>
              <pubDate>not-a-date</pubDate>
              <updated>2026-12-08T00:00:00+00:00</updated>
            </item>
          </channel>
        </rss>
        """.encode()

        papers = parse_syndication_feed(payload, source="rss", date_label="Published")

        self.assertTrue(papers[0].summary.endswith("…"))
        self.assertLessEqual(len(papers[0].summary), 1500)
        self.assertNotIn("secret", papers[0].summary)
        self.assertEqual(papers[0].paper_id, "https://example.com/long")

    def test_parse_merges_duplicate_entries_and_rejects_bad_documents(self) -> None:
        payload = b"""<?xml version="1.0"?>
        <rss><channel>
          <item>
            <title>Same</title>
            <link>https://example.com/same</link>
            <guid>same-id</guid>
            <description>First body is definitely long enough to win.</description>
            <pubDate>Sat, 05 Dec 2026 09:00:00 GMT</pubDate>
            <author>Ada</author>
          </item>
          <item>
            <title>Same</title>
            <link>https://example.com/same</link>
            <guid>same-id</guid>
            <description>Second</description>
            <pubDate>Sat, 05 Dec 2026 10:00:00 GMT</pubDate>
            <author>Bea</author>
          </item>
        </channel></rss>
        """

        papers = parse_syndication_feed(payload, source="rss", date_label="Published")

        self.assertEqual(len(papers), 1)
        self.assertEqual(papers[0].authors, ["Ada", "Bea"])
        self.assertIn("First body", papers[0].summary)

        with self.assertRaisesRegex(
            SyndicationClientError, "malformed syndication XML"
        ):
            parse_syndication_feed(b"<rss>", source="rss", date_label="Published")
        with self.assertRaisesRegex(SyndicationClientError, "unsupported syndication"):
            parse_syndication_feed(
                b"<html><body>nope</body></html>",
                source="rss",
                date_label="Published",
            )
        with self.assertRaisesRegex(
            SyndicationClientError, "did not include a channel"
        ):
            parse_syndication_feed(b"<rss></rss>", source="rss", date_label="Published")
        with self.assertRaisesRegex(SyndicationClientError, "malformed gzip"):
            parse_syndication_feed(
                b"\x1f\x8bnot-gzip", source="rss", date_label="Published"
            )

        compressed = gzip.compress(
            b"<rss><channel><item><title>Z</title><link>https://example.com/z</link>"
            b"<pubDate>Sat, 05 Dec 2026 09:00:00 GMT</pubDate></item></channel></rss>"
        )
        papers = parse_syndication_feed(
            compressed,
            source="rss",
            date_label="Published",
        )
        self.assertEqual(papers[0].title, "Z")
        self.assertEqual(papers[0].canonical_id(), "rss:https://example.com/z")

    def test_canonical_id_uses_link_or_title_when_feed_identity_is_blank(self) -> None:
        linked = Paper(
            title="Linked",
            summary="",
            authors=[],
            categories=[],
            paper_id="   ",
            abstract_url="https://example.com/a",
            pdf_url=None,
            published_at=datetime(2026, 12, 8, tzinfo=UTC),
            updated_at=datetime(2026, 12, 8, tzinfo=UTC),
            source="rss",
        )
        untitled = Paper(
            title="Hello There",
            summary="",
            authors=[],
            categories=[],
            paper_id=" ",
            abstract_url=" ",
            pdf_url=None,
            published_at=datetime(2026, 12, 8, tzinfo=UTC),
            updated_at=datetime(2026, 12, 8, tzinfo=UTC),
            source="github",
        )
        arxiv_link = Paper(
            title="Blog points at arXiv",
            summary="",
            authors=[],
            categories=[],
            paper_id="https://arxiv.org/abs/2604.00001v2",
            abstract_url="https://example.com/blog",
            pdf_url=None,
            published_at=datetime(2026, 12, 8, tzinfo=UTC),
            updated_at=datetime(2026, 12, 8, tzinfo=UTC),
            source="rss",
        )

        self.assertEqual(linked.canonical_id(), "rss:https://example.com/a")
        self.assertEqual(untitled.canonical_id(), "title:hello there")
        self.assertEqual(arxiv_link.canonical_id(), "arxiv:2604.00001")

    def test_filter_papers_keeps_recent_github_releases_without_keywords(self) -> None:
        now = datetime(2026, 12, 8, 12, tzinfo=UTC)
        recent = Paper(
            title="openai/codex: 1.2.3",
            summary="Release notes",
            authors=["openai"],
            categories=["openai/codex"],
            paper_id="tag:github.com,2008:Repository/1/v1.2.3",
            abstract_url="https://github.com/openai/codex/releases/tag/v1.2.3",
            pdf_url=None,
            published_at=now - timedelta(hours=2),
            updated_at=now - timedelta(hours=2),
            source="github",
            date_label="Released",
        )
        stale = Paper(
            title="openai/codex: 0.1.0",
            summary="Old release",
            authors=["openai"],
            categories=["openai/codex"],
            paper_id="tag:github.com,2008:Repository/1/v0.1.0",
            abstract_url="https://github.com/openai/codex/releases/tag/v0.1.0",
            pdf_url=None,
            published_at=now - timedelta(hours=48),
            updated_at=now - timedelta(hours=48),
            source="github",
            date_label="Released",
        )
        feed = FeedConfig(
            name="Coding Agents (GitHub releases)",
            source="github",
            repositories=["openai/codex"],
            keywords=[],
            max_items=5,
        )

        kept = filter_papers(
            [stale, recent],
            feed,
            now=now,
            lookback_hours=24,
            ranking=RankingConfig(),
        )

        self.assertEqual(kept, [recent])


class SyndicationFetchTests(unittest.TestCase):
    def test_github_feed_requests_build_signal_urls_and_skip_duplicates(self) -> None:
        feed = FeedConfig(
            name="Coding agents",
            source="github",
            repositories=["openai/codex"],
            types=["releases", "tags", "commits"],
            feed_urls=[
                "https://github.com/openai/codex/releases.atom",
                "https://example.com/extra.xml",
            ],
        )

        self.assertEqual(
            build_github_feed_url("openai/codex", "releases"),
            "https://github.com/openai/codex/releases.atom",
        )
        with self.assertRaisesRegex(
            SyndicationClientError, "unsupported GitHub signal"
        ):
            build_github_feed_url("openai/codex", "issues")

        self.assertEqual(
            github_feed_requests(feed),
            [
                (
                    "https://github.com/openai/codex/releases.atom",
                    "Released",
                    "openai/codex",
                ),
                (
                    "https://github.com/openai/codex/tags.atom",
                    "Released",
                    "openai/codex",
                ),
                (
                    "https://github.com/openai/codex/commits.atom",
                    "Updated",
                    "openai/codex",
                ),
                ("https://example.com/extra.xml", "Released", None),
            ],
        )
        self.assertEqual(
            github_feed_requests(
                FeedConfig(
                    name="Defaults",
                    source="github",
                    repositories=["QwenLM/Qwen-Agent"],
                )
            ),
            [
                (
                    "https://github.com/QwenLM/Qwen-Agent/releases.atom",
                    "Released",
                    "QwenLM/Qwen-Agent",
                )
            ],
        )

    @patch("paper_digest.network.urlopen")
    def test_fetch_rss_and_github_reads_documents_and_limits_results(
        self,
        mock_urlopen,
    ) -> None:
        older = b"""<?xml version="1.0"?>
        <rss><channel><item>
          <title>Older agent note</title>
          <link>https://example.com/older</link>
          <description>An agent planning note with enough text to keep.</description>
          <pubDate>Thu, 03 Dec 2026 00:00:00 GMT</pubDate>
        </item></channel></rss>"""
        newer = b"""<?xml version="1.0"?>
        <rss><channel><item>
          <title>Newer agent note</title>
          <link>https://example.com/newer</link>
          <description>An agent memory note with enough text to keep.</description>
          <pubDate>Sat, 05 Dec 2026 00:00:00 GMT</pubDate>
        </item></channel></rss>"""
        mock_urlopen.side_effect = [
            DummyHTTPResponse(older),
            DummyHTTPResponse(newer),
        ]
        feed = FeedConfig(
            name="Lab blogs",
            source="rss",
            feed_urls=["https://example.com/a.xml", "https://example.com/b.xml"],
            categories=["LLM Agents"],
            max_results=1,
        )

        papers = fetch_latest_rss_papers(
            feed,
            request_delay_seconds=0.0,
            request_timeout_seconds=15,
            retry_attempts=2,
            retry_backoff_seconds=1.0,
        )

        self.assertEqual([paper.title for paper in papers], ["Newer agent note"])
        request = mock_urlopen.call_args.args[0]
        self.assertIsInstance(request, Request)
        headers = {key.lower(): value for key, value in request.header_items()}
        self.assertIn("paper-digest", headers["user-agent"])
        self.assertIn("application/atom+xml", headers["accept"])
        self.assertEqual(request.full_url, "https://example.com/b.xml")

        release = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Release notes from codex</title>
          <entry>
            <id>tag:github.com,2008:Repository/9/v9</id>
            <updated>2026-12-08T00:00:00Z</updated>
            <link rel="alternate" href="https://github.com/openai/codex/releases/tag/v9"/>
            <title>9.0.0</title>
            <content>Shipped</content>
          </entry>
        </feed>"""
        mock_urlopen.side_effect = [DummyHTTPResponse(release)]
        github_feed = FeedConfig(
            name="Coding agents",
            source="github",
            repositories=["openai/codex"],
            types=["commits"],
            max_results=5,
        )

        github_papers = fetch_latest_github_papers(
            github_feed,
            request_delay_seconds=0.0,
            request_timeout_seconds=15,
            retry_attempts=1,
            retry_backoff_seconds=1.0,
        )

        self.assertEqual(github_papers[0].title, "openai/codex: 9.0.0")
        self.assertEqual(github_papers[0].date_label, "Updated")
        self.assertEqual(github_papers[0].authors, ["openai"])
        self.assertEqual(
            mock_urlopen.call_args.args[0].full_url,
            "https://github.com/openai/codex/commits.atom",
        )

    @patch("paper_digest.network.urlopen")
    def test_fetch_github_feed_url_without_repository_prefix(
        self,
        mock_urlopen,
    ) -> None:
        payload = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Extra</title>
          <entry>
            <id>extra-1</id>
            <updated>2026-12-08T00:00:00Z</updated>
            <link rel="alternate" type="application/pdf" href="https://example.com/a.pdf"/>
            <link rel="alternate" type="application/pdf" href="https://example.com/b.pdf"/>
            <title>Plain title</title>
            <content>Notes</content>
          </entry>
        </feed>
        """
        mock_urlopen.return_value = DummyHTTPResponse(payload)
        papers = fetch_latest_github_papers(
            FeedConfig(
                name="Extra",
                source="github",
                feed_urls=["https://example.com/extra.xml"],
            ),
            request_delay_seconds=0.0,
            retry_attempts=1,
        )

        self.assertEqual(papers[0].title, "Plain title")
        self.assertEqual(papers[0].pdf_url, "https://example.com/a.pdf")
        self.assertEqual(papers[0].authors, ["Extra"])

    def test_parse_child_without_tail_text(self) -> None:
        payload = b"""<?xml version="1.0"?>
        <rss><channel><title>Lab</title>
          <item>
            <title>Tail</title>
            <link>https://example.com/tail</link>
            <description>Prefix <b>bold</b></description>
            <pubDate>Sat, 05 Dec 2026 09:00:00 GMT</pubDate>
          </item>
        </channel></rss>
        """

        papers = parse_syndication_feed(payload, source="rss", date_label="Published")

        self.assertEqual(papers[0].summary, "Prefix bold")

    def test_fetch_requires_urls_and_wraps_http_errors(self) -> None:
        with self.assertRaisesRegex(SyndicationClientError, "no feed_urls"):
            fetch_latest_rss_papers(
                FeedConfig(name="Empty", source="rss"),
                request_delay_seconds=0.0,
            )
        with self.assertRaisesRegex(SyndicationClientError, "no repositories"):
            fetch_latest_github_papers(
                FeedConfig(name="Empty", source="github"),
                request_delay_seconds=0.0,
            )

        with patch("paper_digest.network.urlopen") as mock_urlopen:
            mock_urlopen.side_effect = HTTPError(
                url="https://example.com/feed.xml",
                code=404,
                msg="Not Found",
                hdrs={},
                fp=None,
            )
            with self.assertRaisesRegex(SyndicationClientError, "failed to fetch"):
                fetch_latest_rss_papers(
                    FeedConfig(
                        name="Lab",
                        source="rss",
                        feed_urls=["https://example.com/feed.xml"],
                    ),
                    request_delay_seconds=0.0,
                    retry_attempts=1,
                )


class SyndicationConfigTests(unittest.TestCase):
    def test_load_config_accepts_rss_and_github_feeds(self) -> None:
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "config.toml"
            config_path.write_text(
                textwrap.dedent(
                    """
                    [app]
                    timezone = "Asia/Shanghai"

                    [[feeds]]
                    name = "Lab blogs"
                    source = "rss"
                    feed_urls = ["https://openai.com/news/rss.xml", "http://example.com/feed.xml"]
                    categories = ["LLM Agents"]
                    keywords = ["agent"]

                    [[feeds]]
                    name = "GitHub releases"
                    source = "github"
                    repositories = ["openai/codex", "QwenLM/Qwen-Agent"]
                    types = ["Releases", "tags", "releases"]
                    feed_urls = ["https://github.com/openai/codex/commits.atom"]

                    [[feeds]]
                    name = "GitHub urls only"
                    source = "github"
                    feed_urls = ["https://github.com/OpenHands/OpenHands/releases.atom"]
                    """
                ).strip(),
                encoding="utf-8",
            )

            config = load_config(config_path)

        self.assertEqual(config.timezone, "Asia/Shanghai")
        self.assertEqual(config.feeds[0].source, "rss")
        self.assertEqual(config.feeds[0].categories, ["LLM Agents"])
        self.assertEqual(config.feeds[1].types, ["releases", "tags"])
        self.assertEqual(
            config.feeds[1].repositories,
            ["openai/codex", "QwenLM/Qwen-Agent"],
        )
        self.assertEqual(config.feeds[2].types, ["releases"])
        self.assertEqual(config.feeds[2].repositories, [])

    def test_load_config_rejects_invalid_syndication_fields(self) -> None:
        cases = {
            'source = "rss"\nname = "Blogs"': "feed_urls must not be empty",
            'source = "github"\nname = "Repos"': "needs repositories or feed_urls",
            (
                'source = "rss"\nname = "Blogs"\n'
                'feed_urls = ["ftp://example.com/feed.xml"]'
            ): "absolute http",
            (
                'source = "rss"\nname = "Blogs"\nfeed_urls = ["https://"]'
            ): "absolute http",
            (
                'source = "rss"\nname = "Blogs"\n'
                'feed_urls = ["https://example.com/a b.xml"]'
            ): "absolute http",
            (
                'source = "arxiv"\nname = "LLM"\ncategories = ["cs.AI"]\n'
                'feed_urls = ["https://example.com/feed.xml"]'
            ): "only valid for rss and github",
            (
                'source = "rss"\nname = "Blogs"\n'
                'feed_urls = ["https://example.com/feed.xml"]\n'
                'repositories = ["openai/codex"]'
            ): "only valid for github",
            (
                'source = "github"\nname = "Repos"\nrepositories = ["not a repo"]'
            ): "owner/name",
            (
                'source = "github"\nname = "Repos"\nrepositories = ["owner/"]'
            ): "owner/name",
            (
                'source = "github"\nname = "Repos"\nrepositories = ["/name"]'
            ): "owner/name",
            (
                'source = "github"\nname = "Repos"\nrepositories = ["owner/name/extra"]'
            ): "owner/name",
            (
                'source = "github"\nname = "Repos"\nrepositories = [".owner/name"]'
            ): "owner/name",
            (
                'source = "github"\nname = "Repos"\nrepositories = ["owner/name."]'
            ): "owner/name",
            (
                'source = "github"\nname = "Repos"\nrepositories = ["owner/name space"]'
            ): "owner/name",
            (
                'source = "github"\nname = "Repos"\n'
                'repositories = ["openai/codex"]\n'
                'types = ["issues"]'
            ): "must be 'releases', 'tags', or 'commits'",
        }
        with TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            for index, (body, message) in enumerate(cases.items()):
                config_path = root / f"{index}.toml"
                config_path.write_text(
                    '[app]\ntimezone = "UTC"\n\n[[feeds]]\n' + body,
                    encoding="utf-8",
                )
                with self.subTest(body=body):
                    with self.assertRaisesRegex(ConfigError, message):
                        load_config(config_path)


if __name__ == "__main__":
    unittest.main()
