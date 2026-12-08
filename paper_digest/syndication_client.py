"""RSS, Atom, and GitHub release/tag/commit feed client."""

from __future__ import annotations

import gzip
import html
import re
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from urllib.request import Request
from xml.etree import ElementTree as ET

from .arxiv_client import Paper
from .config import FeedConfig
from .network import fetch_bytes_with_retry

USER_AGENT = "paper-digest/0.1 (research-digest generator)"
SUMMARY_CHAR_LIMIT = 1500
GITHUB_SIGNALS = ("releases", "tags", "commits")
_GITHUB_SIGNAL_PATHS = {
    "releases": "releases.atom",
    "tags": "tags.atom",
    "commits": "commits.atom",
}
_GITHUB_DATE_LABELS = {
    "releases": "Released",
    "tags": "Released",
    "commits": "Updated",
}
_GITHUB_FEED_URL_RE = re.compile(
    r"^https?://github\.com/"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)/"
    r"(?P<signal>releases|tags|commits)\.atom/?$",
    re.IGNORECASE,
)
_SCRIPT_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>",
    re.IGNORECASE | re.DOTALL,
)
_TAG_RE = re.compile(r"<[^>]+>")
_SKIPPED_TEXT_TAGS = frozenset({"script", "style"})


class SyndicationClientError(RuntimeError):
    """Raised when an RSS, Atom, or GitHub feed cannot be fetched or parsed."""


def fetch_latest_rss_papers(
    feed: FeedConfig,
    *,
    request_delay_seconds: float,
    request_timeout_seconds: int = 60,
    retry_attempts: int = 4,
    retry_backoff_seconds: float = 10.0,
) -> list[Paper]:
    """Fetch RSS or Atom documents listed in ``feed.feed_urls``."""

    if not feed.feed_urls:
        raise SyndicationClientError(f"rss feed {feed.name!r} has no feed_urls")
    papers_by_id: dict[str, Paper] = {}
    for url in feed.feed_urls:
        payload = _fetch_payload(
            url,
            feed_name=feed.name,
            request_delay_seconds=request_delay_seconds,
            request_timeout_seconds=request_timeout_seconds,
            retry_attempts=retry_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        )
        _merge_papers(
            papers_by_id,
            parse_syndication_feed(
                payload,
                source="rss",
                date_label="Published",
                extra_categories=feed.categories,
            ),
        )
    return _limit_papers(papers_by_id, feed.max_results)


def fetch_latest_github_papers(
    feed: FeedConfig,
    *,
    request_delay_seconds: float,
    request_timeout_seconds: int = 60,
    retry_attempts: int = 4,
    retry_backoff_seconds: float = 10.0,
) -> list[Paper]:
    """Fetch GitHub release, tag, or commit Atom feeds for a watchlist."""

    jobs = github_feed_requests(feed)
    if not jobs:
        raise SyndicationClientError(
            f"github feed {feed.name!r} has no repositories or feed_urls"
        )
    papers_by_id: dict[str, Paper] = {}
    for url, date_label, repository in jobs:
        payload = _fetch_payload(
            url,
            feed_name=feed.name,
            request_delay_seconds=request_delay_seconds,
            request_timeout_seconds=request_timeout_seconds,
            retry_attempts=retry_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
        )
        extra_categories = list(feed.categories)
        fallback_authors: list[str] = []
        title_prefix = None
        if repository is not None:
            extra_categories.append(repository)
            owner = repository.split("/", 1)[0]
            fallback_authors.append(owner)
            title_prefix = repository
        _merge_papers(
            papers_by_id,
            parse_syndication_feed(
                payload,
                source="github",
                date_label=date_label,
                fallback_authors=fallback_authors,
                extra_categories=extra_categories,
                title_prefix=title_prefix,
            ),
        )
    return _limit_papers(papers_by_id, feed.max_results)


def github_feed_requests(
    feed: FeedConfig,
) -> list[tuple[str, str, str | None]]:
    """Return ``(url, date_label, repository)`` jobs for a GitHub feed."""

    signals = list(feed.types) if feed.types else ["releases"]
    jobs: list[tuple[str, str, str | None]] = []
    seen_urls: set[str] = set()
    for repository in feed.repositories:
        for signal in signals:
            url = build_github_feed_url(repository, signal)
            _append_job(
                jobs,
                seen_urls,
                url=url,
                date_label=_GITHUB_DATE_LABELS[signal],
                repository=repository,
            )
    for url in feed.feed_urls:
        owner_repo, feed_signal = _repository_from_github_url(url)
        if feed_signal is None:
            date_label = "Released"
        else:
            date_label = _GITHUB_DATE_LABELS[feed_signal]
        _append_job(
            jobs,
            seen_urls,
            url=url,
            date_label=date_label,
            repository=owner_repo,
        )
    return jobs


