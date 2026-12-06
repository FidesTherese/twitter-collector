import json
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path

from collect.twitter_parser import parse_timeline_payload


def build_account_payload(instructions: list[dict[str, object]]) -> dict[str, object]:
    """Wrap example instructions in the current account timeline response.

    The wrapper does not copy or change the supplied entries.

    Args:
        instructions: Ordered objects with a required string type and fields
            for that type. Those fields may include entries or moduleItems
            (lists of entry objects), one entry, or a moduleEntryId string.
            Entries can include an entryId string and nested tweet or cursor
            content under content or item. The test controls which fields to omit.

    Returns:
        An object with data.user.result.timeline.timeline.instructions set to
        the supplied list. Each parent field is a non-null object.
    """
    return {"data": {"user": {"result": {"timeline": {"timeline": {"instructions": instructions}}}}}}


class TimelineParserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture_path = Path(__file__).parent / "fixtures" / "timeline_payloads.json"
        cls.fixtures = json.loads(fixture_path.read_text(encoding="utf-8"))

    def test_account_prefers_note_text_and_highest_bitrate_mp4(self):
        """Check long text and media selection using the current account layout.

        The parser should prefer the full note text and the highest-quality MP4.
        """
        parsed = parse_timeline_payload(self.fixtures["long_post"], archive_user="alice")
        self.assertTrue(parsed.timeline_found)
        self.assertEqual("NEXT", parsed.bottom_cursor)
        self.assertEqual("long climate law post", parsed.posts[0].content)
        self.assertEqual(
            "https://pbs.twimg.com/media/a.jpg?name=orig",
            parsed.posts[0].media[0].url,
        )
        self.assertEqual(
            "https://video.twimg.com/a-high.mp4",
            parsed.posts[0].media[1].url,
        )

    def test_account_accepts_current_user_core_screen_name(self):
        """Check author matching when X sends only the current user fields.

        The parser should not require the old legacy screen name.
        """
        payload = deepcopy(self.fixtures["long_post"])
        timeline = payload["data"]["user"]["result"]["timeline"]["timeline"]
        tweet = timeline["instructions"][0]["entries"][0]["content"]["itemContent"]["tweet_results"]["result"]
        user_result = tweet["core"]["user_results"]["result"]
        user_result["core"] = {"screen_name": "alice"}
        del user_result["legacy"]

        parsed = parse_timeline_payload(payload, archive_user="alice")

        self.assertEqual(["100"], [post.id for post in parsed.posts])
        self.assertEqual("alice", parsed.posts[0].author)
        self.assertNotIn("tweet_malformed", [item.code for item in parsed.diagnostics])

    def test_current_user_core_screen_name_wins_during_schema_transition(self):
        """Check that the current author is used when X sends two screen names.

        The old screen name must not override account matching or the item URL.
        """
        payload = deepcopy(self.fixtures["long_post"])
        timeline = payload["data"]["user"]["result"]["timeline"]["timeline"]
        tweet = timeline["instructions"][0]["entries"][0]["content"]["itemContent"]["tweet_results"]["result"]
        user_result = tweet["core"]["user_results"]["result"]
        user_result["core"] = {"screen_name": "current_author"}
        user_result["legacy"]["screen_name"] = "stale_author"

        post = parse_timeline_payload(payload, archive_user="current_author").posts[0]

        self.assertEqual("current_author", post.author)
        self.assertEqual("https://x.com/current_author/status/100", post.url)

    def test_archive_keeps_only_target_authored_posts_replies_and_quotes(self):
        parsed = parse_timeline_payload(
            self.fixtures["archive"], archive_user="target_user"
        )
        self.assertEqual(["200", "201", "202"], [post.id for post in parsed.posts])
        self.assertNotIn("88", [post.id for post in parsed.posts])
        self.assertNotIn("77", [post.id for post in parsed.posts])
        self.assertEqual("reply", parsed.posts[0].kind)
        self.assertEqual("other_user", parsed.posts[0].reply_to)

    def test_media_only_post_is_retained(self):
        """Check that the account parser keeps an attachment without text.

        An empty caption does not make the post malformed.
        """
        parsed = parse_timeline_payload(self.fixtures["media_only"], archive_user="photographer")
        self.assertEqual("", parsed.posts[0].content)
        self.assertEqual(1, len(parsed.posts[0].media))

    def test_keyword_search_payload_is_not_an_account_timeline(self):
        """Check that a search response cannot mark an account tab complete.

        Even an empty, otherwise valid search page must be ignored by the
        account parser rather than accepted as the end of an account tab.
        """
        timeline = {"instructions": [{"type": "TimelineAddEntries", "entries": []}]}
        payload = {"data": {"search_by_raw_query": {"search_timeline": {"timeline": timeline}}}}

        parsed = parse_timeline_payload(payload, archive_user="alice")

        self.assertFalse(parsed.timeline_found)
        self.assertFalse(parsed.page_recognized)
        self.assertEqual((), parsed.posts)

    def test_payload_without_timeline_is_distinct_from_exhaustion(self):
        """Check that a missing response envelope does not end collection.

        The missing cursor only counts as proof of exhaustion on a known page.
        """
        parsed = parse_timeline_payload({"data": {}}, archive_user="alice")
        self.assertFalse(parsed.timeline_found)
        self.assertIsNone(parsed.bottom_cursor)

    def test_archive_final_page_and_animated_gif_are_normalized(self):
        parsed = parse_timeline_payload(
            self.fixtures["archive"], archive_user="TARGET_USER"
        )
        self.assertTrue(parsed.timeline_found)
        self.assertIsNone(parsed.bottom_cursor)
        self.assertEqual("tweet", parsed.posts[1].kind)
        self.assertEqual("video", parsed.posts[2].media[0].type)
        self.assertEqual(".mp4", parsed.posts[2].media[0].extension)

    def test_normalized_post_keeps_metadata_and_cannot_be_changed(self):
        """Check the record that the account parser hands to the archive code.

        The caller reads its fields directly and cannot overwrite them.
        """
        post = parse_timeline_payload(self.fixtures["long_post"], archive_user="alice").posts[0]
        self.assertEqual("100", post.id)
        self.assertEqual("2026-09-08T14:25:30Z", post.publish_time)
        self.assertEqual("alice", post.author)
        self.assertEqual("https://x.com/alice/status/100", post.url)
        self.assertEqual("tweet", post.kind)
        self.assertIsNone(post.reply_to)
        self.assertEqual((9, 3, 2), (post.like, post.retweet, post.comments))
        self.assertEqual([("picture", ".jpg"), ("video", ".mp4")], [(m.type, m.extension) for m in post.media])
        with self.assertRaises(FrozenInstanceError):
            post.content = "changed"

    def test_module_top_pinned_duplicates_and_cursor_operation_are_supported(self):
        """Check that different account instructions yield a single ordered page.

        A duplicate item does not add a row, and a replacement cursor still
        identifies the next page.
        """
        def result(post_id):
            return {
                "__typename": "Tweet",
                "rest_id": post_id,
                "core": {"user_results": {"result": {"legacy": {"screen_name": "author"}}}},
                "legacy": {
                    "created_at": "Mon Sep 08 17:00:00 +0000 2026",
                    "full_text": f"post {post_id}",
                },
            }

        def item(post_id):
            return {"itemContent": {"tweet_results": {"result": result(post_id)}}}

        payload = build_account_payload([
            {"type": "TimelineAddEntriesToTop", "entries": [{"entryId": "tweet-1", "content": item("1")}]},
            {"type": "TimelineAddToModule", "moduleItems": [{"entryId": "tweet-2", "item": item("2")}]},
            {"type": "TimelinePinEntry", "entry": {"entryId": "tweet-3", "content": item("3")}},
            {"type": "TimelineAddEntries", "entries": [{"entryId": "module-1", "content": {"items": [{"entryId": "tweet-4", "item": item("4")}]}}]},
            {"type": "TimelineAddEntries", "entries": [{"entryId": "tweet-1-copy", "content": item("1")}]},
            {"type": "TimelineReplaceEntry", "entry": {"entryId": "cursor-bottom-x", "content": {"operation": {"cursor": {"cursorType": "Bottom", "value": "AFTER"}}}}},
        ])
        parsed = parse_timeline_payload(payload, archive_user="author")
        self.assertEqual(["1", "2", "3", "4"], [post.id for post in parsed.posts])
        self.assertEqual("AFTER", parsed.bottom_cursor)

    def test_photo_query_is_preserved_and_png_format_is_inferred(self):
        """Check how the account parser prepares a photo for download.

        The existing query survives and the filename suffix determines the format.
        """
        parsed = parse_timeline_payload(self.fixtures["media_only"], archive_user="photographer")
        media = parsed.posts[0].media[0]
        self.assertEqual("https://pbs.twimg.com/media/picture.png?tag=one&name=orig", media.url)
        self.assertEqual(".png", media.extension)

    def test_multiple_bitrate_less_mp4_variants_are_not_selected_arbitrarily(self):
        """Check that the parser reports video variants it cannot choose between.

        The accompanying photo should still be available to the archive.
        """
        payload = deepcopy(self.fixtures["long_post"])
        timeline = payload["data"]["user"]["result"]["timeline"]["timeline"]
        result = timeline["instructions"][0]["entries"][0]["content"]["itemContent"]["tweet_results"]["result"]
        result["legacy"]["extended_entities"]["media"][1]["video_info"][
            "variants"
        ] = [
            {
                "content_type": "video/mp4",
                "url": "https://video.twimg.com/first.mp4",
            },
            {
                "content_type": "video/mp4",
                "url": "https://video.twimg.com/second.mp4",
            },
        ]

        parsed = parse_timeline_payload(payload, archive_user="alice")

        self.assertEqual(["picture"], [item.type for item in parsed.posts[0].media])
        self.assertIn(
            ("media_variant_missing", "100"),
            [(item.code, item.post_id) for item in parsed.diagnostics],
        )

    def test_promoted_module_ancestry_excludes_normal_named_children(self):
        """Check that the account parser skips items inside promoted modules.

        The enclosing instruction or entry can mark a child as promoted even
        though the child has an ordinary post ID.
        """
        def item(post_id):
            return {
                "itemContent": {
                    "tweet_results": {
                        "result": {
                            "__typename": "Tweet",
                            "rest_id": post_id,
                            "core": {"user_results": {"result": {"legacy": {"screen_name": "author"}}}},
                            "legacy": {
                                "created_at": "Mon Sep 08 18:00:00 +0000 2026",
                                "full_text": "must remain excluded",
                            },
                        }
                    }
                }
            }

        payload = build_account_payload([
            {
                "type": "TimelineAddEntries",
                "entries": [
                    {
                        "entryId": "promoted-module-1",
                        "content": {"items": [{"entryId": "tweet-401", "item": item("401")}]},
                    },
                    {"entryId": "tweet-400", "content": item("400")},
                ],
            },
            {
                "type": "TimelineAddToModule",
                "moduleEntryId": "promoted-module-2",
                "moduleItems": [{"entryId": "tweet-402", "item": item("402")}],
            },
        ])
        parsed = parse_timeline_payload(payload, archive_user="author")
        self.assertEqual(["400"], [post.id for post in parsed.posts])

    def test_archive_excludes_retweet_when_marker_is_present_but_null(self):
        payload = {
            "data": {
                "user": {
                    "result": {
                        "timeline_v2": {
                            "timeline": {
                                "instructions": [
                                    {
                                        "type": "TimelineAddEntries",
                                        "entries": [
                                            {
                                                "entryId": "tweet-403",
                                                "content": {
                                                    "itemContent": {
                                                        "tweet_results": {
                                                            "result": {
                                                                "__typename": "Tweet",
                                                                "rest_id": "403",
                                                                "core": {"user_results": {"result": {"legacy": {"screen_name": "target_user"}}}},
                                                                "legacy": {
                                                                    "created_at": "Mon Sep 08 18:01:00 +0000 2026",
                                                                    "full_text": "unavailable source retweet",
                                                                    "retweeted_status_result": None,
                                                                },
                                                            }
                                                        }
                                                    }
                                                },
                                            }
                                        ],
                                    }
                                ]
                            }
                        }
                    }
                }
            }
        }
        self.assertEqual((), parse_timeline_payload(payload, archive_user="target_user").posts)

    def test_malformed_publish_timestamp_skips_post(self):
        """Check that a bad time field does not discard the rest of the page.

        The parser reports the invalid item and normalizes its valid neighbor.
        """
        def entry(post_id, created_at):
            return {
                "entryId": f"tweet-{post_id}",
                "content": {
                    "itemContent": {
                        "tweet_results": {
                            "result": {
                                "__typename": "Tweet",
                                "rest_id": post_id,
                                "core": {"user_results": {"result": {"legacy": {"screen_name": "author"}}}},
                                "legacy": {"created_at": created_at, "full_text": f"post {post_id}"},
                            }
                        }
                    }
                },
            }

        payload = build_account_payload([{
            "type": "TimelineAddEntries",
            "entries": [
                entry("404", "not-a-twitter-timestamp"),
                entry("405", "Mon Sep 08 18:02:00 +0000 2026"),
            ],
        }])
        parsed = parse_timeline_payload(payload, archive_user="author")
        self.assertEqual(["405"], [post.id for post in parsed.posts])
        self.assertEqual("2026-09-08T18:02:00Z", parsed.posts[0].publish_time)

        self.assertEqual(1, len(parsed.diagnostics))
        self.assertEqual("tweet_malformed", parsed.diagnostics[0].code)
        self.assertEqual("404", parsed.diagnostics[0].post_id)

    def test_unavailable_entry_and_missing_media_urls_are_diagnosed_safely(self):
        """Check that the parser reports bad entries without sharing raw fields.

        A valid post remains available even when none of its media can be saved.
        """
        valid = {
            "__typename": "Tweet",
            "rest_id": "501",
            "core": {"user_results": {"result": {"legacy": {"screen_name": "author"}}}},
            "legacy": {
                "created_at": "Mon Sep 08 18:02:00 +0000 2026",
                "full_text": "valid sibling",
                "extended_entities": {
                    "media": [
                        {},
                        None,
                        "scalar-secret-media-entry",
                        {"type": "photo", "media_url_https": ""},
                        {
                            "type": "video",
                            "video_info": {
                                "variants": [
                                    {
                                        "content_type": "application/x-mpegURL",
                                        "url": "https://video.twimg.com/private.m3u8?secret=yes",
                                    }
                                ]
                            },
                        },
                    ]
                },
            },
        }
        unavailable = {"__typename": "TweetUnavailable", "rest_id": "500", "reason": "payload-secret"}
        payload = build_account_payload([{
            "type": "TimelineAddEntries",
            "entries": [
                {
                    "entryId": "tweet-500",
                    "content": {"itemContent": {"tweet_results": {"result": unavailable}}},
                },
                {
                    "entryId": "tweet-501",
                    "content": {"itemContent": {"tweet_results": {"result": valid}}},
                },
            ],
        }])

        parsed = parse_timeline_payload(payload, archive_user="author")

        self.assertEqual(["501"], [post.id for post in parsed.posts])
        self.assertEqual((), parsed.posts[0].media)
        self.assertEqual(
            [
                ("tweet_unavailable", "500"),
                ("media_type_unsupported", "501"),
                ("media_type_unsupported", "501"),
                ("media_type_unsupported", "501"),
                ("media_url_missing", "501"),
                ("media_variant_missing", "501"),
            ],
            [(item.code, item.post_id) for item in parsed.diagnostics],
        )
        serialized = json.dumps([item.to_event_dict() for item in parsed.diagnostics])
        self.assertNotIn("payload-secret", serialized)
        self.assertNotIn("private.m3u8", serialized)
        self.assertNotIn("secret=yes", serialized)
        self.assertNotIn("scalar-secret", serialized)


if __name__ == "__main__":
    unittest.main()
