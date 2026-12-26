# linkding-to-lemmy

Paced publisher that posts **shared Linkding bookmarks** and **new blog RSS entries** into a Lemmy community (e.g. [`!lmorchard@lemmy.world`](https://lemmy.world/c/lmorchard)).

Zero external Python dependencies (Python 3.12 stdlib only), designed to run as a one-shot job inside [`linkding-companion`](https://github.com/lmorchard/linkding-companion).

## Behaviour & Safety Guards

1. **No historical backfill on blank state:** If `LEMMY_SINCE` is unset and `LEMMY_STATE_FILE` has no `since` watermark yet, the first run initializes `since` to the current UTC timestamp and exits without posting 30k+ old bookmarks. Set `LEMMY_SINCE` (e.g. `2026-12-20T00:00:00Z`) to include recent items intentionally.
2. **Curation gate for Linkding:** Only bookmarks with `shared: true` and `is_archived: false` are eligible. Bookmark `notes` become the Lemmy post body; when `notes` is empty, `description` (or `website_description`) is used as a fallback, or posted as a bare link if all are blank (set `LEMMY_REQUIRE_NOTES=true` to require non-empty `notes`).
3. **Blog RSS excerpts:** Parses `<description>` up to `<!--more-->` (converting links/paragraphs to clean Markdown) for the Lemmy post body.
4. **Cross-source deduplication:** Normalizes URLs across both sources in `/data/lemmy-state.json` and checks the latest 25 posts in the Lemmy community so losing state won't double-post recent links.
5. **Pacing:** `LEMMY_MAX_PER_RUN` (default `2`) caps total posts per tick, and `LEMMY_LINKDING_MAX_PER_DAY` (default `8`) paces Linkding shares without delaying new blog posts.

## Configuration

| Variable | Default | Notes |
|---|---|---|
| `LINKDING_URL` / `LINKDING_URL_INTERNAL` | `http://myriad-docker:19090` | Linkding base URL |
| `LINKDING_TOKEN` | *(required if `ENABLE_LINKDING=true`)* | Linkding REST API token |
| `ENABLE_LINKDING` | `true` | Set `false` to disable Linkding source |
| `BLOG_RSS_URL` | `https://blog.lmorchard.com/index.rss` | Set empty to disable blog RSS source |
| `LEMMY_INSTANCE` | `https://lemmy.world` | Target Lemmy instance |
| `LEMMY_COMMUNITY` | `lmorchard` | Community handle (or set `LEMMY_COMMUNITY_ID`) |
| `LEMMY_USERNAME` | — | Lemmy username or email |
| `LEMMY_PASSWORD` | — | Lemmy password (or pass `LEMMY_JWT`) |
| `LEMMY_TOTP_SECRET` | — | Optional base32 TOTP secret (or `otpauth://` URI) to generate 6-digit 2FA codes |
| `LEMMY_TOTP_TOKEN` | — | Optional 6-digit 2FA code (or base32 TOTP secret) |
| `LEMMY_JWT` | — | Optional pre-issued JWT (overrides cached JWT; login JWTs are cached in `LEMMY_STATE_FILE` at `0600` and auto-refreshed on expiry) |
| `LEMMY_LANGUAGE_ID` | `37` | English (`37`) |
| `LEMMY_SINCE` | *(auto: now on first run)* | ISO-8601 cutoff timestamp |
| `LEMMY_MAX_PER_RUN` | `2` | Max posts created per run |
| `LEMMY_LINKDING_MAX_PER_DAY` | `8` | Max Linkding posts per UTC day |
| `LEMMY_EXCLUDE_TAGS` | `youtube-channel,github-star,printables` | Comma-separated excluded tags |
| `LEMMY_REQUIRE_TAGS` | *(empty)* | Optional comma-separated required tags |
| `LEMMY_REQUIRE_NOTES` | `false` | Set `true` to skip shared bookmarks without `notes` |
| `LEMMY_STATE_FILE` | `/data/lemmy-state.json` | JSON ledger (also stores `lemmy_post_url`) |
| `LEMMY_DRY_RUN` | `false` | Preview without posting or mutating state |

## CLI Flags

- `--dry-run` — preview candidate posts without posting or writing state
- `--seed` — mark all currently eligible items as posted in `LEMMY_STATE_FILE` without posting
- `--limit N` — override `LEMMY_MAX_PER_RUN` for one run

## Testing

```bash
python3 -m unittest discover -v
```