def build_github_feed_url(repository: str, signal: str) -> str:
    """Build a public GitHub Atom URL for one repository signal."""

    path = _GITHUB_SIGNAL_PATHS.get(signal)
    if path is None:
        raise SyndicationClientError(f"unsupported GitHub signal: {signal}")
    owner, repo = repository.split("/", 1)
    return f"https://github.com/{quote(owner, safe='')}/{quote(repo, safe='')}/{path}"


def parse_syndication_feed(
    payload: bytes,
    *,
    source: str,
    date_label: str,
    fallback_authors: list[str] | None = None,
    extra_categories: list[str] | None = None,
    title_prefix: str | None = None,
) -> list[Paper]:
    """Parse an RSS 2.0 or Atom document into papers."""

    root = _parse_root(payload)
    kind = _local_name(root.tag)
    if kind == "feed":
        entries = _children(root, "entry")
        feed_title = _child_text(root, "title")
    elif kind == "rss":
        channels = _children(root, "channel")
        if not channels:
            raise SyndicationClientError("RSS feed did not include a channel")
        entries = _children(channels[0], "item")
        feed_title = _child_text(channels[0], "title")
    else:
        raise SyndicationClientError(f"unsupported syndication document: {kind}")

    papers_by_id: dict[str, Paper] = {}
    for entry in entries:
        paper = _parse_entry(
            entry,
            source=source,
            date_label=date_label,
            fallback_authors=fallback_authors or [],
            feed_title=feed_title,
            extra_categories=extra_categories or [],
            title_prefix=title_prefix,
        )
        if paper is None:
            continue
        _merge_papers(papers_by_id, [paper])
    return sorted(
        papers_by_id.values(),
        key=lambda item: item.published_at,
        reverse=True,
    )


def _fetch_payload(
    url: str,
    *,
    feed_name: str,
    request_delay_seconds: float,
    request_timeout_seconds: int,
    retry_attempts: int,
    retry_backoff_seconds: float,
) -> bytes:
    request = Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": (
                "application/atom+xml, application/rss+xml, application/xml, text/xml"
            ),
        },
    )
    return fetch_bytes_with_retry(
        request,
        timeout_seconds=request_timeout_seconds,
        request_delay_seconds=request_delay_seconds,
        retry_attempts=retry_attempts,
        retry_backoff_seconds=retry_backoff_seconds,
        error_factory=SyndicationClientError,
        operation_description=(
            f"failed to fetch syndication feed {url!r} for {feed_name!r}"
        ),
    )


def _append_job(
    jobs: list[tuple[str, str, str | None]],
    seen_urls: set[str],
    *,
    url: str,
    date_label: str,
    repository: str | None,
) -> None:
    if url in seen_urls:
        return
    seen_urls.add(url)
    jobs.append((url, date_label, repository))


def _repository_from_github_url(url: str) -> tuple[str | None, str | None]:
    match = _GITHUB_FEED_URL_RE.match(url.strip())
    if match is None:
        return None, None
    repository = f"{match.group('owner')}/{match.group('repo')}"
    return repository, match.group("signal").lower()


def _parse_root(payload: bytes) -> ET.Element:
    data = _maybe_decompress(payload)
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return ET.fromstring(data)
    except ET.ParseError as exc:
        raise SyndicationClientError("received malformed syndication XML") from exc


def _maybe_decompress(payload: bytes) -> bytes:
    if not payload.startswith(b"\x1f\x8b"):
        return payload
    try:
        return gzip.decompress(payload)
    except (OSError, EOFError) as exc:
        raise SyndicationClientError(
            "received malformed gzip syndication feed"
        ) from exc


def _parse_entry(
    entry: ET.Element,
    *,
    source: str,
    date_label: str,
    fallback_authors: list[str],
    feed_title: str,
    extra_categories: list[str],
    title_prefix: str | None,
) -> Paper | None:
    title = _child_text(entry, "title")
    if not title:
        return None
    if title_prefix and not title.casefold().startswith(f"{title_prefix.casefold()}:"):
        title = f"{title_prefix}: {title}"

    links = _links(entry)
    abstract_url, pdf_url = _choose_links(links)
    if pdf_url is None:
        pdf_url = _enclosure_pdf(entry)
    if not abstract_url:
        return None

    published_at = _first_datetime(
        entry,
        ("published", "pubDate", "date"),
    )
    updated_at = _first_datetime(entry, ("updated",))
    resolved_published = published_at or updated_at
    if resolved_published is None:
        return None
    resolved_updated = updated_at or resolved_published

    paper_id = _identifier(entry) or abstract_url
    authors = _authors(entry) or list(fallback_authors)
    if not authors and feed_title:
        authors = [feed_title]
    categories = [*extra_categories, *_categories(entry)]
    summary = _summary_text(entry)
    return Paper(
        title=title,
        summary=summary,
        authors=authors,
        categories=categories,
        paper_id=paper_id,
        abstract_url=abstract_url,
        pdf_url=pdf_url,
        published_at=resolved_published,
        updated_at=resolved_updated,
        source=source,
        date_label=date_label,
    )


