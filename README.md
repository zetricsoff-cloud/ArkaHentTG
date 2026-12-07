# ArkaHentTG

Telegram bot that finds and republishes NSFW Arknights artwork from configured
sources. It checks sources at startup, polls Yande.re every 10 minutes, and
checks other configured sources hourly. New items are tracked in SQLite and
sent in media groups of at most 10 items.

## NSFW and age filters

Only items with an explicit NSFW signal are accepted:

- Booru sources must label the post `explicit` (`rating=e`).
- Reddit posts must have `over_18=true`.
- Pinterest pins must have an NSFW/sensitive flag.
- X posts must have `possibly_sensitive=true`.
- RSS/Atom entries must include an NSFW marker such as `NSFW`, `explicit`,
  `hentai`, `porn`, `nude`, or `R18` in the title or tags.

Items tagged with terms such as `loli`, `shota`, `underage`, `child`, `kid`,
`toddler`, `teen`, `high school`, `17 years old`, `cub`, `preteen`, `jailbait`,
or `aged down` are rejected. Posts tagged as furry/anthro/kemono or with
male-character tags such as `male`, `1boy`, `yaoi`, or `bara`, and futanari
tags such as `futanari` or `futa` are also rejected. These checks rely on source
metadata and text; they cannot verify an image or catch missing or misleading
labels. Review the channel manually and use adult-only sources and characters.
Restrict the Telegram channel to adults and apply the platform's sensitive
content settings where available.

## Sources

- **Yande.re** — enabled by default; searches Arknights posts rated explicit,
  checks the rolling last 30 days, and polls every 10 minutes.
- **Danbooru** — enabled by default; [JSON API](https://danbooru.donmai.us/wiki_pages/help%3Aapi),
  explicit rating, and last-30-day pagination. Set `DANBOORU_USER_ID` to
  identify the bot to the API; optional account credentials are supported.
- **Gelbooru** — DAPI JSON search, explicit rating, and last-30-day pagination.
  Requires `GELBOORU_USER_ID` and `GELBOORU_API_KEY`; enabled automatically
  when both are set.
- **Rule34.xxx** — DAPI JSON search, explicit rating, and last-30-day
  pagination. Requires `RULE34_USER_ID` and `RULE34_API_KEY`; enabled
  automatically when both are set. Its API terms prohibit advertisements and
  paywalls in apps that serve its content.
- **Konachan** — JSON API with explicit-rating filtering and last-30-day
  pagination. Disabled by default because the API returned HTTP 403 during a
  connectivity check; set `KONACHAN_ENABLED=true` only if your host can access
  it.
- **e621** — optional; requires an account with API access enabled and its
  username/API key. See the [API documentation](https://e621.net/help/api).
  This source is furry-focused and may have fewer Arknights results.
- **Safebooru** — optional public DAPI; disabled by default. Only posts with
  `rating=e` can pass the filter.
- **Reddit** — official Data API with OAuth app credentials; searches only the
  configured subreddits and accepts only posts marked NSFW.
- **Pinterest** — official API v5 pin search; requires an access token and an
  NSFW/sensitive flag on each result.
- **X** — official API v2 recent search; requires a bearer token and accepts
  only posts marked sensitive.
- **RSS/Atom** — optional URL configured by `ART_FEED_URL`; an explicit NSFW
  marker in the title or tags is required.
- **Pixiv** — direct search/scraping is not implemented. Use an authorized
  official feed only; unofficial APIs are not used.

The booru APIs are queried at a conservative rate and paginated through recent
posts (up to 30 pages per source) to find matching explicit-rated items from
the last 30 days. API availability, quotas, authentication, and content
policies depend on each platform's current terms. The bot does not bypass
access controls or limits.

## Reposting

`REPOST_ALLOWED_SOURCES` controls source-wide reposting. Set it to `all` or
list selected sources (`safebooru`, `yandere`, `danbooru`, `gelbooru`,
`rule34`, `konachan`, `e621`, `reddit`, `pinterest`, `x`, `feed`). Public API
access does not grant permission to repost; configure this only for sources
and works you are authorized to republish. Captions include the source link
and artist attribution when available.

Images are buffered in memory and uploaded to Telegram (maximum 10 MB per
image). Direct MP4 videos from supported feeds and sources are also uploaded
as Telegram videos, with the same 10 MB per-file limit. Invalid, unsupported,
or oversized media are skipped without interrupting other posts. Video URLs
are accepted from RSS/Atom enclosures, booru and Yande.re posts, NSFW Reddit
posts, and sensitive X posts when the source provides a direct MP4 variant.
The same media URL is de-duplicated across sources and sent only once.

## Setup

1. Create a Telegram bot with BotFather, add it to the destination channel, and
   grant permission to post. Restrict the channel to adults.
2. Use Python 3.10+ and install dependencies:

   ```sh
   python3 -m venv .venv
   . .venv/bin/activate
   pip install -r requirements.txt
   ```

3. Configure the environment. `.env.example` is a reference only; the bot does
   not load `.env` automatically.

   ```sh
   export TELEGRAM_BOT_TOKEN="..."
   export TELEGRAM_CHANNEL="@your_channel"
   export REPOST_ALLOWED_SOURCES="all"
   python bot.py
   ```

   Yande.re and Danbooru are enabled by default. Gelbooru and Rule34.xxx
   activate when their credentials are configured. e621 requires
   `E621_ENABLED=true`, `E621_USERNAME`, and `E621_API_KEY`. Konachan and
   Safebooru are disabled by default. Configure optional source credentials
   and settings in `.env.example`. Reddit requires OAuth credentials and
   `REDDIT_SUBREDDITS`.

Keep bot and API credentials private. If a token is exposed, revoke it with
the provider and replace it in the runtime environment.

## Tests

```sh
python3 -m unittest discover -s tests
```
