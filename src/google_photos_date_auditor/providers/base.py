"""Provider interface that isolates the application from a specific Google Photos backend.

Also contains the backend-independent resilience layer (retries with exponential backoff and
jitter, ``Retry-After`` handling, client-side rate limiting) and the read-only guard used in
dry-run mode.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TypeVar

from google_photos_date_auditor.models import CaptureTime, ItemDetails, LibraryItem

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ProviderError(Exception):
    """A backend operation failed in a way that is not worth retrying."""


class AuthenticationError(ProviderError):
    """Credentials are missing, expired, or belong to a different account than expected."""


class TransientError(ProviderError):
    """A temporary failure (network, 5xx, throttling); the call may be retried.

    Args:
        message: Description.
        retry_after: Seconds the server asked us to wait, if it said.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class RateLimitError(TransientError):
    """The server throttled the request (HTTP 429). The request was not processed."""


class MutationRejectedError(ProviderError):
    """The backend answered a write without confirming it (e.g. item not owned)."""


class ReadOnlyViolationError(ProviderError):
    """A write was attempted through a read-only (dry-run) provider. This is a bug guard."""


@dataclass(frozen=True, slots=True)
class PageCursor:
    """Opaque position in the library listing.

    Attributes:
        page_id: Backend page token, or ``None`` for the first page.
        before_ms: Only list items captured at or before this epoch-millisecond instant; used to
            start a date-bounded listing and as a fallback resume position.
    """

    page_id: str | None = None
    before_ms: int | None = None


@dataclass(frozen=True, slots=True)
class LibraryPage:
    """One page of the library listing, newest capture first.

    Attributes:
        items: Items on this page.
        next_cursor: Cursor for the next page, or ``None`` at the end of the library.
    """

    items: tuple[LibraryItem, ...]
    next_cursor: PageCursor | None


class PhotosProvider(ABC):
    """Access to one Google Photos library.

    Implementations must be safe to call from multiple threads.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Short backend identifier, e.g. ``"gpwc"`` or ``"mock"``."""

    @property
    @abstractmethod
    def account(self) -> str:
        """Identity (e-mail) of the account whose library is accessed."""

    @abstractmethod
    def list_library_page(self, cursor: PageCursor) -> LibraryPage:
        """List one page of library items (including archived), newest capture first.

        Raises:
            TransientError: On retryable failures.
            AuthenticationError: If the session is no longer valid.
            ProviderError: On other failures, including an empty page in mid-listing.
        """

    @abstractmethod
    def get_details(self, media_keys: Sequence[str]) -> dict[str, ItemDetails]:
        """Fetch filename and current capture time for items, without downloading media.

        Returns:
            Details keyed by media key. Keys the backend did not return are absent; callers
            must treat them as inaccessible.

        Raises:
            TransientError: On retryable failures.
            ProviderError: On other failures.
        """

    @abstractmethod
    def set_capture_time(self, media_key: str, dedup_key: str, target: CaptureTime) -> None:
        """Change an item's capture time. Only the capture date/time and its offset change.

        Args:
            media_key: Item identifier (for logging and backends that need it).
            dedup_key: Identifier the backend's update endpoint expects.
            target: New capture time; ``timestamp_ms`` must be a whole second and
                ``offset_seconds`` must not be ``None``.

        Raises:
            RateLimitError: If throttled (nothing was written).
            MutationRejectedError: If the backend did not confirm the write.
            ProviderError: On other failures; the write may or may not have happened.
        """

    @abstractmethod
    def item_url(self, media_key: str) -> str:
        """Web link that opens the item in Google Photos."""


