from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import re
from typing import Any, Literal, Mapping, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


@dataclass(frozen=True)
class MediaDescriptor:
    """Describe an attachment X exposes for download.

    The original position remains stable when another attachment has no URL.

    Args:
        type: Either picture or video.
        url: Absolute X media URL.
        extension: Local extension (.jpg, .png, or .mp4).
        position: One-based position in the original media list.
    """

    type: Literal["picture", "video"]
    url: str
    extension: Literal[".jpg", ".png", ".mp4"]
    position: int = 1


@dataclass(frozen=True)
class NormalizedPost:
    """Represent a readable timeline item independently of the browser.

    The archive uses this record without retaining the raw response.

    Args:
        id: X item ID as decimal text.
        publish_time: UTC timestamp as ISO 8601 text ending in Z.
        content: Full text, which can be empty for a media-only item.
        author: X handle of the person who wrote the item.
        url: Direct X URL for the item.
        kind: Either tweet for a post or reply for a response.
        reply_to: Target handle when available, otherwise None.
        like: Number of likes, or zero when not supplied.
        retweet: Number of reposts, or zero when not supplied.
        comments: Number of replies, or zero when not supplied.
        media: Ordered tuple of photo or video descriptors, each with a type,
            HTTPS URL, extension (.jpg, .png, or .mp4), and original position.
            It can be empty.
        omitted_media: Number of declared attachments without usable descriptors.
    """

    id: str
    publish_time: str
    content: str
    author: str
    url: str
    kind: Literal["tweet", "reply"]
    reply_to: str | None
    like: int
    retweet: int
    comments: int
    media: tuple[MediaDescriptor, ...]
    omitted_media: int = 0


@dataclass(frozen=True)
class ParserDiagnostic:
    code: str
    message: str
    post_id: str | None = None

    def to_event_dict(self) -> dict[str, object]:
        event: dict[str, object] = {
            "type": "warning",
            "code": self.code,
            "message": self.message,
        }
        if self.post_id is not None:
            event["postId"] = self.post_id
        return event


@dataclass(frozen=True)
class ParsedTimeline:
    """Describe both parsed timeline items and the evidence for pagination.

    A response can carry useful items without proving that a page has ended.

    Args:
        posts: Ordered normalized timeline items with unique IDs.
        bottom_cursor: Opaque next-page token, or None if no valid token exists.
        timeline_found: Whether the response contained a timeline envelope.
        diagnostics: Ordered parser notices with code, message, and optional ID.
        page_recognized: Whether the response provides usable pagination evidence.
    """

    posts: tuple[NormalizedPost, ...]
    bottom_cursor: str | None
    timeline_found: bool
    diagnostics: tuple[ParserDiagnostic, ...] = ()
    page_recognized: bool = True


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _sequence(value: Any) -> Sequence[Any]:
    return value if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else ()


def _nested(root: Mapping[str, Any], *keys: str) -> Any:
    current: Any = root
    for key in keys:
        current = _mapping(current).get(key)
        if current is None:
            return None
    return current


def _find_instructions(payload: Mapping[str, Any]) -> Sequence[Any] | None:
    """Locate the ordered instructions in a known X timeline envelope.

    Current account tabs and earlier versions use different parent keys.

    Args:
        payload: X account response with data.user.result.timeline.timeline
            or data.user.result.timeline_v2.timeline. The selected timeline
            must contain an array named instructions.

    Returns:
        An array of instructions, each normally carrying a string type and
        type-specific entries, or None for an unsupported envelope.
    """
    paths = (
        ("data", "user", "result", "timeline", "timeline", "instructions"),
        ("data", "user", "result", "timeline_v2", "timeline", "instructions"),
    )
    for path in paths:
        value = _nested(payload, *path)
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            return value
    return None