def _summary_text(entry: ET.Element) -> str:
    summaries: list[str] = []
    bodies: list[str] = []
    for child in list(entry):
        name = _local_name(child.tag)
        if name in {"summary", "description"}:
            text = _plain_text(child)
            if text:
                summaries.append(text)
        elif name in {"content", "encoded"}:
            text = _plain_text(child)
            if text:
                bodies.append(text)
    summary = max(summaries, key=len) if summaries else ""
    body = max(bodies, key=len) if bodies else ""
    if len(summary) >= 40:
        return _truncate(summary)
    if len(body) > len(summary):
        return _truncate(body)
    return _truncate(summary)


def _links(entry: ET.Element) -> list[tuple[str, str, str]]:
    links: list[tuple[str, str, str]] = []
    for child in _children(entry, "link"):
        href = (child.attrib.get("href") or _plain_text(child)).strip()
        if not href:
            continue
        rel = child.attrib.get("rel", "").strip().lower()
        type_name = child.attrib.get("type", "").strip().lower()
        links.append((rel, type_name, href))
    return links


def _choose_links(
    links: list[tuple[str, str, str]],
) -> tuple[str | None, str | None]:
    abstract_url = None
    pdf_url = None
    for rel, type_name, href in links:
        if _is_pdf_reference(type_name, href):
            if pdf_url is None:
                pdf_url = href
            continue
        if abstract_url is None and rel in {"", "alternate"}:
            abstract_url = href
    if abstract_url is None:
        for rel, _type_name, href in links:
            if rel != "self":
                abstract_url = href
                break
    return abstract_url, pdf_url


def _enclosure_pdf(entry: ET.Element) -> str | None:
    for child in _children(entry, "enclosure"):
        href = child.attrib.get("url", "").strip()
        type_name = child.attrib.get("type", "").strip().lower()
        if href and _is_pdf_reference(type_name, href):
            return href
    return None


def _is_pdf_reference(type_name: str, href: str) -> bool:
    path = href.lower().split("?", 1)[0]
    return "pdf" in type_name or path.endswith(".pdf")


def _authors(entry: ET.Element) -> list[str]:
    authors: list[str] = []
    for child in list(entry):
        name = _local_name(child.tag)
        if name == "author":
            nested = _children(child, "name")
            text = _plain_text(nested[0] if nested else child)
            authors.extend(_split_names(text))
        elif name == "creator":
            authors.extend(_split_names(_plain_text(child)))
    return authors


def _categories(entry: ET.Element) -> list[str]:
    categories: list[str] = []
    for child in _children(entry, "category"):
        term = (child.attrib.get("term") or _plain_text(child)).strip()
        if term:
            categories.append(term)
    return categories


def _identifier(entry: ET.Element) -> str:
    for name in ("id", "guid"):
        text = _child_text(entry, name)
        if text:
            return text
    return ""


def _first_datetime(entry: ET.Element, names: tuple[str, ...]) -> datetime | None:
    for name in names:
        for child in _children(entry, name):
            parsed = _parse_datetime(_plain_text(child))
            if parsed is not None:
                return parsed
    return None


def _parse_datetime(value: str) -> datetime | None:
    text = value.strip()
    if not text:
        return None
    parsed: datetime | None
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        parsed = None
    if parsed is None:
        iso_value = f"{text[:-1]}+00:00" if text.endswith("Z") else text
        try:
            parsed = datetime.fromisoformat(iso_value)
        except ValueError:
            return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _plain_text(element: ET.Element) -> str:
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        if _local_name(node.tag).casefold() in _SKIPPED_TEXT_TAGS:
            return
        if node.text:
            parts.append(node.text)
        for child in list(node):
            walk(child)
            if child.tail:
                parts.append(child.tail)

    walk(element)
    raw = _SCRIPT_RE.sub(" ", " ".join(parts))
    raw = _TAG_RE.sub(" ", raw)
    return _clean_text(html.unescape(raw))


def _child_text(element: ET.Element, name: str) -> str:
    for child in _children(element, name):
        return _plain_text(child)
    return ""


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(element) if _local_name(child.tag) == name]


def _local_name(tag: str) -> str:
    if tag.startswith("{"):
        return tag.rsplit("}", 1)[-1]
    return tag


def _split_names(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


def _truncate(value: str, limit: int = SUMMARY_CHAR_LIMIT) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def _clean_text(value: str) -> str:
    return " ".join(value.split())


def _merge_papers(papers_by_id: dict[str, Paper], papers: list[Paper]) -> None:
    for paper in papers:
        key = paper.canonical_id()
        existing = papers_by_id.get(key)
        if existing is None:
            papers_by_id[key] = paper
            continue
        existing.merge_duplicate(paper)


def _limit_papers(papers_by_id: dict[str, Paper], max_results: int) -> list[Paper]:
    ordered = sorted(
        papers_by_id.values(),
        key=lambda item: item.published_at,
        reverse=True,
    )
    return ordered[:max_results]