class ReadOnlyProvider(PhotosProvider):
    """Wraps a provider and refuses every write. Used for all dry-run executions.

    Args:
        inner: Provider to delegate reads to.
    """

    def __init__(self, inner: PhotosProvider) -> None:
        self._inner = inner

    @property
    def name(self) -> str:
        """See :meth:`PhotosProvider.name`."""
        return self._inner.name

    @property
    def account(self) -> str:
        """See :meth:`PhotosProvider.account`."""
        return self._inner.account

    def list_library_page(self, cursor: PageCursor) -> LibraryPage:
        """See :meth:`PhotosProvider.list_library_page`."""
        return self._inner.list_library_page(cursor)

    def get_details(self, media_keys: Sequence[str]) -> dict[str, ItemDetails]:
        """See :meth:`PhotosProvider.get_details`."""
        return self._inner.get_details(media_keys)

    def set_capture_time(self, media_key: str, dedup_key: str, target: CaptureTime) -> None:
        """Always raises :class:`ReadOnlyViolationError`."""
        raise ReadOnlyViolationError(
            f"refusing to modify {media_key}: running in DRY RUN mode (pass --hot to modify)"
        )

    def item_url(self, media_key: str) -> str:
        """See :meth:`PhotosProvider.item_url`."""
        return self._inner.item_url(media_key)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Exponential backoff with jitter.

    Attributes:
        max_attempts: Total attempts including the first (>= 1).
        base_delay: Delay before the first retry, in seconds.
        max_delay: Upper bound for computed delays and for honoured ``Retry-After`` values,
            in seconds.
    """

    max_attempts: int = 6
    base_delay: float = 1.0
    max_delay: float = 120.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError("delays must be >= 0")

    def delay(self, attempt: int, retry_after: float | None, rng: Callable[[], float]) -> float:
        """Seconds to wait after failed attempt number ``attempt`` (1-based).

        A server ``Retry-After`` is honoured (capped at ``max_delay``) and never shortened;
        otherwise the delay is "equal jitter" over ``base_delay * 2**(attempt-1)``.
        """
        if retry_after is not None:
            return min(self.max_delay, max(0.0, retry_after)) + rng() * self.base_delay
        cap = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        return cap / 2 + rng() * cap / 2


def call_with_retry(
    fn: Callable[[], T],
    policy: RetryPolicy,
    *,
    description: str,
    sleep: Callable[[float], None] = time.sleep,
    rng: Callable[[], float] = random.random,
    retry_on: tuple[type[TransientError], ...] = (TransientError,),
) -> T:
    """Call ``fn``, retrying on ``retry_on`` errors according to ``policy``.

    Raises:
        TransientError: The last error once attempts are exhausted.
        Exception: Any non-retryable error from ``fn`` immediately.
    """
    attempt = 1
    while True:
        try:
            return fn()
        except retry_on as exc:
            if attempt >= policy.max_attempts:
                logger.error("%s failed after %d attempts: %s", description, attempt, exc)
                raise
            wait = policy.delay(attempt, exc.retry_after, rng)
            logger.warning(
                "%s failed (attempt %d/%d): %s; retrying in %.1fs",
                description,
                attempt,
                policy.max_attempts,
                exc,
                wait,
            )
            sleep(wait)
            attempt += 1


class RateLimiter:
    """Thread-safe limiter that spaces calls at least ``1 / rate`` seconds apart.

    Args:
        rate: Maximum calls per second; ``0`` or less disables limiting.
        clock: Monotonic clock in seconds.
        sleep: Sleep function.
    """

    def __init__(
        self,
        rate: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._interval = 1.0 / rate if rate > 0 else 0.0
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def acquire(self) -> None:
        """Block until the caller may make one call."""
        if self._interval == 0:
            return
        with self._lock:
            now = self._clock()
            slot = max(now, self._next_slot)
            self._next_slot = slot + self._interval
        wait = slot - now
        if wait > 0:
            self._sleep(wait)


class ResilientProvider(PhotosProvider):
    """Adds rate limiting and retries to another provider.

    Reads retry on any :class:`TransientError`. Writes retry only on :class:`RateLimitError`,
    because a throttled request was not processed; other write failures are surfaced unchanged so
    the executor can stop and inspect the remote state.

    Args:
        inner: Provider to wrap.
        policy: Retry policy.
        limiter: Shared rate limiter for all calls.
        sleep: Sleep function (injectable for tests).
        rng: Random source in [0, 1) for jitter.
    """

    def __init__(
        self,
        inner: PhotosProvider,
        policy: RetryPolicy,
        limiter: RateLimiter,
        *,
        sleep: Callable[[float], None] = time.sleep,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self._inner = inner
        self._policy = policy
        self._limiter = limiter
        self._sleep = sleep
        self._rng = rng

    @property
    def name(self) -> str:
        """See :meth:`PhotosProvider.name`."""
        return self._inner.name

    @property
    def account(self) -> str:
        """See :meth:`PhotosProvider.account`."""
        return self._inner.account

    def _call(
        self, fn: Callable[[], T], description: str, retry_on: tuple[type[TransientError], ...]
    ) -> T:
        def limited() -> T:
            self._limiter.acquire()
            return fn()

        return call_with_retry(
            limited,
            self._policy,
            description=description,
            sleep=self._sleep,
            rng=self._rng,
            retry_on=retry_on,
        )

    def list_library_page(self, cursor: PageCursor) -> LibraryPage:
        """See :meth:`PhotosProvider.list_library_page`."""
        return self._call(
            lambda: self._inner.list_library_page(cursor), "library listing", (TransientError,)
        )

    def get_details(self, media_keys: Sequence[str]) -> dict[str, ItemDetails]:
        """See :meth:`PhotosProvider.get_details`."""
        keys = list(media_keys)
        return self._call(
            lambda: self._inner.get_details(keys),
            f"metadata for {len(keys)} items",
            (TransientError,),
        )

    def set_capture_time(self, media_key: str, dedup_key: str, target: CaptureTime) -> None:
        """See :meth:`PhotosProvider.set_capture_time`."""
        self._call(
            lambda: self._inner.set_capture_time(media_key, dedup_key, target),
            f"update of {media_key}",
            (RateLimitError,),
        )

    def item_url(self, media_key: str) -> str:
        """See :meth:`PhotosProvider.item_url`."""
        return self._inner.item_url(media_key)
