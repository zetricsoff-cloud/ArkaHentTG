import feedparser
import httpx
import json
import os
import unittest
from types import SimpleNamespace
from pathlib import Path
from datetime import datetime, timezone
from telegram import InputFile
from unittest.mock import AsyncMock, Mock, patch

from bot import (
    Config,
    MAX_IMAGE_BYTES,
    MAX_MEDIA_GROUP_SIZE,
    MAX_VIDEO_BYTES,
    YANDERE_LOOKBACK_DAYS,
    YANDERE_POLL_INTERVAL_SECONDS,
    _booru_item,
    _fetch_booru_source,
    _fetch_rule34,
    _parse_booru_posts,
    _caption,
    _choose_item,
    _choose_items,
    _download_media,
    _feed_item,
    _fetch_yandere_last_30_days,
    _is_repost_permitted,
    _item as _build_item,
    _parse_safebooru_posts,
    _pinterest_items,
    _published_timestamp,
    _reddit_item,
    _yandere_item,
    _x_items,
    _post_art_batch,
    _post_yandere_month,
    post_yandere_art,
    post_next_art,
    post_on_startup,
)


def _item(*args, **kwargs):
    kwargs.setdefault("nsfw", True)
    return _build_item(*args, **kwargs)


class SourceItemTests(unittest.IsolatedAsyncioTestCase):
    def parse_entry(self, item: str):
        return feedparser.parse(
            f"""<?xml version="1.0"?>
            <rss version="2.0">
              <channel><title>Licensed art</title><link>https://example.com</link>
                <description>Authorized feed</description>
                {item}
              </channel>
            </rss>"""
        ).entries[0]

    def make_config(self, allowed_sources: frozenset[str] = frozenset()) -> Config:
        return Config(
            token="token",
            channel="@channel",
            database_path=Path("bot.sqlite3"),
            repost_allowed_sources=allowed_sources,
            feed_url=None,
            safebooru_enabled=False,
            yandere_enabled=False,
            danbooru_enabled=False,
            danbooru_user_id=None,
            danbooru_username=None,
            danbooru_api_key=None,
            gelbooru_enabled=False,
            gelbooru_user_id=None,
            gelbooru_api_key=None,
            rule34_enabled=False,
            rule34_user_id=None,
            rule34_api_key=None,
            konachan_enabled=False,
            e621_enabled=False,
            e621_username=None,
            e621_api_key=None,
            reddit_client_id=None,
            reddit_client_secret=None,
            reddit_subreddits=(),
            reddit_user_agent="tests",
            pinterest_access_token=None,
            x_bearer_token=None,
        )

    def test_extracts_rss_image_and_artist_attribution(self):
        entry = self.parse_entry(
            """<item>
              <title>Arknights NSFW art</title>
              <link>https://example.com/post/1</link>
              <guid>post-1</guid><author>Artist</author>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/>
            </item>"""
        )

        item = _feed_item(entry)

        self.assertIsNotNone(item)
        self.assertEqual(item.image_url, "https://example.com/art.jpg")
        self.assertEqual(item.creator, "Artist")
        self.assertEqual(item.source_url, "https://example.com/post/1")

    def test_extracts_mp4_from_authorized_nsfw_feed(self):
        entry = self.parse_entry(
            """<item>
              <title>Arknights NSFW video</title>
              <link>https://example.com/post/video</link>
              <guid>video-1</guid><author>Artist</author>
              <enclosure url="https://example.com/art.mp4" type="video/mp4"/>
            </item>"""
        )

        item = _feed_item(entry)

        self.assertIsNotNone(item)
        self.assertEqual(item.image_url, "https://example.com/art.mp4")
        self.assertEqual(item.media_type, "video")

    def test_feed_requires_nsfw_marker_and_complete_arknights_image(self):
        unrelated = self.parse_entry(
            """<item><title>Other game</title><link>https://example.com/1</link>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/></item>"""
        )
        no_image = self.parse_entry(
            """<item><title>Arknights news</title><link>https://example.com/2</link></item>"""
        )
        safe = self.parse_entry(
            """<item><title>Arknights character art</title><link>https://example.com/3</link>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/></item>"""
        )
        nsfw = self.parse_entry(
            """<item><title>Arknights NSFW art</title><link>https://example.com/4</link>
              <enclosure url="https://example.com/art.jpg" type="image/jpeg"/></item>"""
        )

        self.assertIsNone(_feed_item(unrelated))
        self.assertIsNone(_feed_item(no_image))
        self.assertIsNone(_feed_item(safe))
        self.assertIsNotNone(_feed_item(nsfw))

    def test_item_requires_nsfw_signal_and_rejects_minor_tags(self):
        args = (
            "yandere",
            "post-1",
            "Arknights art",
            "https://example.com/art.jpg",
            "https://example.com/post/1",
            "artist",
        )

        self.assertIsNone(_build_item(*args, nsfw=False))
        for age_tag in (
            "loli",
            "teen",
            "17 years old",
            "age 12",
            "kid",
            "toddler",
            "childlike",
            "little girl",
            "elementary school",
            "high school",
        ):
            with self.subTest(age_tag=age_tag):
                self.assertIsNone(
                    _build_item(*args, nsfw=True, searchable_text=age_tag)
                )
        for excluded_tag in (
            "furry",
            "anthropomorphic",
            "kemono",
            "male",
            "male_focus",
            "1boy",
            "2boys",
            "yaoi",
            "futanari",
            "futa",
        ):
            with self.subTest(excluded_tag=excluded_tag):
                self.assertIsNone(
                    _build_item(*args, nsfw=True, searchable_text=excluded_tag)
                )
        self.assertIsNotNone(
            _build_item(*args, nsfw=True, searchable_text="female")
        )
        self.assertTrue(_build_item(*args, nsfw=True).nsfw)

    def test_booru_requires_explicit_rating_and_rejects_minor_tags(self):
        safe = {
            "id": 12,
            "rating": "s",
            "tags": "arknights artist:artist_one",
            "sample_url": "https://example.com/sample.jpg",
            "file_url": "https://example.com/art.jpg",
        }
        questionable = {**safe, "id": 13, "rating": "q"}
        explicit = {**safe, "rating": "e"}
        explicit_word = {**safe, "id": 14, "rating": "explicit"}
        video = {
            **explicit,
            "id": 15,
            "file_ext": "mp4",
            "file_url": "https://example.com/art.mp4",
            "sample_url": "https://example.com/preview.jpg",
        }
        minor_tag = {
            **explicit,
            "tags": "arknights artist:artist_one loli",
        }
        excluded_tags = {
            **explicit,
            "tags": "arknights artist:artist_one furry 1boy",
        }

        item = _booru_item(explicit)
        self.assertIsNotNone(item)
        self.assertIsNotNone(_booru_item(explicit_word, "gelbooru"))
        video_item = _booru_item(video, "danbooru")
        self.assertEqual(video_item.image_url, "https://example.com/art.mp4")
        self.assertEqual(video_item.media_type, "video")
        self.assertEqual(item.creator, "artist_one")
        self.assertEqual(item.image_url, "https://example.com/sample.jpg")
        self.assertIsNone(_booru_item(safe))
        self.assertIsNone(_booru_item(questionable))
        self.assertIsNone(_booru_item(minor_tag))
        self.assertIsNone(_booru_item(excluded_tags))
        unknown_item = _booru_item({**explicit, "tags": "arknights"})
        self.assertIsNotNone(unknown_item)
        self.assertEqual(unknown_item.creator, "")

    def test_booru_adapters_normalize_danbooru_and_e621_posts(self):
        danbooru = {
            "id": 42,
            "rating": "e",
            "tag_string": "arknights artist:artist_one",
            "file_url": "https://cdn.example/danbooru.jpg",
            "created_at": "2026-12-01T10:00:00Z",
        }
        e621 = {
            "id": 43,
            "rating": "e",
            "tags": {"general": ["arknights"], "artist": ["artist_two"]},
            "file": {"url": "https://cdn.example/e621.jpg"},
            "created_at": "2026-12-02T10:00:00Z",
        }

        danbooru_item = _booru_item(danbooru, "danbooru")
        e621_item = _booru_item(e621, "e621")

        self.assertEqual(danbooru_item.source_url, "https://danbooru.donmai.us/posts/42")
        self.assertEqual(danbooru_item.creator, "artist_one")
        self.assertEqual(e621_item.source_url, "https://e621.net/posts/43")
        self.assertEqual(e621_item.creator, "artist_two")
        self.assertEqual(e621_item.image_url, "https://cdn.example/e621.jpg")

    def test_booru_parser_handles_danbooru_e621_and_gelbooru_json_shapes(self):
        post = {"id": 1}
        self.assertEqual(_parse_booru_posts(b'[{"id":1}]'), [post])
        self.assertEqual(
            _parse_booru_posts(b'{"posts":[{"id":1}]}', posts_key="posts"),
            [post],
        )
        self.assertEqual(_parse_booru_posts(b'{"post":[{"id":1}]}'), [post])
        self.assertEqual(
            _parse_booru_posts(b'{"@attributes":{"count":"0"}}'),
            [],
        )

    async def test_rule34_request_includes_required_api_credentials(self):
        response = SimpleNamespace(content=b"[]", raise_for_status=Mock())
        client = SimpleNamespace(get=AsyncMock(return_value=response))
        config = SimpleNamespace(rule34_user_id="user-id", rule34_api_key="api-key")

        items = await _fetch_rule34(client, config)

        self.assertEqual(items, [])
        self.assertEqual(client.get.await_args.kwargs["params"]["user_id"], "user-id")
        self.assertEqual(client.get.await_args.kwargs["params"]["api_key"], "api-key")

    async def test_booru_fetch_paginates_and_keeps_only_last_30_days(self):
        now = datetime.now(timezone.utc).timestamp()
        cutoff = now - 30 * 86400

        def post(post_id, created_at):
            return {
                "id": post_id,
                "rating": "e",
                "tags": "arknights artist:artist_one",
                "file_url": f"https://cdn.example/{post_id}.jpg",
                "created_at": created_at,
            }

        pages = [
            [post(3, now - 10), post(2, now - 20)],
            [post(1, cutoff + 10), post(0, cutoff - 10)],
        ]
        responses = [
            SimpleNamespace(
                content=json.dumps(page).encode(),
                raise_for_status=Mock(),
            )
            for page in pages
        ]
        client = SimpleNamespace(get=AsyncMock(side_effect=responses))

        with (
            patch("bot.BOORU_PAGE_SIZE", 2),
            patch("bot.SOURCE_PAGE_DELAY_SECONDS", 0),
        ):
            items = await _fetch_booru_source(
                client,
                "danbooru",
                "https://danbooru.donmai.us/posts.json",
                posts_key="posts",
            )

        self.assertEqual([item.key for item in items], [
            _booru_item(post, "danbooru").key
            for post in pages[0] + pages[1][:1]
        ])
        self.assertEqual(client.get.await_count, 2)
        self.assertEqual(client.get.await_args_list[1].kwargs["params"]["page"], 2)

    def test_safebooru_dapi_xml_is_parsed_into_post_attributes(self):
        body = (
            b'<?xml version="1.0"?><posts count="1"><post id="42" rating="e" '
            b'tags="arknights artist:artist_one" '
            b'file_url="https://example.com/art.jpg" '
            b'created_at="Mon Dec 07 10:30:33 +0100 2026"/></posts>'
        )

        posts = _parse_safebooru_posts(body)
        item = _booru_item(posts[0])

        self.assertEqual(posts[0]["id"], "42")
        self.assertIsNotNone(item)
        self.assertEqual(item.published, 1796635833.0)

    def test_safebooru_dapi_reports_empty_and_api_error_responses(self):
        with self.assertRaisesRegex(ValueError, "empty response"):
            _parse_safebooru_posts(b"")
        with self.assertRaisesRegex(ValueError, "search down"):
            _parse_safebooru_posts(b"<error>search down</error>")

    def test_yandere_item_requires_explicit_rating_and_rejects_minor_tags(self):
        post = {
            "id": 123,
            "rating": "e",
            "tags": "arknights artist:artist_one",
            "jpeg_url": "https://files.yande.re/image.jpg",
            "source": "https://www.pixiv.net/artworks/123456",
            "created_at": 1795070226,
        }

        item = _yandere_item(post)

        self.assertIsNotNone(item)
        self.assertEqual(item.source, "yandere")
        self.assertEqual(item.image_url, "https://files.yande.re/image.jpg")
        self.assertEqual(item.source_url, post["source"])
        self.assertEqual(item.creator, "artist_one")
        self.assertIsNone(_yandere_item({**post, "rating": "s"}))
        self.assertIsNone(
            _yandere_item({**post, "tags": "arknights loli artist:artist_one"})
        )
        self.assertIsNone(_yandere_item({**post, "rating": "q"}))
        video = _yandere_item(
            {
                **post,
                "file_ext": "mp4",
                "file_url": "https://files.yande.re/video.mp4",
                "jpeg_url": "https://files.yande.re/preview.jpg",
            }
        )
        self.assertEqual(video.image_url, "https://files.yande.re/video.mp4")
        self.assertEqual(video.media_type, "video")

    async def test_yandere_fetch_paginates_until_older_than_30_days(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        now_timestamp = now.timestamp()
        within_month_old = now_timestamp - (YANDERE_LOOKBACK_DAYS - 1) * 86400
        outside_month = now_timestamp - (YANDERE_LOOKBACK_DAYS + 1) * 86400

        def post(post_id, created_at):
            return {
                "id": post_id,
                "rating": "e",
                "tags": "arknights artist:artist_one",
                "jpeg_url": f"https://files.yande.re/{post_id}.jpg",
                "created_at": created_at,
            }

        pages = [
            [
                post(4, now_timestamp - 100),
                post(3, now_timestamp - 200),
            ],
            [
                post(2, within_month_old),
                post(1, outside_month),
            ],
        ]
        responses = [
            SimpleNamespace(
                raise_for_status=Mock(),
                json=Mock(return_value=page),
            )
            for page in pages
        ]
        client = SimpleNamespace(get=AsyncMock(side_effect=responses))

        with (
            patch("bot.YANDERE_PAGE_SIZE", 2),
            patch("bot.SOURCE_PAGE_DELAY_SECONDS", 0),
        ):
            items = await _fetch_yandere_last_30_days(client, now=now)

        self.assertEqual([item.key for item in items], [
            _yandere_item(page_post).key for page_post in pages[0] + pages[1][:1]
        ])
        self.assertEqual(client.get.await_count, 2)
        self.assertEqual(client.get.await_args_list[1].kwargs["params"]["page"], 2)
        self.assertEqual(
            client.get.await_args_list[0].kwargs["params"]["tags"],
            "arknights rating:e",
        )

    def test_reddit_requires_nsfw_posts(self):
        post = {
            "id": "abc",
            "title": "Arknights art",
            "author": "artist",
            "url_overridden_by_dest": "https://i.redd.it/art.jpg",
            "permalink": "/r/Arknights/comments/abc/art/",
        }

        self.assertIsNone(_reddit_item(post))
        self.assertIsNotNone(_reddit_item({**post, "over_18": True}))
        video = _reddit_item(
            {
                **post,
                "over_18": True,
                "is_video": True,
                "secure_media": {
                    "reddit_video": {
                        "fallback_url": "https://v.redd.it/video/DASH_720.mp4?source=fallback"
                    }
                },
            }
        )
        self.assertEqual(video.media_type, "video")
        self.assertTrue(video.image_url.endswith(".mp4?source=fallback"))

    def test_pinterest_requires_image_owner_and_nsfw_metadata(self):
        pin = {
            "id": "pin1",
            "board_owner": "creator-id",
            "title": "Arknights art",
            "media": {"images": {"originals": {"url": "https://example.com/art.jpg"}}},
        }

        self.assertEqual(_pinterest_items({"items": [pin]}), [])
        items = _pinterest_items({"items": [{**pin, "is_nsfw": True}]})

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].creator, "creator-id")
        self.assertEqual(items[0].source_url, "https://www.pinterest.com/pin/pin1/")

    def test_x_requires_image_and_sensitive_metadata(self):
        response = {
            "data": [
                {
                    "id": "tweet1",
                    "text": "Arknights character art",
                    "author_id": "user1",
                    "possibly_sensitive": True,
                    "attachments": {"media_keys": ["media1"]},
                }
            ],
            "includes": {
                "users": [{"id": "user1", "username": "artist"}],
                "media": [{"media_key": "media1", "type": "photo", "url": "https://example.com/art.jpg"}],
            },
        }

        items = _x_items(response)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].creator, "artist")
        self.assertEqual(items[0].source_url, "https://x.com/artist/status/tweet1")
        safe = {**response, "data": [{**response["data"][0], "possibly_sensitive": False}]}
        self.assertEqual(_x_items(safe), [])

    def test_x_extracts_mp4_video_variant_only_for_sensitive_posts(self):
        response = {
            "data": [
                {
                    "id": "video1",
                    "text": "Arknights NSFW art",
                    "author_id": "user1",
                    "possibly_sensitive": True,
                    "attachments": {"media_keys": ["media1"]},
                }
            ],
            "includes": {
                "users": [{"id": "user1", "username": "artist"}],
                "media": [
                    {
                        "media_key": "media1",
                        "type": "video",
                        "variants": [
                            {"content_type": "application/x-mpegURL", "url": "https://example.com/stream.m3u8"},
                            {"content_type": "video/mp4", "url": "https://example.com/video.mp4", "bit_rate": 256000},
                        ],
                    }
                ],
            },
        }

        items = _x_items(response)

        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].media_type, "video")
        self.assertEqual(items[0].image_url, "https://example.com/video.mp4")

    def test_repost_requires_explicit_source_permission(self):
        item = _item(
            "reddit", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://reddit.com/post1", "artist",
        )
        self.assertIsNotNone(item)
        self.assertTrue(_is_repost_permitted(item, self.make_config(frozenset({"reddit"}))))
        self.assertFalse(_is_repost_permitted(item, self.make_config()))

    def test_source_wide_repost_permission_requires_explicit_source_setting(self):
        item = _item(
            "feed", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://example.com/post1", "artist",
        )
        self.assertIsNotNone(item)
        config = self.make_config()
        self.assertFalse(_is_repost_permitted(item, config))
        permitted_config = self.make_config(frozenset({"feed"}))
        self.assertTrue(_is_repost_permitted(item, permitted_config))

    def test_source_permission_applies_without_artist_allowlist(self):
        item = _item(
            "safebooru", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://example.com/post1", "",
        )
        self.assertIsNotNone(item)
        self.assertFalse(_is_repost_permitted(item, self.make_config()))
        source_allowed = self.make_config(frozenset({"safebooru"}))
        self.assertTrue(_is_repost_permitted(item, source_allowed))
        self.assertNotIn("Artist:", _caption(item))

    def test_config_parses_source_wide_repost_permission(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "REPOST_ALLOWED_SOURCES": "feed, reddit",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertEqual(config.repost_allowed_sources, frozenset({"feed", "reddit"}))

    def test_config_defaults_to_all_sources_when_repost_permission_is_not_set(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertEqual(config.repost_allowed_sources, frozenset({"all"}))

    def test_all_source_permission_allows_every_connected_source(self):
        item = _item(
            "yandere", "post1", "Arknights art", "https://example.com/art.jpg",
            "https://yande.re/post/show/post1", "artist",
        )
        self.assertIsNotNone(item)
        self.assertTrue(_is_repost_permitted(item, self.make_config(frozenset({"all"}))))

    def test_config_rejects_unknown_repost_source(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "REPOST_ALLOWED_SOURCES": "pixiv",
        }
        with patch.dict(os.environ, environ, clear=True):
            with self.assertRaisesRegex(ValueError, "Unknown REPOST_ALLOWED_SOURCES"):
                Config.from_env()

    def test_config_parses_reddit_subreddit_prefixes(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "REDDIT_CLIENT_ID": "client",
            "REDDIT_CLIENT_SECRET": "secret",
            "REDDIT_SUBREDDITS": "r/Arknights,r/r34",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertEqual(config.reddit_subreddits, ("Arknights", "r34"))

    def test_safebooru_is_disabled_and_yandere_is_default_source(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertFalse(config.safebooru_enabled)
        self.assertTrue(config.yandere_enabled)
        self.assertTrue(config.danbooru_enabled)
        self.assertFalse(config.gelbooru_enabled)
        self.assertFalse(config.rule34_enabled)
        self.assertFalse(config.konachan_enabled)
        self.assertFalse(config.e621_enabled)

    def test_explicitly_disabling_safebooru_without_another_source_is_invalid(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "SAFEBOORU_ENABLED": "false",
            "YANDERE_ENABLED": "false",
            "DANBOORU_ENABLED": "false",
            "GELBOORU_ENABLED": "false",
            "RULE34_ENABLED": "false",
            "KONACHAN_ENABLED": "false",
        }
        with patch.dict(os.environ, environ, clear=True):
            with self.assertRaisesRegex(ValueError, "Configure at least one source"):
                Config.from_env()

    def test_api_key_sources_enable_when_credentials_are_configured(self):
        environ = {
            "TELEGRAM_BOT_TOKEN": "token",
            "TELEGRAM_CHANNEL": "@channel",
            "GELBOORU_USER_ID": "gel-user",
            "GELBOORU_API_KEY": "gel-key",
            "RULE34_USER_ID": "rule-user",
            "RULE34_API_KEY": "rule-key",
        }
        with patch.dict(os.environ, environ, clear=True):
            config = Config.from_env()

        self.assertTrue(config.gelbooru_enabled)
        self.assertTrue(config.rule34_enabled)
        self.assertFalse(config.konachan_enabled)

    def test_api_key_sources_reject_enable_without_credentials(self):
        for source in ("GELBOORU", "RULE34"):
            with self.subTest(source=source):
                environ = {
                    "TELEGRAM_BOT_TOKEN": "token",
                    "TELEGRAM_CHANNEL": "@channel",
                    f"{source}_ENABLED": "true",
                }
                with patch.dict(os.environ, environ, clear=True):
                    with self.assertRaisesRegex(ValueError, "requires"):
                        Config.from_env()

    def test_random_source_selection_excludes_previously_sent_items(self):
        booru_item = _item(
            "safebooru", "1", "Arknights art", "https://example.com/1.jpg",
            "https://example.com/1", "artist",
        )
        reddit_item = _item(
            "reddit", "2", "Arknights art", "https://example.com/2.jpg",
            "https://example.com/2", "artist",
        )
        self.assertIsNotNone(booru_item)
        self.assertIsNotNone(reddit_item)

        with patch("bot.random.choice", side_effect=lambda values: values[-1]):
            selected = _choose_item(
                {"safebooru": [booru_item], "reddit": [reddit_item]},
                {booru_item.key},
            )

        self.assertEqual(selected, reddit_item)
        self.assertIsNone(_choose_item({"reddit": [reddit_item]}, {reddit_item.key}))

    def test_selects_all_unique_unsent_items(self):
        candidates = [
            _item(
                "reddit", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
            )
            for index in range(15)
        ]
        items = [item for item in candidates if item is not None]

        with patch("bot.random.choice", side_effect=lambda values: values[0]):
            selected = _choose_items({"reddit": items}, set())

        self.assertEqual(len(selected), 15)
        self.assertEqual(len({item.key for item in selected}), 15)

    def test_cross_source_items_with_same_media_url_are_selected_once(self):
        danbooru = _item(
            "danbooru", "42", "Arknights art",
            "https://cdn.example.com/art.jpg?width=120",
            "https://danbooru.example/posts/42", "artist",
        )
        yandere = _item(
            "yandere", "43", "Arknights art",
            "https://CDN.EXAMPLE.COM/art.jpg",
            "https://yande.re/post/show/43", "artist",
        )
        gelbooru = _item(
            "gelbooru", "44", "Arknights art",
            "https://other.example.com/different.jpg",
            "https://gelbooru.example/post/44", "artist",
        )

        selected = _choose_items(
            {
                "danbooru": [danbooru],
                "yandere": [yandere],
                "gelbooru": [gelbooru],
            },
            set(),
        )

        self.assertEqual(len(selected), 2)
        self.assertEqual(len({item.key for item in selected}), 2)

    def test_selects_all_when_fewer_than_ten_new_items_exist(self):
        candidates = [
            _item(
                "reddit", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
            )
            for index in range(3)
        ]
        items = [item for item in candidates if item is not None]

        with patch("bot.random.choice", side_effect=lambda values: values[0]):
            selected = _choose_items({"reddit": items}, {items[0].key})

        self.assertEqual(len(selected), 2)

    def test_startup_selection_sorts_newest_first_and_skips_sent_items(self):
        older = _item(
            "feed", "old", "Arknights art", "https://example.com/old.jpg",
            "https://example.com/old", "artist", published=100,
        )
        newer = _item(
            "feed", "new", "Arknights art", "https://example.com/new.jpg",
            "https://example.com/new", "artist", published=200,
        )
        newest = _item(
            "reddit", "newest", "Arknights art", "https://example.com/newest.jpg",
            "https://example.com/newest", "artist", published=300,
        )

        selected = _choose_items(
            {"feed": [older, newer], "reddit": [newest]},
            {newer.key},
            newest_first=True,
        )

        self.assertEqual(selected, [newest, older])

    def test_parses_iso_timestamps_and_leaves_unknown_dates_oldest(self):
        self.assertEqual(
            _published_timestamp("2026-12-07T10:00:00Z"),
            1796637600.0,
        )
        self.assertEqual(_published_timestamp("not a date"), 0.0)


class StartupSchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_yandere_job_polls_every_ten_minutes(self):
        context = SimpleNamespace(application=SimpleNamespace())
        with patch("bot._post_yandere_month", new_callable=AsyncMock) as post_yandere:
            await post_yandere_art(context)

        post_yandere.assert_awaited_once_with(context.application)

    async def test_hourly_run_also_selects_newest_available_items(self):
        context = SimpleNamespace(application=SimpleNamespace())
        with patch("bot._post_art_batch", new_callable=AsyncMock) as post_batch:
            await post_next_art(context)

        post_batch.assert_awaited_once_with(context.application, newest_first=True)

    async def test_publishes_latest_items_during_startup_before_hourly_schedule(self):
        application = SimpleNamespace(
            job_queue=SimpleNamespace(run_repeating=Mock()),
            bot_data={"config": SimpleNamespace(yandere_enabled=True)},
        )
        with patch("bot._post_art_batch", new_callable=AsyncMock) as post_batch:
            await post_on_startup(application)

        self.assertEqual(application.job_queue.run_repeating.call_count, 2)
        hourly_job, yandere_job = application.job_queue.run_repeating.call_args_list
        self.assertEqual(hourly_job.kwargs["first"], 60 * 60)
        self.assertEqual(yandere_job.kwargs["interval"], YANDERE_POLL_INTERVAL_SECONDS)
        self.assertEqual(yandere_job.kwargs["first"], 0)
        self.assertEqual(yandere_job.kwargs["name"], "yandere-art-every-10-minutes")
        post_batch.assert_awaited_once_with(application, newest_first=True)

    async def test_downloads_image_for_upload_instead_of_passing_remote_url(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "image/png"},
                content=b"\x89PNG image bytes",
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            photo = await _download_media(client, "https://images.example/art.png", "photo")

        self.assertIsInstance(photo, InputFile)
        self.assertEqual(photo.filename, "art.png")
        self.assertIsNotNone(photo.attach_uri)

    async def test_downloads_mp4_video(self):
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                headers={"content-type": "video/mp4"},
                content=b"mp4 video bytes",
            )
        )
        async with httpx.AsyncClient(transport=transport) as client:
            video = await _download_media(
                client,
                "https://videos.example/art.mp4",
                "video",
            )

        self.assertIsInstance(video, InputFile)
        self.assertEqual(video.filename, "art.mp4")
        self.assertIsNotNone(video.attach_uri)

    async def test_rejects_unsupported_media_and_oversized_downloads(self):
        def handler(request):
            if request.url.path == "/large-image":
                return httpx.Response(
                    200,
                    headers={
                        "content-type": "image/jpeg",
                        "content-length": str(MAX_IMAGE_BYTES + 1),
                    },
                )
            if request.url.path == "/large-video":
                return httpx.Response(
                    200,
                    headers={
                        "content-type": "video/mp4",
                        "content-length": str(MAX_VIDEO_BYTES + 1),
                    },
                )
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                content=b"not an image",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaisesRegex(ValueError, "Unsupported photo content type"):
                await _download_media(client, "https://images.example/page", "photo")
            with self.assertRaisesRegex(ValueError, "upload limit"):
                await _download_media(client, "https://images.example/large-image", "photo")
            with self.assertRaisesRegex(ValueError, "upload limit"):
                await _download_media(client, "https://images.example/large-video", "video")
            with self.assertRaisesRegex(ValueError, "Unsupported video content type"):
                await _download_media(client, "https://images.example/webm", "video")

    async def test_failed_image_is_skipped_and_does_not_stop_later_posts(self):
        first = _item(
            "feed", "first", "Arknights art", "https://example.com/1.jpg",
            "https://example.com/1", "artist",
        )
        second = _item(
            "feed", "second", "Arknights art", "https://example.com/2.jpg",
            "https://example.com/2", "artist",
        )
        config = SimpleNamespace(database_path=Path("bot.sqlite3"), channel="@channel")
        bot = SimpleNamespace(send_photo=AsyncMock())
        application = SimpleNamespace(bot_data={"config": config}, bot=bot)
        upload = InputFile(b"image bytes", filename="art.jpg", attach=True)

        with (
            patch("bot._collect_candidates", new_callable=AsyncMock, return_value={}),
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._choose_items", return_value=[first, second]),
            patch(
                "bot._download_media",
                new_callable=AsyncMock,
                side_effect=[ValueError("not downloadable"), upload],
            ),
            patch("bot._record_sent_batch") as record_sent,
            patch("bot.asyncio.sleep", new_callable=AsyncMock),
        ):
            await _post_art_batch(application)

        bot.send_photo.assert_awaited_once()
        self.assertEqual(bot.send_photo.await_args.kwargs["photo"], upload)
        record_sent.assert_called_once_with(config.database_path, [second.key])

    async def test_photo_and_video_are_sent_in_one_media_group(self):
        items = [
            _item(
                "feed", str(index), "Arknights art",
                f"https://example.com/{index}.{'mp4' if index else 'jpg'}",
                f"https://example.com/{index}", "artist",
                media_type="video" if index else "photo",
            )
            for index in range(2)
        ]
        config = SimpleNamespace(database_path=Path("bot.sqlite3"), channel="@channel")
        bot = SimpleNamespace(
            send_photo=AsyncMock(),
            send_media_group=AsyncMock(),
        )
        application = SimpleNamespace(bot_data={"config": config}, bot=bot)
        media_files = [
            InputFile(
                f"media {index}".encode(),
                filename=f"{index}.{'mp4' if index else 'jpg'}",
                attach=True,
            )
            for index in range(2)
        ]

        with (
            patch("bot._collect_candidates", new_callable=AsyncMock, return_value={}),
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._choose_items", return_value=items),
            patch("bot._download_media", new_callable=AsyncMock, side_effect=media_files),
            patch("bot._record_sent_batch") as record_sent,
        ):
            await _post_art_batch(application)

        bot.send_photo.assert_not_awaited()
        bot.send_media_group.assert_awaited_once()
        media = bot.send_media_group.await_args.kwargs["media"]
        self.assertEqual(len(media), 2)
        self.assertEqual([entry.type for entry in media], ["photo", "video"])
        self.assertEqual([entry.caption for entry in media], [_caption(item) for item in items])
        self.assertTrue(all(entry.media.attach_uri for entry in media))
        record_sent.assert_called_once_with(config.database_path, [item.key for item in items])

    async def test_single_video_uses_telegram_send_video(self):
        item = _item(
            "feed",
            "video1",
            "Arknights video",
            "https://example.com/video.mp4",
            "https://example.com/post/video1",
            "artist",
            media_type="video",
        )
        config = SimpleNamespace(database_path=Path("bot.sqlite3"), channel="@channel")
        bot = SimpleNamespace(send_photo=AsyncMock(), send_video=AsyncMock())
        application = SimpleNamespace(bot_data={"config": config}, bot=bot)
        video_file = InputFile(b"video bytes", filename="video.mp4", attach=True)

        with (
            patch("bot._collect_candidates", new_callable=AsyncMock, return_value={}),
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._choose_items", return_value=[item]),
            patch("bot._download_media", new_callable=AsyncMock, return_value=video_file),
            patch("bot._record_sent_batch") as record_sent,
        ):
            await _post_art_batch(application)

        bot.send_video.assert_awaited_once()
        bot.send_photo.assert_not_awaited()
        self.assertEqual(bot.send_video.await_args.kwargs["video"], video_file)
        self.assertTrue(bot.send_video.await_args.kwargs["supports_streaming"])
        record_sent.assert_called_once_with(config.database_path, [item.key])

    async def test_yandere_monthly_batch_sends_all_results_in_albums_of_at_most_ten(self):
        items = [
            _item(
                "yandere", str(index), "Arknights art",
                f"https://example.com/{index}.jpg",
                f"https://example.com/{index}", "artist",
                published=1000 - index,
            )
            for index in range(12)
        ]
        config = SimpleNamespace(
            database_path=Path("bot.sqlite3"),
            channel="@channel",
            yandere_enabled=True,
        )
        bot = SimpleNamespace(send_photo=AsyncMock(), send_media_group=AsyncMock())
        application = SimpleNamespace(bot_data={"config": config}, bot=bot)
        sent_batches = []

        def record_sent(_database_path, keys):
            sent_batches.append(keys)

        with (
            patch("bot._fetch_yandere_last_30_days", new_callable=AsyncMock, return_value=items),
            patch("bot._load_sent_keys", return_value=set()),
            patch("bot._is_repost_permitted", return_value=True),
            patch(
                "bot._download_media",
                new_callable=AsyncMock,
                side_effect=[
                    InputFile(f"{index}".encode(), filename=f"{index}.jpg", attach=True)
                    for index in range(12)
                ],
            ),
            patch("bot._record_sent_batch", side_effect=record_sent),
        ):
            await _post_yandere_month(application)

        self.assertEqual(bot.send_media_group.await_count, 2)
        album_sizes = [
            len(call.kwargs["media"])
            for call in bot.send_media_group.await_args_list
        ]
        self.assertEqual(album_sizes, [MAX_MEDIA_GROUP_SIZE, 2])
        self.assertTrue(all(size <= MAX_MEDIA_GROUP_SIZE for size in album_sizes))
        self.assertEqual(sum(len(batch) for batch in sent_batches), 12)


if __name__ == "__main__":
    unittest.main()
