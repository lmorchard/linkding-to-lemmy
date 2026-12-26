"""Publish shared Linkding bookmarks and new blog posts to Lemmy.

Designed to run as an hourly job in `linkding-companion`. One pass, then exit.

Key safety invariants:
  - Never backfills history on an uninitialized run: if LEMMY_SINCE is unset and
    the state file has no `since` watermark yet, initializes `since` to now
    (UTC) and records it rather than flooding Lemmy with 34k old bookmarks.
  - Linkding items must be `shared == True` and not archived. Optional
    `LEMMY_REQUIRE_NOTES=true` restricts posting to bookmarks with non-empty
    `notes`; when `notes` is empty, posts as a bare link with no body.
  - Blog posts and Linkding bookmarks share a normalized-URL ledger so posting
    a blog link via both sources never double-posts.
  - Linkding posts obey a separate daily cap (LEMMY_LINKDING_MAX_PER_DAY) while
    blog posts are not delayed behind a Linkding backlog.
"""

import argparse
import hashlib
import json
import os
import re
import sys
import urllib.parse
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import lemmy_api
import linkding
import rss_source

DEFAULT_COMMUNITY = "lmorchard"
DEFAULT_BLOG_RSS_URL = "https://blog.lmorchard.com/index.rss"
DEFAULT_STATE_FILE = "/data/lemmy-state.json"
DEFAULT_LANGUAGE_ID = 37
DEFAULT_MAX_PER_RUN = 2
DEFAULT_LINKDING_MAX_PER_DAY = 8
DEFAULT_RETRY_CEILING = 3
DEFAULT_EXCLUDE_TAGS = ("youtube-channel", "github-star", "printables")
LEMMY_TITLE_MAX_UTF16 = 200
LEMMY_BODY_MAX_UTF16 = 50000


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def env_csv(name: str, default: Tuple[str, ...] = ()) -> Set[str]:
    raw = os.environ.get(name)
    if raw is None:
        return {t.lower() for t in default if t}
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def normalize_url(url: str) -> str:
    """Canonicalize URL for cross-source deduplication."""
    if not url:
        return ""
    parsed = urllib.parse.urlsplit(url.strip())
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    return urllib.parse.urlunsplit((scheme, netloc, path, parsed.query, ""))


def truncate_utf16(text: str, limit: int) -> str:
    """Truncate text cleanly to Lemmy's UTF-16 code unit limit."""
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    out: List[str] = []
    units = 0
    ellipsis = "..."
    target = max(0, limit - len(ellipsis))
    for ch in text:
        ch_units = len(ch.encode("utf-16-le")) // 2
        if units + ch_units > target:
            break
        out.append(ch)
        units += ch_units
    return "".join(out).rstrip() + ellipsis


def clean_title(title: str, fallback_url: str = "") -> str:
    cleaned = re.sub(r"\s+", " ", (title or "")).strip()
    if len(cleaned) < 2:
        cleaned = fallback_url or "Shared link"
    return truncate_utf16(cleaned, LEMMY_TITLE_MAX_UTF16)


def clean_body(body: str) -> Optional[str]:
    text = (body or "").strip()
    if not text:
        return None
    return truncate_utf16(text, LEMMY_BODY_MAX_UTF16)


def load_state(state_file: str) -> Dict[str, Any]:
    try:
        with open(state_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("posted", {})
            data.setdefault("failures", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"posted": {}, "failures": {}}


def save_state(state_file: str, state: Dict[str, Any], dry_run: bool = False) -> None:
    if dry_run:
        return
    try:
        os.makedirs(os.path.dirname(state_file) or ".", exist_ok=True)
        tmp = state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, sort_keys=True)
        os.chmod(tmp, 0o600)
        os.replace(tmp, state_file)
    except OSError as exc:
        print(f"WARN: could not persist state to {state_file}: {exc}", file=sys.stderr)


def _hash_token(token: Optional[str]) -> str:
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def resolve_cached_jwt(
    state: Dict[str, Any],
    instance_url: str,
    username: Optional[str],
    explicit_jwt: Optional[str] = None,
) -> Optional[str]:
    auth = state.get("auth")
    if not isinstance(auth, dict):
        return explicit_jwt
    jwt = (auth.get("jwt") or "").strip()
    instance_ok = (auth.get("instance") or "").rstrip("/") == instance_url.rstrip("/")
    user_ok = not username or (auth.get("username") or "") == username
    valid_cached = bool(jwt and instance_ok and user_ok)

    if explicit_jwt:
        # If an earlier run refreshed an expired LEMMY_JWT via login(), prefer
        # the newer cached JWT until LEMMY_JWT in env actually changes.
        if valid_cached and auth.get("replaced_env_hash") == _hash_token(explicit_jwt):
            return jwt
        return explicit_jwt

    return jwt if valid_cached else None


