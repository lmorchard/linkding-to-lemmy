"""Minimal RSS/Atom feed reader and HTML-to-text excerpt extractor."""

import email.utils
import html
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Dict, List, Optional

USER_AGENT = "linkding-to-lemmy/0.1"
TIMEOUT = 30
ATOM_NS = "{http://www.w3.org/2005/Atom}"


class RSSError(RuntimeError):
    pass


class _MarkdownExcerptParser(HTMLParser):
    """Turn simple HTML paragraphs and anchors into clean Markdown text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._href_stack: List[Optional[str]] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "nav", "iframe", "svg"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "a":
            href = dict(attrs).get("href")
            self._href_stack.append(href)
            if href:
                self.parts.append("[")
        elif tag in ("p", "br", "li", "h1", "h2", "h3", "h4", "blockquote"):
            if tag == "li":
                self.parts.append("\n- ")
            elif self.parts and not self.parts[-1].endswith("\n"):
                self.parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style", "nav", "iframe", "svg"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "a" and self._href_stack:
            href = self._href_stack.pop()
            if href:
                self.parts.append(f"]({href})")
        elif tag in ("p", "h1", "h2", "h3", "h4", "blockquote"):
            self.parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        joined = "".join(self.parts)
        joined = re.sub(r"[ \t]+\n", "\n", joined)
        joined = re.sub(r"\n{3,}", "\n\n", joined)
        return joined.strip()


def extract_excerpt(raw_html: str, max_chars: int = 1200) -> str:
    """Extract the pre-fold (<!--more-->) excerpt or first paragraphs as Markdown."""
    if not raw_html:
        return ""
    fold_split = re.split(r"<!--\s*more\s*-->", raw_html, maxsplit=1, flags=re.IGNORECASE)
    snippet = fold_split[0]
    parser = _MarkdownExcerptParser()
    parser.feed(snippet)
    parser.close()
    text = parser.text()
    if not text and len(fold_split) > 1:
        parser = _MarkdownExcerptParser()
        parser.feed(raw_html)
        parser.close()
        text = parser.text()
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


def parse_pub_date(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    s = raw.strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError):
        pass
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def parse_feed(xml_bytes: bytes) -> List[Dict]:
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise RSSError(f"Invalid feed XML: {exc}") from exc

    items: List[Dict] = []
    # RSS 2.0
    for el in root.findall("./channel/item"):
        title = html.unescape((el.findtext("title") or "").strip())
        link = (el.findtext("link") or "").strip()
        guid = (el.findtext("guid") or link).strip()
        pub_dt = parse_pub_date(el.findtext("pubDate"))
        desc = el.findtext("description") or ""
        tags = [c.text.strip() for c in el.findall("category") if c.text and c.text.strip()]
        if link:
            items.append(
                {
                    "title": title,
                    "url": link,
                    "guid": guid,
                    "published_at": pub_dt,
                    "excerpt": extract_excerpt(desc),
                    "tags": tags,
                }
            )
    if items:
        return items

    # Atom fallback
    for el in root.findall(f"./{ATOM_NS}entry"):
        title = html.unescape((el.findtext(f"{ATOM_NS}title") or "").strip())
        link = ""
        for link_el in el.findall(f"{ATOM_NS}link"):
            rel = link_el.get("rel", "alternate")
            if rel == "alternate" and link_el.get("href"):
                link = link_el.get("href", "").strip()
                break
        guid = (el.findtext(f"{ATOM_NS}id") or link).strip()
        pub_dt = parse_pub_date(
            el.findtext(f"{ATOM_NS}published") or el.findtext(f"{ATOM_NS}updated")
        )
        desc = el.findtext(f"{ATOM_NS}summary") or el.findtext(f"{ATOM_NS}content") or ""
        if link:
            items.append(
                {
                    "title": title,
                    "url": link,
                    "guid": guid,
                    "published_at": pub_dt,
                    "excerpt": extract_excerpt(desc),
                    "tags": [],
                }
            )
    return items


def fetch_feed(url: str) -> List[Dict]:
    req = urllib.request.Request(url, method="GET")
    req.add_header("Accept", "application/rss+xml, application/atom+xml, application/xml, text/xml")
    req.add_header("User-Agent", USER_AGENT)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return parse_feed(resp.read())
    except urllib.error.HTTPError as exc:
        raise RSSError(f"GET {url} -> HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RSSError(f"GET {url} failed: {exc.reason}") from exc
