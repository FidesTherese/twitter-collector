"""Save X-hosted media without sending browser credentials."""

from __future__ import annotations

import stat
from http.client import HTTPException
from os import stat_result
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .twitter_parser import MediaDescriptor


MEDIA_TYPES = {".jpg": "image/jpeg", ".png": "image/png", ".mp4": "video/mp4"}
_CDN_HOSTS = frozenset({"pbs.twimg.com", "video.twimg.com"})


class MediaError(Exception):
    """Report an attachment that could not be saved or reused.

    Messages omit source URLs, response bodies, and local absolute paths.
    """


class MediaRateLimited(MediaError):
    """Report that a media server requested a pause (HTTP 429).

    The store stops requesting new files for the rest of the run.
    """


def inspect_archive_path(path: Path) -> stat_result | None:
    """Inspect an output path without following links at that path.

    The store uses this check on its own directory, database, and media paths.

    Args:
        path: A path inside the operator's archive directory.

    Returns:
        Filesystem metadata, or None if the path does not exist.

    Raises:
        OSError: If the path is a symlink, a Windows reparse point, or cannot
            be inspected.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OSError("Archive paths must not be links or reparse points")
    return info


def _require_cdn_url(url: str) -> None:
    """Reject media URLs outside the two supported X HTTPS hosts.

    The check runs before both the initial request and each redirected request.

    Args:
        url: Absolute URL from X media metadata or a redirect.

    Raises:
        MediaError: If the URL uses a different host, scheme, port, or user info.
    """
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        if (
            parts.scheme == "https"
            and hostname in _CDN_HOSTS
            and parts.netloc.lower() in {hostname, f"{hostname}:443"}
        ):
            return
    except ValueError:
        pass
    raise MediaError("Media URL is not on an approved X HTTPS host")


class _CdnRedirects(HTTPRedirectHandler):
    """Follow redirects only when the destination is another allowed X URL.

    This prevents a response from directing the downloader off the media CDN.
    """

    def redirect_request(
        self, req: Request, fp, code: int, msg: str, headers, newurl: str
    ) -> Request | None:
        """Validate the redirect before allowing urllib to make another request.

        urllib retains responsibility for supported redirect statuses and limits.

        Args:
            req: The original urllib HTTP request.
            fp: The open response stream owned by urllib.
            code: The redirect's HTTP status code.
            msg: The server's HTTP status message.
            headers: The response headers as supplied by urllib.
            newurl: The resolved absolute destination URL.

        Returns:
            The new urllib request, or None if urllib declines to follow it.

        Raises:
            MediaError: If the redirect destination is not approved.
            HTTPError: If urllib rejects the redirect.
        """
        try:
            _require_cdn_url(newurl)
        except MediaError:
            fp.close()
            raise
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def save_attachment(
    media: MediaDescriptor, destination: Path, *, allow_download: bool = True
) -> None:
    """Reuse a saved attachment or publish a complete new download.

    The caller owns the destination directory. New bytes go into a temporary
    file in that directory. A failed transfer never publishes a final file.

    Args:
        media: A photo or video with its type, absolute X CDN URL, local
            extension (.jpg, .png, or .mp4), and original list position.
        destination: File path with the matching extension inside the archive.
        allow_download: Whether a missing file may trigger a network transfer.

    Raises:
        MediaError: If the URL, response, path, or file is invalid, or the
            transfer cannot be completed.
        MediaRateLimited: If the media server returns HTTP 429.
    """
    content_type = MEDIA_TYPES.get(media.extension)
    if content_type is None or destination.suffix != media.extension:
        raise MediaError("Unsupported media extension")
    _require_cdn_url(media.url)
    part: Path | None = None
    try:
        info = inspect_archive_path(destination)
        if info is not None:
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                return
            raise MediaError("Existing media output is not a nonempty regular file")
        if not allow_download:
            raise MediaError("New downloads paused after a rate limit")
        with build_opener(_CdnRedirects()).open(media.url, timeout=30) as response:
            actual_type = (
                response.headers.get("Content-Type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if response.status != 200 or actual_type != content_type:
                raise MediaError("Media server did not return the expected file type")
            length = response.headers.get("Content-Length")
            expected = int(length) if length is not None else None
            with NamedTemporaryFile(
                dir=destination.parent, suffix=".part", delete=False
            ) as file:
                part = Path(file.name)
                size = 0
                while chunk := response.read(64 * 1024):
                    file.write(chunk)
                    size += len(chunk)
            if size == 0 or (expected is not None and size != expected):
                raise MediaError("Media response was empty or incomplete")
        part.replace(destination)
    except HTTPError as error:
        error.close()
        if error.code == 429:
            raise MediaRateLimited("X media server returned HTTP 429") from None
        raise MediaError(f"X media server returned HTTP {error.code}") from None
    except (OSError, HTTPException, ValueError, URLError):
        raise MediaError("Media could not be downloaded or saved") from None
    finally:
        if part is not None:
            part.unlink(missing_ok=True)
