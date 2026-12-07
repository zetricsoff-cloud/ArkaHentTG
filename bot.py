import asyncio
import calendar
import hashlib
import json
import logging
import os
import random
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import feedparser
import httpx
from telegram.error import TelegramError
from telegram import InputFile, InputMediaPhoto
from telegram.ext import Application, ContextTypes

logger = logging.getLogger(__name__)
POST_INTERVAL_SECONDS = 60 * 60
YANDERE_POLL_INTERVAL_SECONDS = 10 * 60
YANDERE_LOOKBACK_DAYS = 30
YANDERE_PAGE_SIZE = 100
MAX_MEDIA_GROUP_SIZE = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024
NSFW_CONTENT_TERMS = re.compile(
    r"\b(?:nsfw|explicit|hentai|porn|nude|nudity|naked|topless|bottomless|"
    r"uncensored|r-?18)\b",
    re.I,
)
BLOCKED_AGE_TERMS = re.compile(
    r"\b(?:loli(?:con)?|shota(?:con)?|underage|minors?|child(?:ren)?|cub|"
    r"preteen|teen(?:age|ager)?|jailbait|aged\s+down|age\s+regression|"
    r"young\s+(?:girl|boy|woman|man)|school\s*(?:girl|boy)|high\s+school|"
    r"(?:[0-9]|1[0-7])\s*(?:years?\s+old|yo|y/o))\b",
    re.I,
)


@dataclass(frozen=True)
class Config:
    token: str
    channel: str
    database_path: Path
    repost_allowed_sources: frozenset[str]
    feed_url: str | None
    safebooru_enabled: bool
    yandere_enabled: bool
    reddit_client_id: str | None
    reddit_client_secret: str | None
    reddit_subreddits: tuple[str, ...]
    reddit_user_agent: str
    pinterest_access_token: str | None
    x_bearer_token: str | None

    @classmethod
    def from_env(cls) -> "Config":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        channel = os.environ.get("TELEGRAM_CHANNEL", "").strip()
        if not token or not channel:
            missing = [
                name
                for name, value in (
                    ("TELEGRAM_BOT_TOKEN", token),
                    ("TELEGRAM_CHANNEL", channel),
                )
                if not value
            ]
            raise ValueError(f"Missing required environment variables: {', '.join(missing)}")

        feed_url = os.environ.get("ART_FEED_URL", "").strip() or None
        if feed_url and not _is_http_url(feed_url):
            raise ValueError("ART_FEED_URL must be an http or https URL")

        reddit_client_id = os.environ.get("REDDIT_CLIENT_ID", "").strip() or None
        reddit_client_secret = os.environ.get("REDDIT_CLIENT_SECRET", "").strip() or None
        reddit_subreddits = tuple(
            re.sub(r"^r/", "", name.strip(), flags=re.IGNORECASE)
            for name in os.environ.get("REDDIT_SUBREDDITS", "").split(",")
            if name.strip()
        )
        if any(not re.fullmatch(r"[A-Za-z0-9_]{2,21}", name) for name in reddit_subreddits):
            raise ValueError("REDDIT_SUBREDDITS must contain comma-separated subreddit names")
        if bool(reddit_client_id) != bool(reddit_client_secret):
            raise ValueError("Set both REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET")
        if reddit_subreddits and not (reddit_client_id and reddit_client_secret):
            raise ValueError("REDDIT_SUBREDDITS requires Reddit API credentials")
        if (reddit_client_id or reddit_client_secret) and not reddit_subreddits:
            raise ValueError("Set REDDIT_SUBREDDITS when configuring Reddit API credentials")

        pinterest_access_token = os.environ.get("PINTEREST_ACCESS_TOKEN", "").strip() or None
        x_bearer_token = os.environ.get("X_BEARER_TOKEN", "").strip() or None
        safebooru_enabled = os.environ.get("SAFEBOORU_ENABLED", "false").strip().casefold() in {
            "1", "true", "yes", "on",
        }
        yandere_enabled = os.environ.get("YANDERE_ENABLED", "true").strip().casefold() in {
            "1", "true", "yes", "on",
        }
        sources_configured = any(
            (
                feed_url,
                safebooru_enabled,
                yandere_enabled,
                reddit_subreddits,
                pinterest_access_token,
                x_bearer_token,
            )
        )
        if not sources_configured:
            raise ValueError(
                "Configure at least one source: ART_FEED_URL, SAFEBOORU_ENABLED, YANDERE_ENABLED, "
                "REDDIT_SUBREDDITS, PINTEREST_ACCESS_TOKEN, or X_BEARER_TOKEN"
            )

        allowed_sources = frozenset(
            entry.strip().casefold()
            for entry in os.environ.get("REPOST_ALLOWED_SOURCES", "all").split(",")
            if entry.strip()
        )
        valid_sources = {"all", "safebooru", "yandere", "reddit", "pinterest", "x", "feed"}
        invalid_sources = allowed_sources - valid_sources
        if invalid_sources:
            raise ValueError(
                "Unknown REPOST_ALLOWED_SOURCES: " + ", ".join(sorted(invalid_sources))
            )
        if not allowed_sources:
            logger.warning(
                "No source-wide repost permissions configured; set "
                "REPOST_ALLOWED_SOURCES only for sources that explicitly permit reposting"
            )

        return cls(
            token=token,
            channel=channel,
            database_path=Path(os.environ.get("DATABASE_PATH", "bot.sqlite3")),
            repost_allowed_sources=allowed_sources,
            feed_url=feed_url,
            safebooru_enabled=safebooru_enabled,
            yandere_enabled=yandere_enabled,
            reddit_client_id=reddit_client_id,
            reddit_client_secret=reddit_client_secret,
            reddit_subreddits=reddit_subreddits,
            reddit_user_agent=os.environ.get(
                "REDDIT_USER_AGENT", "ArkaHentTG/1.0 (hourly art channel bot)"
            ).strip(),
            pinterest_access_token=pinterest_access_token,
            x_bearer_token=x_bearer_token,
        )