def _instruction_entries(instruction: Mapping[str, Any]) -> Sequence[tuple[Any, bool]]:
    instruction_type = instruction.get("type")
    module_entry_id = str(instruction.get("moduleEntryId", ""))
    instruction_promoted = "promoted" in module_entry_id.casefold()
    if instruction_type in {"TimelineAddEntries", "TimelineAddEntriesToTop"}:
        entries = _sequence(instruction.get("entries"))
    elif instruction_type == "TimelineAddToModule":
        entries = _sequence(instruction.get("moduleItems"))
    elif instruction_type == "TimelineReplaceEntry":
        entry = instruction.get("entry")
        entries = (entry,) if isinstance(entry, Mapping) else ()
    elif isinstance(instruction_type, str) and "Pin" in instruction_type:
        entry = instruction.get("entry")
        if isinstance(entry, Mapping):
            entries = (entry,)
        else:
            entries = _sequence(instruction.get("entries")) or _sequence(instruction.get("moduleItems"))
    else:
        entries = ()

    flattened: list[tuple[Any, bool]] = []
    for raw_entry in entries:
        entry = _mapping(raw_entry)
        entry_promoted = instruction_promoted or "promoted" in str(entry.get("entryId", "")).casefold()
        flattened.append((raw_entry, entry_promoted))
        content = _entry_content(entry)
        flattened.extend((item, entry_promoted) for item in _sequence(content.get("items")))
    return flattened


