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
from typing import Any, Literal
from urllib.parse import urlsplit
from xml.etree import ElementTree

import feedparser
import httpx
from telegram.error import TelegramError
from telegram import InputFile, InputMediaPhoto, InputMediaVideo
from telegram.ext import Application, ContextTypes

logger = logging.getLogger(__name__)
POST_INTERVAL_SECONDS = 60 * 60
YANDERE_POLL_INTERVAL_SECONDS = 10 * 60
YANDERE_LOOKBACK_DAYS = 30
YANDERE_PAGE_SIZE = 100
BOORU_LOOKBACK_DAYS = 30
BOORU_PAGE_SIZE = 100
BOORU_MAX_PAGES = 30
SOURCE_PAGE_DELAY_SECONDS = 1
MAX_MEDIA_GROUP_SIZE = 10
MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = 10 * 1024 * 1024
NSFW_CONTENT_TERMS = re.compile(
    r"\b(?:nsfw|explicit|hentai|porn|nude|nudity|naked|topless|bottomless|"
    r"uncensored|r-?18)\b",
    re.I,
)
BLOCKED_AGE_TERMS = re.compile(
    r"\b(?:loli(?:con)?|shota(?:con)?|underage|minors?|child(?:ren)?|childlike|"
    r"kid(?:s)?|toddler|infant|newborn|bab(?:y|ies)|cub|preteen|"
    r"prepubescent|teen(?:age|ager)?|jailbait|aged\s+down|age\s+regression|"
    r"age\s*[:=]?\s*(?:[0-9]|1[0-7])|"
    r"young\s+(?:girl|boy|woman|man)|little\s+(?:girl|boy|child)|"
    r"school\s*(?:girl|boy)|high\s+school|middle\s+school|elementary\s+school|"
    r"grade\s+school|kindergarten|"
    r"(?:[0-9]|1[0-7])\s*(?:years?\s+old|yo|y/o))\b",
    re.I,
)
BLOCKED_CONTENT_TERMS = re.compile(
    r"\b(?:furr(?:y|ies)|anthro(?:pomorphic)?|kemono|scal(?:ie|ies)|"
    r"male|males|man|men|boy|boys|[1-9]\d*\s*boys?|yaoi|bara|"
    r"futanari|futa|dickgirl|newhalf)\b",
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
    danbooru_enabled: bool
    danbooru_user_id: str | None
    danbooru_username: str | None
    danbooru_api_key: str | None
    gelbooru_enabled: bool
    gelbooru_user_id: str | None
    gelbooru_api_key: str | None
    rule34_enabled: bool
    rule34_user_id: str | None
    rule34_api_key: str | None
    konachan_enabled: bool
    e621_enabled: bool
    e621_username: str | None
    e621_api_key: str | None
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
        danbooru_enabled = os.environ.get("DANBOORU_ENABLED", "true").strip().casefold() in {
            "1", "true", "yes", "on",
        }
        danbooru_user_id = os.environ.get("DANBOORU_USER_ID", "").strip() or None
        danbooru_username = os.environ.get("DANBOORU_USERNAME", "").strip() or None
        danbooru_api_key = os.environ.get("DANBOORU_API_KEY", "").strip() or None
        gelbooru_user_id = os.environ.get("GELBOORU_USER_ID", "").strip() or None
        gelbooru_api_key = os.environ.get("GELBOORU_API_KEY", "").strip() or None
        rule34_user_id = os.environ.get("RULE34_USER_ID", "").strip() or None
        rule34_api_key = os.environ.get("RULE34_API_KEY", "").strip() or None
        e621_username = os.environ.get("E621_USERNAME", "").strip() or None
        e621_api_key = os.environ.get("E621_API_KEY", "").strip() or None
        if bool(danbooru_username) != bool(danbooru_api_key):
            raise ValueError("Set both DANBOORU_USERNAME and DANBOORU_API_KEY")
        if bool(gelbooru_user_id) != bool(gelbooru_api_key):
            raise ValueError("Set both GELBOORU_USER_ID and GELBOORU_API_KEY")
        if bool(rule34_user_id) != bool(rule34_api_key):
            raise ValueError("Set both RULE34_USER_ID and RULE34_API_KEY")
        if bool(e621_username) != bool(e621_api_key):
            raise ValueError("Set both E621_USERNAME and E621_API_KEY")
        gelbooru_enabled = os.environ.get(
            "GELBOORU_ENABLED", "true" if gelbooru_user_id and gelbooru_api_key else "false"
        ).strip().casefold() in {"1", "true", "yes", "on"}
        rule34_enabled = os.environ.get(
            "RULE34_ENABLED", "true" if rule34_user_id and rule34_api_key else "false"
        ).strip().casefold() in {"1", "true", "yes", "on"}
        konachan_enabled = os.environ.get("KONACHAN_ENABLED", "false").strip().casefold() in {
            "1", "true", "yes", "on",
        }
        if gelbooru_enabled and not (gelbooru_user_id and gelbooru_api_key):
            raise ValueError("GELBOORU_ENABLED requires GELBOORU_USER_ID and GELBOORU_API_KEY")
        if rule34_enabled and not (rule34_user_id and rule34_api_key):
            raise ValueError("RULE34_ENABLED requires RULE34_USER_ID and RULE34_API_KEY")
        e621_enabled = os.environ.get(
            "E621_ENABLED", "true" if e621_username and e621_api_key else "false"
        ).strip().casefold() in {"1", "true", "yes", "on"}
        if e621_enabled and not (e621_username and e621_api_key):
            raise ValueError("E621_ENABLED requires E621_USERNAME and E621_API_KEY")
        sources_configured = any(
            (
                feed_url,
                safebooru_enabled,
                yandere_enabled,
                danbooru_enabled,
                gelbooru_enabled,
                rule34_enabled,
                konachan_enabled,
                e621_enabled,
                reddit_subreddits,
                pinterest_access_token,
                x_bearer_token,
            )
        )
        if not sources_configured:
            raise ValueError(
                "Configure at least one source: ART_FEED_URL, a booru source, "
                "REDDIT_SUBREDDITS, PINTEREST_ACCESS_TOKEN, or X_BEARER_TOKEN"
            )

        allowed_sources = frozenset(
            entry.strip().casefold()
            for entry in os.environ.get("REPOST_ALLOWED_SOURCES", "all").split(",")
            if entry.strip()
        )
        valid_sources = {
            "all", "safebooru", "yandere", "danbooru", "gelbooru", "rule34",
            "konachan", "e621", "reddit", "pinterest", "x", "feed",
        }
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
            danbooru_enabled=danbooru_enabled,
            danbooru_user_id=danbooru_user_id,
            danbooru_username=danbooru_username,
            danbooru_api_key=danbooru_api_key,
            gelbooru_enabled=gelbooru_enabled,
            gelbooru_user_id=gelbooru_user_id,
            gelbooru_api_key=gelbooru_api_key,
            rule34_enabled=rule34_enabled,
            rule34_user_id=rule34_user_id,
            rule34_api_key=rule34_api_key,
            konachan_enabled=konachan_enabled,
            e621_enabled=e621_enabled,
            e621_username=e621_username,
            e621_api_key=e621_api_key,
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
    media_type: Literal["photo", "video"] = "photo"


def _is_http_url(value: str) -> bool:
    parsed = urlsplit(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _is_mp4_url(value: str) -> bool:
    return urlsplit(value).path.casefold().endswith(".mp4")


def _media_identity(media_url: str) -> str:
    parsed = urlsplit(media_url)
    canonical_url = (
        f"{parsed.scheme.casefold()}://{parsed.netloc.casefold()}"
        f"{parsed.path.rstrip('/')}"
    )
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()


def _item(
    source: str,
    item_id: str,
    title: str,
    image_url: str,
    source_url: str,
    creator: str,
    *,
    nsfw: bool = False,
    media_type: Literal["photo", "video"] = "photo",
    searchable_text: str = "",
    published: float = 0.0,
) -> FeedItem | None:
    title = title.strip()
    creator = creator.strip().lstrip("@")
    if "arknights" not in f"{title} {searchable_text}".casefold():
        return None
    normalized_text = re.sub(r"[_-]+", " ", f"{title} {searchable_text}")
    if (
        not nsfw
        or BLOCKED_AGE_TERMS.search(normalized_text)
        or BLOCKED_CONTENT_TERMS.search(normalized_text)
    ):
        return None
    if not _is_http_url(image_url) or not _is_http_url(source_url):
        return None

    unique_id = item_id.strip() or source_url
    key_source = _media_identity(image_url) if _is_http_url(image_url) else (
        hashlib.sha256(f"{source}:{unique_id}".encode("utf-8")).hexdigest()
    )
    key = key_source
    return FeedItem(
        key,
        source,
        title or "Arknights art",
        image_url,
        source_url,
        creator,
        True,
        published,
        media_type,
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
    media_type: Literal["photo", "video"] = "photo"
    for media in entry.get("media_content", []):
        url = str(media.get("url", ""))
        content_type = str(media.get("type", "")).casefold()
        if (
            url
            and _is_http_url(url)
            and (content_type == "video/mp4" or _is_mp4_url(url))
        ):
            image_url = url
            media_type = "video"
            break
    if not image_url:
        for link in entry.get("links", []):
            url = str(link.get("href", ""))
            if (
                link.get("rel") == "enclosure"
                and (
                    str(link.get("type", "")).casefold() == "video/mp4"
                    or _is_mp4_url(url)
                )
                and _is_http_url(url)
            ):
                image_url = url
                media_type = "video"
                break
    for media in entry.get("media_content", []):
        if image_url:
            break
        url = str(media.get("url", ""))
        content_type = str(media.get("type", ""))
        if url and _is_http_url(url) and (
            content_type.startswith("image/") or media.get("medium") == "image"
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
        media_type=media_type,
        searchable_text=searchable_text,
        published=_published_timestamp(
            entry.get("published_parsed") or entry.get("updated_parsed")
        ),
    )


def _booru_item(post: dict[str, Any], source: str = "safebooru") -> FeedItem | None:
    rating = str(post.get("rating", "")).casefold()
    if rating not in {"e", "explicit"}:
        return None
    raw_tags = post.get("tags", post.get("tag_string", ""))
    if isinstance(raw_tags, dict):
        tag_values = [
            str(tag)
            for category in raw_tags.values()
            if isinstance(category, list)
            for tag in category
        ]
        tags = " ".join(tag_values)
        artist = raw_tags.get("artist", [])
        artist_tag = str(artist[0]) if isinstance(artist, list) and artist else ""
    elif isinstance(raw_tags, list):
        tags = " ".join(str(tag) for tag in raw_tags)
        artist_tag = ""
    else:
        tags = str(raw_tags)
        artist_tag = ""
    artist_tag = str(post.get("tag_string_artist") or artist_tag)
    if not artist_tag:
        artist_tag = next(
            (tag for tag in tags.split() if tag.casefold().startswith("artist:")),
            "",
        )
    creator = artist_tag.removeprefix("artist:")
    file_data = post.get("file") if isinstance(post.get("file"), dict) else {}
    sample_data = post.get("sample") if isinstance(post.get("sample"), dict) else {}
    file_url = str(post.get("file_url") or file_data.get("url") or "")
    file_ext = str(post.get("file_ext") or file_data.get("ext") or "").casefold()
    media_type: Literal["photo", "video"] = (
        "video" if file_url and (file_ext == "mp4" or _is_mp4_url(file_url)) else "photo"
    )
    if media_type == "video":
        image_url = file_url
    else:
        image_url = str(
            post.get("sample_url")
            or post.get("jpeg_url")
            or sample_data.get("url")
            or file_url
            or ""
        )
    if not image_url and post.get("base_url") and post.get("image"):
        image_url = (
            f"{str(post['base_url']).rstrip('/')}/"
            f"{str(post.get('directory', '')).strip('/')}/{str(post['image']).lstrip('/')}"
        )
    post_id = str(post.get("id", ""))
    source_urls = {
        "safebooru": f"https://safebooru.org/index.php?page=post&s=view&id={post_id}",
        "danbooru": f"https://danbooru.donmai.us/posts/{post_id}",
        "gelbooru": f"https://gelbooru.com/index.php?page=post&s=view&id={post_id}",
        "rule34": f"https://rule34.xxx/index.php?page=post&s=view&id={post_id}",
        "konachan": f"https://konachan.com/post/show/{post_id}",
        "e621": f"https://e621.net/posts/{post_id}",
    }
    return _item(
        source,
        post_id,
        f"Arknights art: {creator}",
        image_url,
        source_urls[source],
        creator,
        nsfw=True,
        media_type=media_type,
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


def _parse_booru_posts(content: bytes, posts_key: str = "post") -> list[dict[str, Any]]:
    body = content.decode("utf-8-sig").strip()
    if not body:
        raise ValueError("Booru API returned an empty response")
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return _parse_safebooru_posts(content)
    if isinstance(data, list):
        return [post for post in data if isinstance(post, dict)]
    if isinstance(data, dict):
        posts = data.get(posts_key, data.get("posts", data.get("post")))
        if isinstance(posts, list):
            return [post for post in posts if isinstance(post, dict)]
        attributes = data.get("@attributes")
        if (
            posts is None
            and isinstance(attributes, dict)
            and str(attributes.get("count", "")) == "0"
        ):
            return []
        if posts is None:
            raise ValueError("Booru API JSON response did not contain a post list")
    if isinstance(data, str):
        raise ValueError(f"Booru API returned a message instead of posts: {data[:200]}")
    raise ValueError("Booru API JSON response is not a post list")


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

    file_url = str(post.get("file_url") or "")
    media_type: Literal["photo", "video"] = (
        "video"
        if file_url
        and (str(post.get("file_ext", "")).casefold() == "mp4" or _is_mp4_url(file_url))
        else "photo"
    )
    media_url = (
        file_url
        if media_type == "video"
        else str(post.get("jpeg_url") or post.get("sample_url") or file_url)
    )
    return _item(
        "yandere",
        post_id,
        "Arknights art",
        media_url,
        source_url,
        creator,
        nsfw=True,
        media_type=media_type,
        searchable_text=tags,
        published=_published_timestamp(post.get("created_at")),
    )


def _reddit_item(post: dict[str, Any]) -> FeedItem | None:
    if post.get("over_18") is not True or post.get("is_gallery"):
        return None
    media_type: Literal["photo", "video"] = "photo"
    image_url = ""
    if post.get("is_video") is True:
        media = post.get("secure_media") or post.get("media") or {}
        reddit_video = media.get("reddit_video", {}) if isinstance(media, dict) else {}
        image_url = str(reddit_video.get("fallback_url", ""))
        if not image_url or not _is_mp4_url(image_url):
            return None
        media_type = "video"
    else:
        image_url = str(post.get("url_overridden_by_dest", ""))
        if _is_mp4_url(image_url):
            media_type = "video"
        elif not re.search(r"\.(?:jpe?g|png|webp)(?:$|\?)", image_url, re.I):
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
        media_type=media_type,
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
            media_type: Literal["photo", "video"]
            if media.get("type") == "photo":
                image_url = str(media.get("url", media.get("preview_image_url", "")))
                media_type = "photo"
            elif media.get("type") in {"video", "animated_gif"}:
                variants = [
                    variant
                    for variant in media.get("variants", [])
                    if isinstance(variant, dict)
                    and str(variant.get("content_type", "")).casefold() == "video/mp4"
                    and _is_mp4_url(str(variant.get("url", "")))
                ]
                if not variants:
                    continue
                best_variant = max(
                    variants,
                    key=lambda variant: int(variant.get("bit_rate") or 0),
                )
                image_url = str(best_variant.get("url", ""))
                media_type = "video"
            else:
                continue
            item = _item(
                "x",
                post_id,
                str(post.get("text", "")),
                image_url,
                f"https://x.com/{username}/status/{post_id}",
                username,
                nsfw=True,
                media_type=media_type,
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


async def _fetch_booru_source(
    client: httpx.AsyncClient,
    source: str,
    endpoint: str,
    *,
    page_param: str = "page",
    page_start: int = 1,
    posts_key: str = "post",
    auth: httpx.BasicAuth | None = None,
    headers: dict[str, str] | None = None,
    extra_params: dict[str, str] | None = None,
) -> list[FeedItem]:
    now_timestamp = datetime.now(timezone.utc).timestamp()
    cutoff = now_timestamp - BOORU_LOOKBACK_DAYS * 24 * 60 * 60
    items = []

    for page in range(page_start, page_start + BOORU_MAX_PAGES):
        if page != page_start:
            await asyncio.sleep(SOURCE_PAGE_DELAY_SECONDS)
        params: dict[str, Any] = {
            "tags": "arknights rating:e",
            "limit": BOORU_PAGE_SIZE,
            page_param: page,
        }
        if extra_params:
            params.update(extra_params)
        response = await client.get(endpoint, params=params, auth=auth, headers=headers)
        response.raise_for_status()
        posts = _parse_booru_posts(response.content, posts_key=posts_key)
        if not posts:
            break

        page_timestamps = []
        for post in posts:
            timestamp = _published_timestamp(post.get("created_at"))
            if timestamp:
                page_timestamps.append(timestamp)
            if cutoff <= timestamp <= now_timestamp:
                item = _booru_item(post, source)
                if item is not None:
                    items.append(item)

        if len(posts) < BOORU_PAGE_SIZE:
            break
        if not page_timestamps:
            raise ValueError(f"{source} posts are missing creation timestamps")
        if min(page_timestamps) < cutoff:
            break
    else:
        logger.warning(
            "Reached the %s-page limit while fetching %s; some recent results may be omitted",
            BOORU_MAX_PAGES,
            source,
        )

    return items


async def _fetch_danbooru(client: httpx.AsyncClient, config: Config) -> list[FeedItem]:
    auth = None
    if config.danbooru_username and config.danbooru_api_key:
        auth = httpx.BasicAuth(config.danbooru_username, config.danbooru_api_key)
    return await _fetch_booru_source(
        client,
        "danbooru",
        "https://danbooru.donmai.us/posts.json",
        posts_key="posts",
        auth=auth,
        headers=(
            {"User-Agent": f"ArkaHentTG/1.0 (Danbooru user #{config.danbooru_user_id})"}
            if config.danbooru_user_id
            else None
        ),
        extra_params={"tags": "arknights rating:e order:id_desc"},
    )


async def _fetch_gelbooru(client: httpx.AsyncClient, config: Config) -> list[FeedItem]:
    auth_params: dict[str, str] = {}
    if config.gelbooru_user_id and config.gelbooru_api_key:
        auth_params = {
            "user_id": config.gelbooru_user_id,
            "api_key": config.gelbooru_api_key,
        }
    return await _fetch_booru_source(
        client,
        "gelbooru",
        "https://gelbooru.com/index.php",
        page_param="pid",
        page_start=0,
        extra_params={
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "tags": "arknights rating:explicit",
            **auth_params,
        },
    )


async def _fetch_rule34(client: httpx.AsyncClient, config: Config) -> list[FeedItem]:
    if not config.rule34_user_id or not config.rule34_api_key:
        raise ValueError("Rule34 requires RULE34_USER_ID and RULE34_API_KEY")
    return await _fetch_booru_source(
        client,
        "rule34",
        "https://api.rule34.xxx/index.php",
        page_param="pid",
        page_start=0,
        extra_params={
            "page": "dapi",
            "s": "post",
            "q": "index",
            "json": "1",
            "tags": "arknights rating:explicit",
            "user_id": config.rule34_user_id,
            "api_key": config.rule34_api_key,
        },
    )


async def _fetch_konachan(client: httpx.AsyncClient) -> list[FeedItem]:
    return await _fetch_booru_source(
        client,
        "konachan",
        "https://konachan.com/post.json",
        extra_params={"tags": "arknights rating:e"},
    )


async def _fetch_e621(client: httpx.AsyncClient, config: Config) -> list[FeedItem]:
    if not config.e621_username or not config.e621_api_key:
        raise ValueError("e621 requires E621_USERNAME and E621_API_KEY")
    return await _fetch_booru_source(
        client,
        "e621",
        "https://e621.net/posts.json",
        posts_key="posts",
        auth=httpx.BasicAuth(config.e621_username, config.e621_api_key),
        headers={"User-Agent": f"ArkaHentTG/1.0 (by {config.e621_username})"},
    )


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
        if page > 1:
            await asyncio.sleep(SOURCE_PAGE_DELAY_SECONDS)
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
            "query": "Arknights (has:images OR has:videos) -is:retweet -is:reply",
            "max_results": "100",
            "expansions": "attachments.media_keys,author_id",
            "media.fields": "url,preview_image_url,type,variants,duration_ms",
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
        if config.danbooru_enabled:
            tasks["danbooru"] = _fetch_danbooru(client, config)
        if config.gelbooru_enabled:
            tasks["gelbooru"] = _fetch_gelbooru(client, config)
        if config.rule34_enabled:
            tasks["rule34"] = _fetch_rule34(client, config)
        if config.konachan_enabled:
            tasks["konachan"] = _fetch_konachan(client)
        if config.e621_enabled:
            tasks["e621"] = _fetch_e621(client, config)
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


async def _download_media(
    client: httpx.AsyncClient,
    media_url: str,
    media_type: Literal["photo", "video"],
) -> InputFile:
    if not _is_http_url(media_url):
        raise ValueError("Media URL must use http or https")

    async with client.stream("GET", media_url) as response:
        response.raise_for_status()
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type == "video":
            extension = "mp4" if content_type == "video/mp4" else None
            max_bytes = MAX_VIDEO_BYTES
        else:
            extensions = {
                "image/jpeg": "jpg",
                "image/jpg": "jpg",
                "image/png": "png",
                "image/webp": "webp",
            }
            extension = extensions.get(content_type)
            max_bytes = MAX_IMAGE_BYTES
        if extension is None:
            raise ValueError(f"Unsupported {media_type} content type: {content_type or 'missing'}")

        content_length = response.headers.get("content-length")
        if content_length and int(content_length) > max_bytes:
            raise ValueError(f"Media exceeds the {max_bytes}-byte upload limit")

        chunks = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ValueError(f"Media exceeds the {max_bytes}-byte upload limit")
            chunks.append(chunk)

    if not size:
        raise ValueError("Media response was empty")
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
        unsent_items = []
        seen_keys = set(sent)
        for items in candidates.values():
            for item in items:
                if item.key not in seen_keys:
                    seen_keys.add(item.key)
                    unsent_items.append(item)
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
                    media_file = await _download_media(
                        image_client,
                        item.image_url,
                        item.media_type,
                    )
                except (httpx.HTTPError, ValueError) as error:
                    logger.warning(
                        "Could not download item from %s (%s); skipping: %s",
                        item.source,
                        item.key,
                        error,
                    )
                    continue
                uploaded_items.append((item, media_file))

            if not uploaded_items:
                continue

            try:
                if len(uploaded_items) == 1:
                    item, media_file = uploaded_items[0]
                    if item.media_type == "video":
                        await application.bot.send_video(
                            chat_id=config.channel,
                            video=media_file,
                            caption=_caption(item),
                            supports_streaming=True,
                        )
                    else:
                        await application.bot.send_photo(
                            chat_id=config.channel,
                            photo=media_file,
                            caption=_caption(item),
                        )
                else:
                    media = [
                        (
                            InputMediaVideo(
                                media=media_file,
                                caption=_caption(item),
                                supports_streaming=True,
                            )
                            if item.media_type == "video"
                            else InputMediaPhoto(media=media_file, caption=_caption(item))
                        )
                        for item, media_file in uploaded_items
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
