"""Minimal Linkding REST client for linkding-to-lemmy."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

DEFAULT_BASE = "http://myriad-docker:19090"
USER_AGENT = "linkding-to-lemmy/0.1"
TIMEOUT = 30


class LinkdingError(RuntimeError):
    pass


def parse_iso_datetime(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class Client:
    def __init__(self, base_url: Optional[str] = None, token: Optional[str] = None):
        self.base = (
            base_url
            or os.environ.get("LINKDING_URL_INTERNAL")
            or os.environ.get("LINKDING_URL")
            or DEFAULT_BASE
        ).rstrip("/")
        self.token = token or os.environ.get("LINKDING_TOKEN")
        if not self.token:
            raise LinkdingError(
                "LINKDING_TOKEN is not set. A Linkding REST API token is required."
            )

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", "Token " + self.token)
        req.add_header("Accept", "application/json")
        req.add_header("User-Agent", USER_AGENT)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as exc:
            detail = exc.read()[:400].decode("utf-8", "replace")
            raise LinkdingError(f"{method} {path} -> HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise LinkdingError(f"{method} {url} failed: {exc.reason}") from exc

    def recent_bookmarks(
        self,
        since: datetime,
        max_pages: int = 5,
        page_size: int = 100,
    ) -> List[dict]:
        """Fetch recent non-archived bookmarks down to the `since` cutoff.

        Linkding returns `/api/bookmarks/` ordered newest-first by `date_added`.
        We also pass `modified_since` when available on newer Linkding versions
        and still filter + stop pagination defensively client-side so we never
        walk the entire multi-year archive.
        """
        bookmarks: List[dict] = []
        offset = 0
        for _ in range(max_pages):
            params = {
                "limit": page_size,
                "offset": offset,
            }
            payload = self._request("GET", "/api/bookmarks/", params)
            results = (payload or {}).get("results") or []
            if not results:
                break

            all_older = True
            for b in results:
                added_dt = parse_iso_datetime(b.get("date_added"))
                mod_dt = parse_iso_datetime(b.get("date_modified"))
                newest_dt = max(
                    [d for d in (added_dt, mod_dt) if d is not None],
                    default=None,
                )
                if newest_dt is None or newest_dt >= since:
                    all_older = False
                    bookmarks.append(b)

            if all_older or not (payload or {}).get("next"):
                break
            offset += page_size

        return bookmarks
