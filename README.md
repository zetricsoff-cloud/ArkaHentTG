# ArkaHentTG

Telegram bot that finds and republishes NSFW Arknights artwork from configured
sources. It checks sources at startup, polls Yande.re every 10 minutes, and
checks other configured sources hourly. New items are tracked in SQLite and
sent in media groups of at most 10 images.

## NSFW and age filters

Only items with an explicit NSFW signal are accepted:

- Booru sources must label the post `explicit` (`rating=e`).
- Reddit posts must have `over_18=true`.
- Pinterest pins must have an NSFW/sensitive flag.
- X posts must have `possibly_sensitive=true`.
- RSS/Atom entries must include an NSFW marker such as `NSFW`, `explicit`,
  `hentai`, `porn`, `nude`, or `R18` in the title or tags.

Items tagged with terms such as `loli`, `shota`, `underage`, `child`, `teen`,
`high school`, `17 years old`, `cub`, `preteen`, `jailbait`, or `aged down` are
rejected. These checks rely on source metadata and text; they cannot verify an
image or catch missing/misleading labels. Review the channel manually and use
adult-only sources and characters.
Restrict the Telegram channel to adults and apply the platform's sensitive
content settings where available.

## Sources

- **Yande.re** — enabled by default; searches Arknights posts rated explicit,
  checks the rolling last 30 days, and polls every 10 minutes.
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

API access, quotas, pricing, and content policies depend on each platform's
current terms. The bot does not bypass access controls or limits.

## Reposting

`REPOST_ALLOWED_SOURCES` controls source-wide reposting. Set it to `all` or
list selected sources (`safebooru`, `yandere`, `reddit`, `pinterest`, `x`,
`feed`). Public API access does not grant permission to repost; configure this
only for sources and works you are authorized to republish. Captions include
the source link and artist attribution when available.

Images are buffered in memory and uploaded to Telegram (maximum 10 MB per
image). Invalid or unsupported image URLs are skipped without interrupting
other posts.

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

   Yande.re is enabled by default. To enable Safebooru only if it provides
   explicit-rated results, set `SAFEBOORU_ENABLED=true`. Configure optional
   source credentials and settings in `.env.example`. Reddit requires OAuth
   credentials and `REDDIT_SUBREDDITS`.

Keep bot and API credentials private. If a token is exposed, revoke it with
the provider and replace it in the runtime environment.

## Tests

```sh
python3 -m unittest discover -s tests
```
