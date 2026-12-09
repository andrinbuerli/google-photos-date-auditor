"""Google Photos backend built on gpwc (github.com/xob0t/google_photos_web_client, MIT).

Why gpwc: the official Library API only exposes media created by the calling app since
2025-03-31, so it cannot audit an existing library. gpwc is a small, maintained Python client for
the private ``batchexecute`` RPCs used by photos.google.com, authenticated with the cookies of a
signed-in browser session. It is pinned to an inspected commit in ``pyproject.toml``.

RPCs used (payload classes from ``gpwc.payloads``; semantics cross-checked against Google Photos
Toolkit 3.3.1, which uses the same RPCs from the browser):

* ``lcxiM`` ``GetLibraryPageByTakenDate(source="both")`` - library *and* archive listing, newest
  first, timestamps and offsets in milliseconds. No filenames, no media download.
* ``EWgK9e`` ``GetBatchMediaInfo`` - filename, timestamp (ms) and offset (ms) for many items.
* ``DaSgWe`` ``SetItemTimestamp`` - sets capture time. GPTK sends **seconds** for both timestamp and
  offset (gpwc's docstring says milliseconds; GPTK's actively used code wins). Every write is
  verified by re-reading, so a unit mismatch would be caught immediately and stop the run.

The listing never includes trash or the Locked Folder; those are reported as limitations.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import shutil
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from google_photos_date_auditor.geozone import zone_for_coordinates
from google_photos_date_auditor.models import CaptureTime, ItemDetails, LibraryItem
from google_photos_date_auditor.providers.base import (
    AuthenticationError,
    LibraryPage,
    MutationRejectedError,
    PageCursor,
    PhotosProvider,
    ProviderError,
    RateLimitError,
    TransientError,
)

logger = logging.getLogger(__name__)

#: Key of the signed-in account's e-mail in photos.google.com's WIZ_global_data (see gpwc).
ACCOUNT_KEY = "oPEP7c"
COOKIES_FILE = "cookies.txt"
ACCOUNT_FILE = "account.json"


class _TimeoutAdapter(HTTPAdapter):
    """HTTP adapter that applies a default timeout (gpwc sets none) and pools connections."""

    def __init__(self, timeout: float) -> None:
        super().__init__(pool_connections=4, pool_maxsize=4, max_retries=0)
        self._timeout = timeout

    def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:  # noqa: D102 - see base
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self._timeout
        return super().send(request, *args, **kwargs)


def _new_session(cookies: Any, timeout: float) -> requests.Session:
    session = requests.Session()
    session.headers.update({"content-type": "application/x-www-form-urlencoded;charset=UTF-8"})
    session.cookies.update(cookies)
    adapter = _TimeoutAdapter(timeout)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


def _default_client_factory(cookies_path: Path, account_index: int, timeout: float) -> Any:
    """Create a gpwc client whose session has timeouts and no hidden urllib3 retries."""
    import gpwc

    class _Client(gpwc.Client):
        def get_global_data(self) -> dict[str, Any]:
            # gpwc.Client.__init__ builds a retrying session without timeouts, loads cookies,
            # then calls this method for its first request: swap the session in first.
            self.session = _new_session(self.session.cookies, timeout)
            return super().get_global_data()

    return _Client(str(cookies_path), log_level="WARNING", account_index=account_index)


def _retry_after(response: requests.Response | None) -> float | None:
    if response is None:
        return None
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _translate(exc: Exception, what: str) -> Exception:
    """Map requests/gpwc exceptions onto provider errors."""
    if isinstance(exc, requests.HTTPError):
        response = exc.response
        status = response.status_code if response is not None else None
        if status == 429:
            return RateLimitError(f"{what}: throttled (HTTP 429)", _retry_after(response))
        if status in (401, 403):
            return AuthenticationError(
                f"{what}: HTTP {status}; the session is invalid or expired, run "
                "'google-photos-date-auditor auth' again"
            )
        if status is not None and status >= 500:
            return TransientError(f"{what}: HTTP {status}", _retry_after(response))
        return ProviderError(f"{what}: HTTP {status}")
    if isinstance(exc, requests.Timeout | requests.ConnectionError):
        return TransientError(f"{what}: {type(exc).__name__}")
    if isinstance(exc, ValueError | IndexError | KeyError | TypeError):
        return TransientError(f"{what}: unexpected response ({type(exc).__name__})")
    return ProviderError(f"{what}: {type(exc).__name__}: {exc}")


def _offset_seconds(offset_ms: Any) -> int | None:
    if not isinstance(offset_ms, int) or isinstance(offset_ms, bool):
        return None
    return round(offset_ms / 1000)


def _degrees(coordinates: Any) -> tuple[float, float] | None:
    """The listing's location as ``(latitude, longitude)`` in degrees, or ``None``.

    The library listing reports ``[latitude, longitude]`` as integers in units of 1e-7 degrees
    (checked against a live library). Any other shape is not guessed at.
    """
    if not isinstance(coordinates, list) or len(coordinates) != 2:
        return None
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in coordinates):
        return None
    return coordinates[0] / 1e7, coordinates[1] / 1e7


def _capture(timestamp_ms: Any, offset_ms: Any) -> CaptureTime | None:
    if not isinstance(timestamp_ms, int) or isinstance(timestamp_ms, bool):
        return None
    return CaptureTime(timestamp_ms=timestamp_ms, offset_seconds=_offset_seconds(offset_ms))


class GooglePhotosProvider(PhotosProvider):
    """Provider backed by gpwc and a browser cookie session.

    Args:
        cookies_path: Netscape ``cookies.txt`` of a signed-in photos.google.com session.
        expected_account: If given, the session must belong to this e-mail (case-insensitive).
        account_index: The ``N`` of ``photos.google.com/u/N/`` for multi-account sessions.
        timeout: Per-request timeout in seconds.
        page_size: Listing page size.
        client_factory: Builds the gpwc client; injectable for tests.

    Raises:
        AuthenticationError: If the session is invalid, expired, or for a different account.
        TransientError: If photos.google.com could not be reached.
    """

    def __init__(
        self,
        cookies_path: Path,
        *,
        expected_account: str | None = None,
        account_index: int = 0,
        timeout: float = 60.0,
        page_size: int = 500,
        client_factory: Callable[[Path, int, float], Any] = _default_client_factory,
    ) -> None:
        if not cookies_path.is_file():
            raise AuthenticationError(
                f"no session cookies at {cookies_path}; run 'google-photos-date-auditor auth'"
            )
        try:
            self._base = client_factory(cookies_path, account_index, timeout)
        except (IndexError, KeyError, json.JSONDecodeError) as exc:
            raise AuthenticationError(
                "photos.google.com did not return a signed-in page; the cookies are invalid or "
                "expired. Export fresh cookies and run 'google-photos-date-auditor auth'."
            ) from exc
        except ValueError as exc:  # gpwc raises ValueError for an unknown account_index
            raise AuthenticationError(str(exc)) from exc
        except requests.RequestException as exc:
            raise _translate(exc, "connecting to photos.google.com") from exc
        account = self._base.global_data.get(ACCOUNT_KEY)
        if not isinstance(account, str) or "@" not in account:
            raise AuthenticationError("could not determine the signed-in Google account")
        if expected_account and account.casefold() != expected_account.casefold():
            raise AuthenticationError(
                "the session belongs to a different Google account than the one this tool was "
                "authorised for; run 'google-photos-date-auditor auth' again"
            )
        self._account = account
        self._timeout = timeout
        self._page_size = page_size
        self._base_path = str(getattr(self._base, "base_path", "/"))
        self._local = threading.local()

    @property
    def name(self) -> str:
        """See :meth:`PhotosProvider.name`."""
        return "gpwc"

    @property
    def account(self) -> str:
        """See :meth:`PhotosProvider.account`."""
        return self._account

    def _client(self) -> Any:
        """Per-thread shallow copy of the client with its own pooled session."""
        client = getattr(self._local, "client", None)
        if client is None:
            client = copy.copy(self._base)
            client.session = _new_session(self._base.session.cookies, self._timeout)
            self._local.client = client
        return client

    def _send(self, payload: Any, what: str) -> Any:
        try:
            responses = self._client().send_api_request([payload])
        except Exception as exc:  # noqa: BLE001 - every failure is translated to a provider error
            raise _translate(exc, what) from exc
        for response in responses:
            if response.response_id == payload.payload_id:
                return response
        raise TransientError(f"{what}: response carried no result envelope")

    def list_library_page(self, cursor: PageCursor) -> LibraryPage:
        """See :meth:`PhotosProvider.list_library_page`."""
        from gpwc import payloads

        payload = payloads.GetLibraryPageByTakenDate(
            timestamp=cursor.before_ms,
            page_id=cursor.page_id,
            source="both",
            page_size=self._page_size,
        )
        response = self._send(payload, "library listing")
        page = response.data if response.success else None
        raw_items = list(getattr(page, "items", None) or [])
        if not raw_items:
            if cursor.page_id:
                raise ProviderError(
                    "a library page came back empty in the middle of the listing; refusing to "
                    "treat the library as complete (try again later with --resume)"
                )
            return LibraryPage(items=(), next_cursor=None)
        items = tuple(
            LibraryItem(
                media_key=str(raw.media_key),
                dedup_key=raw.dedup_key if isinstance(raw.dedup_key, str) else None,
                capture=_capture(raw.timestamp, raw.timezone_offset),
                is_archived=bool(raw.is_archived),
                is_video=raw.video_duration is not None,
                is_owned=bool(raw.is_owned),
                zone=zone_for_coordinates(_degrees(getattr(raw.geo_location, "coordinates", None))),
            )
            for raw in raw_items
            if isinstance(raw.media_key, str)
        )
        next_cursor = None
        next_page_id = getattr(page, "next_page_id", None)
        if next_page_id:
            last_ts = getattr(page, "last_item_timestamp", None)
            next_cursor = PageCursor(
                page_id=str(next_page_id),
                before_ms=last_ts - 1 if isinstance(last_ts, int) else None,
            )
        return LibraryPage(items=items, next_cursor=next_cursor)

    def get_details(self, media_keys: Sequence[str]) -> dict[str, ItemDetails]:
        """See :meth:`PhotosProvider.get_details`."""
        from gpwc import payloads

        keys = list(media_keys)
        if not keys:
            return {}
        response = self._send(payloads.GetBatchMediaInfo(keys), f"metadata for {len(keys)} items")
        if not response.success:
            raise TransientError("metadata lookup returned no payload")
        wanted = set(keys)
        details = {}
        for info in response.data or []:
            key = getattr(info, "media_key", None)
            if key not in wanted:
                continue
            filename = (
                info.file_name if isinstance(info.file_name, str) and info.file_name else None
            )
            details[key] = ItemDetails(
                media_key=key,
                filename=filename,
                capture=_capture(info.timestamp, info.timezone_offset),
            )
        return details

    def set_capture_time(self, media_key: str, dedup_key: str, target: CaptureTime) -> None:
        """See :meth:`PhotosProvider.set_capture_time`."""
        from gpwc import payloads

        if target.offset_seconds is None or target.timestamp_ms % 1000:
            raise ProviderError("target must have an offset and whole-second precision")
        payload = payloads.SetItemTimestamp(
            dedup_key=dedup_key,
            timestamp=target.timestamp_ms // 1000,
            timezone_offset=target.offset_seconds,
        )
        response = self._send(payload, f"update of {media_key}")
        if not response.success:
            raise MutationRejectedError(
                f"Google Photos did not confirm the update of {media_key} (not owned, or rejected)"
            )

    def item_url(self, media_key: str) -> str:
        """See :meth:`PhotosProvider.item_url`."""
        return f"https://photos.google.com{self._base_path}photo/{media_key}"


@dataclass(frozen=True, slots=True)
class StoredAuth:
    """Locally stored authentication.

    Attributes:
        cookies_path: Copy of the session cookies (owner-only permissions).
        account: E-mail of the account the session was verified for.
        account_index: Multi-login account index.
    """

    cookies_path: Path
    account: str
    account_index: int


class AuthStore:
    """Keeps the session cookies and bound account in a private local directory.

    Args:
        directory: Storage directory; created with mode 0700 where supported.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @property
    def cookies_path(self) -> Path:
        """Path of the stored cookies file."""
        return self.directory / COOKIES_FILE

    @property
    def account_path(self) -> Path:
        """Path of the stored account binding."""
        return self.directory / ACCOUNT_FILE

    def _ensure_directory(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.chmod(0o700)
        except OSError as exc:
            logger.debug("could not restrict %s: %s", self.directory, exc)

    def save_cookies(self, source: Path) -> Path:
        """Copy a cookies file into the store with owner-only permissions.

        Raises:
            AuthenticationError: If ``source`` is not a readable file.
        """
        if not source.is_file():
            raise AuthenticationError(f"cookies file {source} does not exist")
        self._ensure_directory()
        temporary = self.cookies_path.with_suffix(".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as target, source.open("rb") as origin:
            shutil.copyfileobj(origin, target)
        os.replace(temporary, self.cookies_path)
        return self.cookies_path

    def stage_cookies(self, content: str) -> Path:
        """Write cookie file content to a private staging file inside the store.

        The caller verifies the staged file, passes it to :meth:`save_cookies` and deletes it.
        Writing it inside the store keeps the secret in the owner-only directory.

        Returns:
            Path of the staging file (mode 0600 where supported).

        Raises:
            OSError: If the file cannot be written.
        """
        self._ensure_directory()
        staged = self.directory / "cookies.staged.txt"
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        return staged

    def bind_account(self, account: str, account_index: int) -> None:
        """Record which account the stored session was verified for."""
        self._ensure_directory()
        data = json.dumps({"account": account, "account_index": account_index}, indent=2)
        fd = os.open(self.account_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data + "\n")

    def load(self) -> StoredAuth:
        """Read the stored session.

        Raises:
            AuthenticationError: If nothing is stored or the binding file is malformed.
        """
        if not self.cookies_path.is_file() or not self.account_path.is_file():
            raise AuthenticationError(
                f"not authenticated (nothing in {self.directory}); run "
                "'google-photos-date-auditor auth'"
            )
        try:
            data = json.loads(self.account_path.read_text(encoding="utf-8"))
            return StoredAuth(self.cookies_path, str(data["account"]), int(data["account_index"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise AuthenticationError(f"{self.account_path} is malformed; run auth again") from exc

    def clear(self) -> bool:
        """Delete stored credentials. Returns whether anything was deleted."""
        removed = False
        for path in (self.cookies_path, self.account_path):
            if path.exists():
                path.unlink()
                removed = True
        return removed