def update_cached_jwt(
    state: Dict[str, Any],
    instance_url: str,
    username: Optional[str],
    jwt: str,
    now: datetime,
    replaced_env_jwt: Optional[str] = None,
) -> None:
    entry: Dict[str, Any] = {
        "instance": instance_url.rstrip("/"),
        "username": username or "",
        "jwt": jwt,
        "updated_at": now.isoformat().replace("+00:00", "Z"),
    }
    if replaced_env_jwt and jwt != replaced_env_jwt:
        entry["replaced_env_hash"] = _hash_token(replaced_env_jwt)
    state["auth"] = entry


def resolve_since(
    env_since: Optional[str],
    state: Dict[str, Any],
    now: datetime,
) -> Tuple[datetime, bool]:
    """Return (since_dt, initialized_fresh) with safe no-backfill default."""
    if env_since:
        parsed = linkding.parse_iso_datetime(env_since)
        if parsed is None:
            raise ValueError(f"Invalid LEMMY_SINCE timestamp: {env_since!r}")
        return parsed, False
    existing = linkding.parse_iso_datetime(state.get("since"))
    if existing is not None:
        return existing, False
    state["since"] = now.isoformat().replace("+00:00", "Z")
    return now, True


def count_linkding_posts_today(state: Dict[str, Any], now: datetime) -> int:
    today = now.date().isoformat()
    count = 0
    for entry in (state.get("posted") or {}).values():
        if entry.get("source") != "linkding":
            continue
        posted_at = entry.get("posted_at") or ""
        if posted_at.startswith(today):
            count += 1
    return count


def select_linkding_candidates(
    bookmarks: List[dict],
    since: datetime,
    exclude_tags: Set[str],
    require_tags: Set[str],
    require_notes: bool = False,
) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    for b in bookmarks:
        if not b.get("shared", False):
            continue
        if b.get("is_archived", False):
            continue
        notes = (b.get("notes") or "").strip()
        if require_notes and not notes:
            continue
        url = (b.get("url") or "").strip()
        if not url:
            continue

        tags = [str(t).strip() for t in (b.get("tag_names") or []) if str(t).strip()]
        lower_tags = {t.lower() for t in tags}
        if exclude_tags and (lower_tags & exclude_tags):
            continue
        if require_tags and not (lower_tags & require_tags):
            continue

        added_dt = linkding.parse_iso_datetime(b.get("date_added"))
        mod_dt = linkding.parse_iso_datetime(b.get("date_modified"))
        # Require either newly added since cutoff, or modified since cutoff while
        # avoiding ancient bookmarks unless added_since wasn't set? Wait: if a user
        # adds notes to a bookmark added earlier, date_added might be slightly
        # older than `since` while date_modified is >= `since`. Keep it tight:
        # require date_added >= since OR (date_modified >= since and notes present).
        # Wait: if an old 2022 bookmark gets a tag edit, we do NOT want to post it!
        # Checking date_added >= since is the safest default.
        if added_dt is None or added_dt < since:
            continue

        title = clean_title(b.get("title") or b.get("website_title") or "", url)
        body_text = (
            notes
            or (b.get("description") or "").strip()
            or (b.get("website_description") or "").strip()
        )
        candidates.append(
            {
                "source": "linkding",
                "url": url,
                "norm_url": normalize_url(url),
                "title": title,
                "body": clean_body(body_text),
                "timestamp": added_dt,
                "tags": tags,
            }
        )

    candidates.sort(key=lambda c: c["timestamp"], reverse=True)
    return candidates


def select_blog_candidates(
    feed_items: List[Dict[str, Any]],
    since: datetime,
) -> List[Dict[str, Any]]:
    candidates: List[Dict[str, Any]] = []
    for item in feed_items:
        pub_dt = item.get("published_at")
        if pub_dt is None or pub_dt < since:
            continue
        url = (item.get("url") or "").strip()
        if not url:
            continue
        candidates.append(
            {
                "source": "blog",
                "url": url,
                "norm_url": normalize_url(url),
                "title": clean_title(item.get("title") or "", url),
                "body": clean_body(item.get("excerpt") or ""),
                "timestamp": pub_dt,
                "tags": item.get("tags") or [],
            }
        )
    candidates.sort(key=lambda c: c["timestamp"], reverse=True)
    return candidates