@dataclass(frozen=True)
class FeedItem:
    key: str
    source: str
    title: str
    image_url: str
    source_url: str
    creator: str
    nsfw: bool
    published: float


def _is_http_url(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _item(
    source: str,
    item_id: str,
    title: str,
    image_url: str,
    source_url: str,
    creator: str,
    *,
    nsfw: bool = False,
    searchable_text: str = "",
    published: float = 0.0,
) -> FeedItem | None:
    title = title.strip()
    creator = creator.strip().lstrip("@")
    if "arknights" not in f"{title} {searchable_text}".casefold():
        return None
    normalized_text = re.sub(r"[_-]+", " ", f"{title} {searchable_text}")
    if not nsfw or BLOCKED_AGE_TERMS.search(normalized_text):
        return None
    if not _is_http_url(image_url) or not _is_http_url(source_url):
        return None

    unique_id = item_id.strip() or source_url
    key = hashlib.sha256(f"{source}:{unique_id}".encode("utf-8")).hexdigest()
    return FeedItem(
        key, source, title or "Arknights art", image_url, source_url, creator, True, published
    )


def _published_timestamp(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, time.struct_time):
        return float(calendar.timegm(value))
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            published = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            try:
                published = datetime.strptime(str(value), "%a %b %d %H:%M:%S %z %Y")
            except ValueError:
                return 0.0
        if published.tzinfo is None:
            published = published.replace(tzinfo=timezone.utc)
        return published.timestamp()


def _is_repost_permitted(item: FeedItem, config: Config) -> bool:
    return (
        "all" in config.repost_allowed_sources
        or item.source.casefold() in config.repost_allowed_sources
    )


def _feed_item(entry: feedparser.FeedParserDict) -> FeedItem | None:
    title = str(entry.get("title", "")).strip()
    tags = " ".join(
        str(tag.get("term", "")) + " " + str(tag.get("label", ""))
        for tag in entry.get("tags", [])
    )
    summary = str(entry.get("summary", ""))
    searchable_text = f"{tags} {summary}"
    if not NSFW_CONTENT_TERMS.search(re.sub(r"[_-]+", " ", f"{title} {tags}")):
        return None

    image_url = ""
    for media in entry.get("media_content", []):
        url = str(media.get("url", ""))
        media_type = str(media.get("type", ""))
        if url and _is_http_url(url) and (
            media_type.startswith("image/") or media.get("medium") == "image"
        ):
            image_url = url
            break
    if not image_url:
        for media in entry.get("media_thumbnail", []):
            url = str(media.get("url", ""))
            if url and _is_http_url(url):
                image_url = url
                break
    if not image_url:
        for link in entry.get("links", []):
            url = str(link.get("href", ""))
            if (
                link.get("rel") == "enclosure"
                and str(link.get("type", "")).startswith("image/")
                and _is_http_url(url)
            ):
                image_url = url
                break

    return _item(
        "feed",
        str(entry.get("id", "")),
        title,
        image_url,
        str(entry.get("link", "")),
        str(entry.get("author", "")),
        nsfw=True,
        searchable_text=searchable_text,
        published=_published_timestamp(
            entry.get("published_parsed") or entry.get("updated_parsed")
        ),
    )


def _booru_item(post: dict[str, Any]) -> FeedItem | None:
    rating = str(post.get("rating", "")).casefold()
    if rating != "e":
        return None
    tags = str(post.get("tags", ""))
    artist_tag = next((tag for tag in tags.split() if tag.casefold().startswith("artist:")), "")
    creator = artist_tag[len("artist:"):] if artist_tag else ""
    image_url = str(post.get("sample_url") or post.get("jpeg_url") or post.get("file_url") or "")
    if not image_url and post.get("base_url") and post.get("image"):
        image_url = (
            f"{str(post['base_url']).rstrip('/')}/"
            f"{str(post.get('directory', '')).strip('/')}/{str(post['image']).lstrip('/')}"
        )
    post_id = str(post.get("id", ""))
    return _item(
        "safebooru",
        post_id,
        f"Arknights art: {creator}",
        image_url,
        f"https://safebooru.org/index.php?page=post&s=view&id={post_id}",
        creator,
        nsfw=True,
        searchable_text=tags,
        published=_published_timestamp(post.get("created_at")),
    )


def _parse_safebooru_posts(content: bytes) -> list[dict[str, Any]]:
    body = content.decode("utf-8-sig").strip()
    if not body:
        raise ValueError("Safebooru returned an empty response")

    if body.startswith("["):
        posts = json.loads(body)
        if not isinstance(posts, list):
            raise ValueError("Safebooru JSON response is not a post list")
        return [post for post in posts if isinstance(post, dict)]

    try:
        root = ElementTree.fromstring(body)
    except ElementTree.ParseError as error:
        raise ValueError("Safebooru returned neither valid JSON nor XML") from error

    if root.tag == "error":
        raise ValueError(f"Safebooru API error: {root.text or 'unspecified error'}")
    if root.tag != "posts":
        raise ValueError(f"Unexpected Safebooru XML root: {root.tag}")
    return [post.attrib for post in root.findall("post")]


def _yandere_item(post: dict[str, Any]) -> FeedItem | None:
    if str(post.get("rating", "")).casefold() != "e":
        return None

    tags = str(post.get("tags", ""))
    artist_tag = next(
        (tag for tag in tags.split() if tag.casefold().startswith("artist:")),
        "",
    )
    creator = artist_tag[len("artist:"):] if artist_tag else str(post.get("author", ""))
    post_id = str(post.get("id", ""))
    source_url = str(post.get("source", "")).strip()
    if not _is_http_url(source_url):
        source_url = f"https://yande.re/post/show/{post_id}"

    return _item(
        "yandere",
        post_id,
        "Arknights art",
        str(post.get("jpeg_url") or post.get("sample_url") or post.get("file_url") or ""),
        source_url,
        creator,
        nsfw=True,
        searchable_text=tags,
        published=_published_timestamp(post.get("created_at")),
    )


def _reddit_item(post: dict[str, Any]) -> FeedItem | None:
    if post.get("over_18") is not True or post.get("is_gallery") or post.get("is_video"):
        return None
    image_url = str(post.get("url_overridden_by_dest", ""))
    if not re.search(r"\.(?:jpe?g|png|webp)(?:$|\?)", image_url, re.I):
        previews = post.get("preview", {}).get("images", [])
        if previews:
            image_url = str(
                previews[0].get("source", {}).get("url", "")
            ).replace("&amp;", "&")

    permalink = str(post.get("permalink", ""))
    source_url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else permalink
    return _item(
        "reddit",
        str(post.get("id", "")),
        str(post.get("title", "")),
        image_url,
        source_url,
        str(post.get("author", "")),
        nsfw=True,
        searchable_text=f"{post.get('selftext', '')} {post.get('subreddit', '')}",
        published=_published_timestamp(post.get("created_utc")),
    )


def _x_items(response: dict[str, Any]) -> list[FeedItem]:
    users = {
        str(user.get("id", "")): str(user.get("username", ""))
        for user in response.get("includes", {}).get("users", [])
    }
    media_by_key = {
        str(media.get("media_key", "")): media
        for media in response.get("includes", {}).get("media", [])
    }
    items = []
    for post in response.get("data", []):
        if post.get("possibly_sensitive") is not True:
            continue
        username = users.get(str(post.get("author_id", "")), "")
        post_id = str(post.get("id", ""))
        for media_key in post.get("attachments", {}).get("media_keys", []):
            media = media_by_key.get(str(media_key), {})
            if media.get("type") != "photo":
                continue
            item = _item(
                "x",
                post_id,
                str(post.get("text", "")),
                str(media.get("url", media.get("preview_image_url", ""))),
                f"https://x.com/{username}/status/{post_id}",
                username,
                nsfw=True,
                searchable_text=str(post.get("text", "")),
                published=_published_timestamp(post.get("created_at")),
            )
            if item:
                items.append(item)
                break
    return items


def _pinterest_items(response: dict[str, Any]) -> list[FeedItem]:
    items = []
    for pin in response.get("items", []):
        images = pin.get("media", {}).get("images", pin.get("images", {}))
        image_url = ""
        if isinstance(images, dict):
            image_url = next(
                (
                    str(image.get("url", ""))
                    for image in images.values()
                    if isinstance(image, dict) and image.get("url")
                ),
                "",
            )
        owner = pin.get("board_owner", "")
        creator = str(owner.get("id", owner.get("username", ""))) if isinstance(owner, dict) else str(owner)
        pin_id = str(pin.get("id", ""))
        searchable_text = " ".join(
            str(pin.get(field, ""))
            for field in ("title", "description", "alt_text")
        )
        item = _item(
            "pinterest",
            pin_id,
            str(pin.get("title", "")),
            image_url,
            f"https://www.pinterest.com/pin/{pin_id}/",
            creator,
            nsfw=pin.get("is_nsfw") is True or pin.get("sensitive") is True,
            searchable_text=searchable_text,
            published=_published_timestamp(pin.get("created_at")),
        )
        if item:
            items.append(item)
    return items


async def _fetch_feed(client: httpx.AsyncClient, feed_url: str) -> list[FeedItem]:
    response = await client.get(feed_url)
    response.raise_for_status()
    feed = feedparser.parse(response.content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"Could not parse art feed: {feed.bozo_exception}")
    return [item for entry in feed.entries if (item := _feed_item(entry)) is not None]


async def _fetch_safebooru(client: httpx.AsyncClient) -> list[FeedItem]:
    response = await client.get(
        "https://safebooru.org/index.php",
        params={"page": "dapi", "s": "post", "q": "index",
                "limit": "1000", "tags": "arknights rating:e sort:id:desc"},
    )
    response.raise_for_status()
    posts = _parse_safebooru_posts(response.content)
    return [item for post in posts if isinstance(post, dict) and (item := _booru_item(post))]


async def _fetch_yandere_last_30_days(
    client: httpx.AsyncClient,
    now: datetime | None = None,
) -> list[FeedItem]:
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_timestamp = now.timestamp()
    cutoff = now_timestamp - YANDERE_LOOKBACK_DAYS * 24 * 60 * 60
    items = []

    page = 1
    while True:
        response = await client.get(
            "https://yande.re/post.json",
            params={
                "tags": "arknights rating:e",
                "limit": YANDERE_PAGE_SIZE,
                "page": page,
            },
        )
        response.raise_for_status()
        posts = response.json()
        if not isinstance(posts, list):
            raise ValueError("Yande.re returned an unexpected response")
        if not posts:
            break

        page_timestamps = []
        for post in posts:
            if not isinstance(post, dict):
                continue
            timestamp = _published_timestamp(post.get("created_at"))
            if timestamp:
                page_timestamps.append(timestamp)
            if cutoff <= timestamp <= now_timestamp:
                item = _yandere_item(post)
                if item is not None:
                    items.append(item)

        if len(posts) < YANDERE_PAGE_SIZE:
            break
        if not page_timestamps:
            raise ValueError("Yande.re posts are missing creation timestamps")
        if min(page_timestamps) < cutoff:
            break
        page += 1

    return items


async def _fetch_reddit(client: httpx.AsyncClient, config: Config) -> list[FeedItem]:
    if not config.reddit_client_id or not config.reddit_client_secret:
        raise ValueError("Reddit API credentials are required when Reddit is enabled")
    auth_client = httpx.AsyncClient(
        auth=(config.reddit_client_id, config.reddit_client_secret),
        headers={"User-Agent": config.reddit_user_agent},
        timeout=20,
    )
    async with auth_client:
        token_response = await auth_client.post(
            "https://www.reddit.com/api/v1/access_token",
            data={"grant_type": "client_credentials"},
        )
        token_response.raise_for_status()
        access_token = token_response.json().get("access_token")
    if not access_token:
        raise ValueError("Reddit OAuth response did not contain an access token")

    items = []
    headers = {"Authorization": f"Bearer {access_token}", "User-Agent": config.reddit_user_agent}
    for subreddit in config.reddit_subreddits:
        response = await client.get(
            f"https://oauth.reddit.com/r/{subreddit}/search",
            headers=headers,
            params={"q": "Arknights NSFW", "restrict_sr": "on", "sort": "new", "limit": "100"},
        )
        response.raise_for_status()
        children = response.json().get("data", {}).get("children", [])
        items.extend(
            item
            for child in children
            if isinstance((item := _reddit_item(child.get("data", {}))), FeedItem)
        )
    return items


async def _fetch_x(client: httpx.AsyncClient, bearer_token: str) -> list[FeedItem]:
    response = await client.get(
        "https://api.x.com/2/tweets/search/recent",
        headers={"Authorization": f"Bearer {bearer_token}"},
        params={
            "query": "Arknights has:images -is:retweet -is:reply",
            "max_results": "100",
            "expansions": "attachments.media_keys,author_id",
            "media.fields": "url,preview_image_url,type",
            "tweet.fields": "possibly_sensitive,created_at",
            "user.fields": "username",
        },
    )
    response.raise_for_status()
    return _x_items(response.json())


async def _fetch_pinterest(client: httpx.AsyncClient, access_token: str) -> list[FeedItem]:
    response = await client.get(
        "https://api.pinterest.com/v5/search/pins",
        headers={"Authorization": f"Bearer {access_token}"},
        params={"query": "Arknights NSFW", "page_size": "100"},
    )
    response.raise_for_status()
    return _pinterest_items(response.json())


async def _collect_candidates(config: Config) -> dict[str, list[FeedItem]]:
    tasks: dict[str, Any] = {}
    async with httpx.AsyncClient(
        timeout=25,
        headers={"User-Agent": "ArkaHentTG/1.0 (authorized art feed publisher)"},
        follow_redirects=True,
    ) as client:
        if config.feed_url:
            tasks["feed"] = _fetch_feed(client, config.feed_url)
        if config.safebooru_enabled:
            tasks["safebooru"] = _fetch_safebooru(client)
        if config.reddit_subreddits:
            tasks["reddit"] = _fetch_reddit(client, config)
        if config.pinterest_access_token:
            tasks["pinterest"] = _fetch_pinterest(client, config.pinterest_access_token)
        if config.x_bearer_token:
            tasks["x"] = _fetch_x(client, config.x_bearer_token)
        results = await asyncio.gather(*tasks.values(), return_exceptions=True)

    candidates: dict[str, list[FeedItem]] = {}
    for source, result in zip(tasks, results):
        if isinstance(result, Exception):
            logger.error("Could not fetch candidates from %s: %s", source, result)
            continue
        candidates[source] = [
            item for item in result
            if _is_repost_permitted(item, config)
        ]
    return candidates


def _load_sent_keys(database_path: Path) -> set[str]:
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sent_items "
            "(item_key TEXT PRIMARY KEY, sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )
        return {row[0] for row in connection.execute("SELECT item_key FROM sent_items")}


def _record_sent_batch(database_path: Path, keys: list[str]) -> None:
    with sqlite3.connect(database_path) as connection:
        connection.executemany(
            "INSERT INTO sent_items (item_key) VALUES (?)",
            ((key,) for key in keys),
        )


def _caption(item: FeedItem) -> str:
    attribution = f"\nArtist: {item.creator}" if item.creator else ""
    caption = f"{item.title}{attribution}\nSource: {item.source_url}"
    return caption[:1024]


async def _download_photo(client: httpx.AsyncClient, image_url: str) -> InputFile:
    if not _is_http_url(image_url):
        raise ValueError("Image URL must use http or https")

    async with client.stream("GET", image_url) as response:
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        extensions = {
            "image/jpeg": "jpg",
            "image/jpg": "jpg",
            "image/png": "png",
            "image/webp": "webp",
        }
        extension = extensions.get(content_type)
        if extension is None:
            raise ValueError(f"Unsupported image content type: {content_type or 'missing'}")

        content_length = response.headers.get("content-length")
        if content_length and int(content_length) > MAX_IMAGE_BYTES:
            raise ValueError(f"Image exceeds the {MAX_IMAGE_BYTES}-byte upload limit")

        chunks = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > MAX_IMAGE_BYTES:
                raise ValueError(f"Image exceeds the {MAX_IMAGE_BYTES}-byte upload limit")
            chunks.append(chunk)

    if not size:
        raise ValueError("Image response was empty")
    return InputFile(b"".join(chunks), filename=f"art.{extension}", attach=True)


def _choose_item(
    candidates: dict[str, list[FeedItem]],
    sent: set[str],
) -> FeedItem | None:
    ready = {
        source: [item for item in items if item.key not in sent]
        for source, items in candidates.items()
    }
    ready = {source: items for source, items in ready.items() if items}
    if not ready:
        return None
    source = random.choice(sorted(ready))
    return random.choice(ready[source])


def _choose_items(
    candidates: dict[str, list[FeedItem]],
    sent: set[str],
    newest_first: bool = False,
) -> list[FeedItem]:
    if newest_first:
        unsent_items = [
            item
            for items in candidates.values()
            for item in items
            if item.key not in sent
        ]
        return sorted(unsent_items, key=lambda item: item.published, reverse=True)

    selected = []
    selected_keys = set(sent)
    while True:
        item = _choose_item(candidates, selected_keys)
        if item is None:
            break
        selected.append(item)
        selected_keys.add(item.key)
    return selected


async def _post_art_batch(application: Application, *, newest_first: bool = False) -> None:
    config: Config = application.bot_data["config"]
    candidates = await _collect_candidates(config)
    sent = await asyncio.to_thread(_load_sent_keys, config.database_path)
    items = _choose_items(candidates, sent, newest_first=newest_first)
    if not items:
        logger.info("No new permitted NSFW Arknights art found in enabled sources")
        return

    await _publish_items(application, items)


async def _publish_items(application: Application, items: list[FeedItem]) -> None:
    config: Config = application.bot_data["config"]
    async with httpx.AsyncClient(
        timeout=25,
        headers={"User-Agent": "ArkaHentTG/1.0 (authorized art feed publisher)"},
        follow_redirects=True,
    ) as image_client:
        for offset in range(0, len(items), MAX_MEDIA_GROUP_SIZE):
            batch = items[offset:offset + MAX_MEDIA_GROUP_SIZE]
            uploaded_items = []
            for item in batch:
                try:
                    photo = await _download_photo(image_client, item.image_url)
                except (httpx.HTTPError, ValueError) as error:
                    logger.warning(
                        "Could not download item from %s (%s); skipping: %s",
                        item.source,
                        item.key,
                        error,
                    )
                    continue
                uploaded_items.append((item, photo))

            if not uploaded_items:
                continue

            try:
                if len(uploaded_items) == 1:
                    item, photo = uploaded_items[0]
                    await application.bot.send_photo(
                        chat_id=config.channel,
                        photo=photo,
                        caption=_caption(item),
                    )
                else:
                    media = [
                        InputMediaPhoto(media=photo, caption=_caption(item))
                        for item, photo in uploaded_items
                    ]
                    await application.bot.send_media_group(
                        chat_id=config.channel,
                        media=media,
                    )
            except TelegramError as error:
                logger.warning(
                    "Could not publish art album; these items will be retried next run: %s",
                    error,
                )
                continue

            item_keys = [item.key for item, _ in uploaded_items]
            await asyncio.to_thread(_record_sent_batch, config.database_path, item_keys)
            for item, _ in uploaded_items:
                logger.info("Published an item from %s (%s)", item.source, item.key)


async def _post_yandere_month(application: Application) -> None:
    config: Config = application.bot_data["config"]
    if not config.yandere_enabled:
        return

    try:
        async with httpx.AsyncClient(
            timeout=25,
            headers={"User-Agent": "ArkaHentTG/1.0 (authorized art feed publisher)"},
            follow_redirects=True,
        ) as client:
            candidates = await _fetch_yandere_last_30_days(client)
    except (httpx.HTTPError, ValueError) as error:
        logger.error("Could not fetch Yande.re posts from the last 30 days: %s", error)
        return

    candidates = [
        item for item in candidates
        if _is_repost_permitted(item, config)
    ]
    sent = await asyncio.to_thread(_load_sent_keys, config.database_path)
    new_items = _choose_items(
        {"yandere": candidates},
        sent,
        newest_first=True,
    )
    if not new_items:
        logger.info("No new permitted Yande.re art from the last 30 days")
        return

    logger.info("Publishing %s new Yande.re posts from the last 30 days", len(new_items))
    await _publish_items(application, new_items)


async def post_next_art(context: ContextTypes.DEFAULT_TYPE) -> None:
    await _post_art_batch(context.application, newest_first=True)


async def post_yandere_art(context: ContextTypes.DEFAULT_TYPE) -> None:
    await _post_yandere_month(context.application)


async def post_on_startup(application: Application) -> None:
    application.job_queue.run_repeating(
        post_next_art,
        interval=POST_INTERVAL_SECONDS,
        first=POST_INTERVAL_SECONDS,
        name="hourly-art-post",
    )
    if application.bot_data["config"].yandere_enabled:
        application.job_queue.run_repeating(
            post_yandere_art,
            interval=YANDERE_POLL_INTERVAL_SECONDS,
            first=0,
            job_kwargs={"max_instances": 1, "coalesce": True},
            name="yandere-art-every-10-minutes",
        )
    logger.info("Posting latest available art immediately")
    try:
        await _post_art_batch(application, newest_first=True)
    except TelegramError:
        logger.exception("Could not publish startup art; hourly posting will continue")
    logger.info("Hourly art posting scheduled")


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = Config.from_env()
    if os.environ.get("PIXIV_ENABLED", "").strip().casefold() in {"1", "true", "yes", "on"}:
        logger.warning(
            "Pixiv search is not enabled: configure an authorized official RSS feed "
            "as ART_FEED_URL instead; unofficial scraping is not supported"
        )
    application = Application.builder().token(config.token).post_init(post_on_startup).build()
    application.bot_data["config"] = config
    application.run_polling()


if __name__ == "__main__":
    main()