def _entry_content(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    content = _mapping(entry.get("content"))
    if content:
        return content
    return _mapping(entry.get("item"))


def _item_content(entry: Mapping[str, Any]) -> Mapping[str, Any]:
    content = _entry_content(entry)
    item_content = _mapping(content.get("itemContent"))
    if item_content:
        return item_content
    item = _mapping(content.get("item"))
    return _mapping(item.get("itemContent"))


def _inspect_bottom_cursor(entry: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Tell a missing bottom cursor apart from a declared but invalid token.

    X can identify a bottom cursor through its entry ID or its cursor type.

    Args:
        entry: Timeline object with optional entryId and content or item.
            Its content may carry cursorType and value directly or through
            operation.cursor. A usable value is a nonempty string.

    Returns:
        A pair: whether the entry declares a bottom cursor, and the token
        string or None if it does not provide a usable one.
    """
    content = _entry_content(entry)
    nested = _mapping(_mapping(content.get("operation")).get("cursor"))
    if str(nested.get("cursorType", "")).lower() == "bottom":
        value = nested.get("value")
    elif (
        "cursor-bottom" in str(entry.get("entryId", "")).lower()
        or str(content.get("cursorType", "")).lower() == "bottom"
    ):
        value = content.get("value")
    else:
        return False, None
    return True, value if isinstance(value, str) and value.strip() else None


def _unwrap_tweet(value: Any) -> Mapping[str, Any]:
    result = _mapping(value)
    if result.get("__typename") == "TweetWithVisibilityResults":
        result = _mapping(result.get("tweet"))
    if result.get("__typename") not in {None, "Tweet"}:
        return {}
    return result if result.get("rest_id") else {}


def _format_time(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y")
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _original_photo_url(url: str) -> str:
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True) if key != "name"]
    query.append(("name", "orig"))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _photo_extension(url: str) -> Literal[".jpg", ".png"]:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if parts.path.lower().endswith(".png") or query.get("format", "").lower() == "png":
        return ".png"
    return ".jpg"


def _media_descriptors(
    legacy: Mapping[str, Any], post_id: str
) -> tuple[tuple[MediaDescriptor, ...], tuple[ParserDiagnostic, ...]]:
    """Choose a usable original-size photo or MP4 for each media item.

    Prefer the complete extended list. When only the basic list is exposed,
    use it instead. Do not shift later positions when a descriptor is missing.

    Args:
        legacy: Tweet fields with optional extended_entities.media and
            entities.media arrays. Each item has a type string; a photo has
            media_url_https, and a video or animated_gif has video_info.variants
            with content_type, URL, and optional integer bitrate.
        post_id: Decimal X item ID for diagnostics.

    Returns:
        Ordered descriptors (type, URL, extension, and position) and notices
        for missing, unsupported, or ambiguous media (code, message, item ID).
    """
    media_items = _sequence(_nested(legacy, "extended_entities", "media")) or _sequence(
        _nested(legacy, "entities", "media")
    )
    descriptors: list[MediaDescriptor] = []
    diagnostics: list[ParserDiagnostic] = []
    for position, raw_media in enumerate(media_items, 1):
        media = _mapping(raw_media)
        media_type = media.get("type")
        if media_type == "photo":
            url = media.get("media_url_https")
            if isinstance(url, str) and url:
                try:
                    descriptors.append(MediaDescriptor("picture", _original_photo_url(url), _photo_extension(url), position))
                    continue
                except ValueError:
                    pass
            diagnostics.append(
                ParserDiagnostic("media_url_missing", "No downloadable supported media URL was exposed", post_id)
            )
            continue
        if media_type not in {"video", "animated_gif"}:
            diagnostics.append(
                ParserDiagnostic(
                    "media_type_unsupported",
                    "A media entry did not expose a supported downloadable type",
                    post_id,
                )
            )
            continue
        candidates: list[tuple[int | None, str]] = []
        for raw_variant in _sequence(_nested(media, "video_info", "variants")):
            variant = _mapping(raw_variant)
            if variant.get("content_type") != "video/mp4":
                continue
            url = variant.get("url")
            if not isinstance(url, str) or not url:
                continue
            bitrate = variant.get("bitrate")
            candidates.append(
                (
                    bitrate
                    if isinstance(bitrate, int) and not isinstance(bitrate, bool)
                    else None,
                    url,
                )
            )
        rated = [candidate for candidate in candidates if candidate[0] is not None]
        selected = (
            max(rated, key=lambda candidate: candidate[0])
            if rated
            else (candidates[0] if len(candidates) == 1 else None)
        )
        if selected is not None:
            descriptors.append(MediaDescriptor("video", selected[1], ".mp4", position))
        else:
            diagnostics.append(
                ParserDiagnostic(
                    "media_variant_missing",
                    "No downloadable MP4 media variant was exposed",
                    post_id,
                )
            )
    return tuple(descriptors), tuple(diagnostics)


def _normalize_post(
    result: Mapping[str, Any]
) -> tuple[NormalizedPost | None, tuple[ParserDiagnostic, ...]]:
    """Read the fields shared by an authored post and a reply.

    The parser prefers long-form note text and retains the number of declared
    attachments that have no supported download URL.

    Args:
        result: A tweet result with string rest_id, an author screen_name in
            core.user_results.result.core or .legacy, and a legacy object.
            Legacy provides created_at, optional full_text, reply IDs/handle,
            integer engagement counts, and extended_entities.media. Photos
            provide a media_url_https string. Videos provide video_info.variants
            with string URLs, MIME types and optional integer bitrates. The
            optional note_tweet.note_tweet_results.result.text overrides full_text.

    Returns:
        An item (ID, UTC time, text, author, kind, reply target, URL, counts,
        ordered media descriptors, and omitted media count) or None if invalid,
        and an ordered tuple of diagnostics with code, message, and optional ID.
    """
    legacy = _mapping(result.get("legacy"))
    author = _nested(result, "core", "user_results", "result", "core", "screen_name")
    if not isinstance(author, str) or not author:
        author = _nested(result, "core", "user_results", "result", "legacy", "screen_name")
    post_id = result.get("rest_id")
    publish_time = _format_time(legacy.get("created_at"))
    if not isinstance(post_id, str) or not isinstance(author, str) or not author or publish_time is None:
        safe_id = post_id if isinstance(post_id, str) and post_id.isdigit() else None
        return None, (
            ParserDiagnostic(
                "tweet_malformed",
                "A timeline tweet entry could not be normalized",
                safe_id,
            ),
        )
    note_text = _nested(result, "note_tweet", "note_tweet_results", "result", "text")
    full_text = legacy.get("full_text")
    content = note_text if isinstance(note_text, str) else (full_text if isinstance(full_text, str) else "")
    reply_to = legacy.get("in_reply_to_screen_name")
    reply_metadata = any(legacy.get(key) not in (None, "") for key in (
        "in_reply_to_status_id_str", "in_reply_to_status_id",
        "in_reply_to_user_id_str", "in_reply_to_user_id", "in_reply_to_screen_name",
    ))
    media, diagnostics = _media_descriptors(legacy, post_id)
    return NormalizedPost(
        id=post_id,
        publish_time=publish_time,
        content=content,
        author=author,
        url=f"https://x.com/{author}/status/{post_id}",
        kind="reply" if reply_metadata else "tweet",
        reply_to=reply_to if isinstance(reply_to, str) and re.fullmatch(r"[A-Za-z0-9_]{1,15}", reply_to) else None,
        like=_count(legacy.get("favorite_count")),
        retweet=_count(legacy.get("retweet_count")),
        comments=_count(legacy.get("reply_count")),
        media=media,
        omitted_media=len(diagnostics),
    ), diagnostics


def parse_timeline_payload(
    payload: Mapping[str, Any], archive_user: str
) -> ParsedTimeline:
    """Extract supported items and pagination evidence from one response.

    A normal page without a bottom cursor, or explicit bottom termination,
    can end the timeline. An unrecognized response cannot prove exhaustion.

    Args:
        payload: X JSON object. The known data paths end in a list of timeline
            instructions, with a type string and type-specific entries. Entries
            have an entryId and content or item with tweet_results.result and/or
            cursor metadata. See _find_instructions for the supported envelopes.
        archive_user: Target handle without @. The parser matches authors
            without regard to case and discards reposts.

    Returns:
        A ParsedTimeline with ordered unique items, optional bottom cursor,
        flags for the envelope and pagination evidence, and safe diagnostics.
    """
    instructions = _find_instructions(payload)
    if instructions is None:
        return ParsedTimeline((), None, False, page_recognized=False)

    posts: list[NormalizedPost] = []
    diagnostics: list[ParserDiagnostic] = []
    seen_ids: set[str] = set()
    bottom_cursor: str | None = None
    normal_page = False
    invalid_cursor = False
    explicit_end = False
    archive_name = archive_user.casefold()

    for raw_instruction in instructions:
        instruction = _mapping(raw_instruction)
        instruction_type = instruction.get("type")
        is_add_page = instruction_type == "TimelineAddEntries"
        if is_add_page and instruction.get("entries") == []:
            normal_page = True
        if instruction_type == "TimelineTerminateTimeline" and str(instruction.get("direction", "")).lower() == "bottom":
            explicit_end = True
        for raw_entry, inherited_promoted in _instruction_entries(instruction):
            entry = _mapping(raw_entry)
            declares_cursor, cursor = _inspect_bottom_cursor(entry)
            if declares_cursor:
                if cursor is None:
                    invalid_cursor = True
                else:
                    bottom_cursor = cursor
                continue
            entry_id = str(entry.get("entryId", ""))
            item_content = _item_content(entry)
            if is_add_page and "tweet_results" in item_content:
                normal_page = True
            if inherited_promoted or "promoted" in entry_id.casefold() or "cursor" in entry_id.casefold():
                continue
            raw_result = _nested(item_content, "tweet_results", "result")
            result = _unwrap_tweet(raw_result)
            if not result:
                if "tweet_results" in item_content:
                    unavailable = _mapping(raw_result)
                    if unavailable.get("__typename") == "TweetWithVisibilityResults":
                        unavailable = _mapping(unavailable.get("tweet"))
                    explicit_unavailable = unavailable.get("__typename") in {"TweetUnavailable", "TweetTombstone"}
                    candidate_id = unavailable.get("rest_id")
                    if not isinstance(candidate_id, str) or not candidate_id.isdigit():
                        match = re.fullmatch(r"tweet-(\d+)", entry_id)
                        candidate_id = match.group(1) if match else None
                    diagnostics.append(
                        ParserDiagnostic(
                            "tweet_unavailable" if explicit_unavailable else "tweet_malformed",
                            "X marked a timeline item unavailable" if explicit_unavailable else "A timeline item could not be read",
                            candidate_id,
                        )
                    )
                continue
            legacy = _mapping(result.get("legacy"))
            post, post_diagnostics = _normalize_post(result)
            diagnostics.extend(post_diagnostics)
            if post is None or post.id in seen_ids:
                continue
            if post.author.casefold() != archive_name or "retweeted_status_result" in legacy:
                continue
            if post.kind == "reply" and post.reply_to is None:
                diagnostics.append(
                    ParserDiagnostic(
                        "tweet_malformed",
                        "A timeline tweet entry could not be normalized",
                        post.id,
                    )
                )
                continue
            seen_ids.add(post.id)
            posts.append(post)

    page_recognized = not payload.get("errors") and (
        explicit_end or (not invalid_cursor and (normal_page or bottom_cursor is not None))
    )
    return ParsedTimeline(
        tuple(posts), None if explicit_end else bottom_cursor, True, tuple(diagnostics), page_recognized
    )