def run_sync(
    *,
    dry_run: bool = False,
    seed: bool = False,
    max_per_run: Optional[int] = None,
    now: Optional[datetime] = None,
    ld_client: Optional[linkding.Client] = None,
    lemmy_client: Optional[lemmy_api.Client] = None,
    blog_items_override: Optional[List[Dict[str, Any]]] = None,
    bookmarks_override: Optional[List[dict]] = None,
) -> int:
    now = now or datetime.now(timezone.utc)
    state_file = os.environ.get("LEMMY_STATE_FILE", DEFAULT_STATE_FILE)
    state = load_state(state_file)

    since, initialized_fresh = resolve_since(os.environ.get("LEMMY_SINCE"), state, now)
    if initialized_fresh:
        print(
            f"Initialized state watermark `since` to {state['since']} "
            "(no historical backfill; set LEMMY_SINCE to override)"
        )
        save_state(state_file, state, dry_run=dry_run)

    per_run_cap = (
        max_per_run
        if max_per_run is not None
        else int(os.environ.get("LEMMY_MAX_PER_RUN", str(DEFAULT_MAX_PER_RUN)))
    )
    ld_daily_cap = int(
        os.environ.get("LEMMY_LINKDING_MAX_PER_DAY", str(DEFAULT_LINKDING_MAX_PER_DAY))
    )
    retry_ceiling = int(
        os.environ.get("LEMMY_RETRY_CEILING", str(DEFAULT_RETRY_CEILING))
    )
    language_id = int(os.environ.get("LEMMY_LANGUAGE_ID", str(DEFAULT_LANGUAGE_ID)))

    exclude_tags = env_csv("LEMMY_EXCLUDE_TAGS", DEFAULT_EXCLUDE_TAGS)
    require_tags = env_csv("LEMMY_REQUIRE_TAGS", ())
    require_notes = env_bool("LEMMY_REQUIRE_NOTES", False)

    blog_rss_url = os.environ.get("BLOG_RSS_URL", DEFAULT_BLOG_RSS_URL).strip()
    enable_linkding = env_bool("ENABLE_LINKDING", True)

    all_candidates: List[Dict[str, Any]] = []

    if blog_rss_url:
        feed_items = (
            blog_items_override
            if blog_items_override is not None
            else rss_source.fetch_feed(blog_rss_url)
        )
        blog_cands = select_blog_candidates(feed_items, since)
        print(f"blog: {len(blog_cands)} item(s) since {since.isoformat()}")
        all_candidates.extend(blog_cands)

    if enable_linkding:
        if bookmarks_override is not None:
            bookmarks = bookmarks_override
        else:
            client = ld_client or linkding.Client()
            bookmarks = client.recent_bookmarks(since=since)
        ld_cands = select_linkding_candidates(
            bookmarks, since, exclude_tags, require_tags, require_notes=require_notes
        )
        notes_label = " with notes" if require_notes else ""
        print(f"linkding: {len(ld_cands)} shared bookmark(s){notes_label} since {since.isoformat()}")
        all_candidates.extend(ld_cands)

    posted_map: Dict[str, Any] = state["posted"]
    failures_map: Dict[str, Any] = state["failures"]

    # Deduplicate across blog + Linkding by normalized URL (blog wins because it
    # was appended first).
    pending: List[Dict[str, Any]] = []
    seen_batch: Set[str] = set()
    for cand in all_candidates:
        norm = cand["norm_url"]
        if not norm or norm in seen_batch or norm in posted_map:
            continue
        if failures_map.get(norm, 0) >= retry_ceiling:
            continue
        seen_batch.add(norm)
        pending.append(cand)

    if not pending:
        print("nothing new to post")
        return 0

    if seed:
        for cand in pending:
            posted_map[cand["norm_url"]] = {
                "source": cand["source"],
                "title": cand["title"],
                "url": cand["url"],
                "seeded": True,
                "posted_at": now.isoformat().replace("+00:00", "Z"),
            }
            failures_map.pop(cand["norm_url"], None)
        save_state(state_file, state, dry_run=dry_run)
        print(f"seeded {len(pending)} item(s) into {state_file}")
        return 0

    explicit_jwt = os.environ.get("LEMMY_JWT", "").strip() or None
    target_instance = (os.environ.get("LEMMY_INSTANCE") or lemmy_api.DEFAULT_INSTANCE).rstrip("/")
    target_user = os.environ.get("LEMMY_USERNAME") or None
    if lemmy_client is not None:
        lm = lemmy_client
    else:
        effective_jwt = resolve_cached_jwt(
            state,
            target_instance,
            target_user,
            explicit_jwt=explicit_jwt,
        )
        lm = lemmy_api.Client(
            instance_url=target_instance,
            username=target_user,
            jwt=effective_jwt,
        )
    community_id_raw = os.environ.get("LEMMY_COMMUNITY_ID", "").strip()
    community_name = os.environ.get("LEMMY_COMMUNITY", DEFAULT_COMMUNITY).strip()
    community_id = (
        int(community_id_raw)
        if community_id_raw
        else lm.resolve_community_id(community_name)
    )

    # Also inspect recent community posts on Lemmy so losing state.json doesn't
    # immediately double-post recent entries.
    remote_urls = {
        normalize_url(u)
        for u in lm.recent_community_urls(community_id, limit=25)
    }

    ld_today = count_linkding_posts_today(state, now)
    posted_count = 0
    skipped_remote = 0
    deferred_cap = 0
    failed_count = 0

    for cand in pending:
        norm = cand["norm_url"]
        if norm in remote_urls:
            print(f"ALREADY ON LEMMY ({cand['source']}): {cand['title']} ({cand['url']})")
            posted_map[norm] = {
                "source": cand["source"],
                "title": cand["title"],
                "url": cand["url"],
                "detected_remote": True,
                "posted_at": now.isoformat().replace("+00:00", "Z"),
            }
            failures_map.pop(norm, None)
            skipped_remote += 1
            continue

        if posted_count >= per_run_cap:
            deferred_cap += 1
            continue

        if cand["source"] == "linkding" and ld_today >= ld_daily_cap:
            deferred_cap += 1
            continue

        if dry_run:
            print(
                f"DRY-RUN [{cand['source']}] -> !{community_name}: "
                f"{cand['title']} ({cand['url']})"
            )
            posted_count += 1
            if cand["source"] == "linkding":
                ld_today += 1
            continue

        try:
            res = lm.create_post(
                community_id=community_id,
                name=cand["title"],
                url=cand["url"],
                body=cand["body"],
                language_id=language_id,
            )
        except lemmy_api.LemmyAuthError:
            # Credential trouble is global — drop any stale cached token and abort
            # without marking items failed.
            state.pop("auth", None)
            save_state(state_file, state, dry_run=dry_run)
            raise
        except lemmy_api.LemmyError as exc:
            attempts = failures_map.get(norm, 0) + 1
            failures_map[norm] = attempts
            failed_count += 1
            print(
                f"ERROR posting {cand['url']} (attempt {attempts}/{retry_ceiling}): {exc}",
                file=sys.stderr,
            )
            continue

        print(
            f"POSTED [{cand['source']}] {cand['title']} -> {res.get('post_url')}"
        )
        posted_map[norm] = {
            "source": cand["source"],
            "title": cand["title"],
            "url": cand["url"],
            "lemmy_post_id": res.get("post_id"),
            "lemmy_post_url": res.get("post_url"),
            "posted_at": now.isoformat().replace("+00:00", "Z"),
        }
        failures_map.pop(norm, None)
        remote_urls.add(norm)
        posted_count += 1
        if cand["source"] == "linkding":
            ld_today += 1

    lm_jwt = getattr(lm, "jwt", None)
    if lm_jwt and (not explicit_jwt or getattr(lm, "logged_in_this_run", False)):
        update_cached_jwt(
            state,
            getattr(lm, "base", target_instance),
            getattr(lm, "username", target_user),
            lm_jwt,
            now,
            replaced_env_jwt=explicit_jwt,
        )

    save_state(state_file, state, dry_run=dry_run)
    print(
        f"--- posted={posted_count} already_remote={skipped_remote} "
        f"failed={failed_count} deferred={deferred_cap} ---"
    )
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Auto-post shared Linkding notes and blog RSS entries to Lemmy."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=env_bool("LEMMY_DRY_RUN", False),
        help="Log what would be posted without creating Lemmy posts or writing state.",
    )
    parser.add_argument(
        "--seed",
        action="store_true",
        help="Mark all currently eligible items as already posted without posting.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Override LEMMY_MAX_PER_RUN for this invocation.",
    )
    args = parser.parse_args(argv)
    return run_sync(dry_run=args.dry_run, seed=args.seed, max_per_run=args.limit)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except lemmy_api.LemmyAuthError as exc:
        print(f"AUTH ERROR (aborting): {exc}", file=sys.stderr)
        sys.exit(3)
    except (linkding.LinkdingError, rss_source.RSSError, lemmy_api.LemmyError, ValueError) as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        sys.exit(1)
