"""Scan pipeline: enumerate the library, fetch filenames, then classify every image.

Network phases (enumeration, metadata lookup) write into the SQLite cache; the processing phase
reads only from the cache, so it can run fully offline and has an exact total for progress.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from itertools import islice

from google_photos_date_auditor.comparator import ComparisonSettings, audit_record
from google_photos_date_auditor.models import (
    MISMATCH_CATEGORIES,
    AuditResult,
    Category,
    ItemDetails,
    LibraryItem,
    MediaRecord,
)
from google_photos_date_auditor.parsers import ParserRegistry
from google_photos_date_auditor.progress import Progress
from google_photos_date_auditor.providers.base import PageCursor, PhotosProvider, ProviderError
from google_photos_date_auditor.storage import MetadataStore, ScanScope, ScanState

logger = logging.getLogger(__name__)

URL_PREFIX_META = "url_prefix"


class ScanError(RuntimeError):
    """The scan cannot proceed as requested (e.g. nothing to resume, incomplete cache)."""


@dataclass(frozen=True, slots=True)
class ScanOptions:
    """How to run a scan.

    Attributes:
        scope: Date range and image limit.
        resume: Continue the latest scan instead of starting a new one.
        offline: Use only the cache (no provider calls).
        num_workers: Threads for classification.
        num_download_workers: Concurrent metadata lookups.
        details_batch_size: Items per metadata lookup.
        chunk_size: Records per classification task.
    """

    scope: ScanScope
    resume: bool = False
    offline: bool = False
    num_workers: int = 8
    num_download_workers: int = 4
    details_batch_size: int = 250
    chunk_size: int = 500


def bounded_map[In, Out](
    pool: ThreadPoolExecutor,
    fn: Callable[[In], Out],
    inputs: Iterable[In],
    max_in_flight: int,
) -> Iterator[tuple[In, Out]]:
    """Run ``fn`` over ``inputs`` with at most ``max_in_flight`` pending tasks.

    Yields ``(input, output)`` pairs in completion order. Inputs are consumed lazily, so
    arbitrarily large inputs do not accumulate in memory. The first exception is re-raised after
    pending tasks are cancelled.
    """
    iterator = iter(inputs)
    pending: dict[Future[Out], In] = {}

    def fill() -> None:
        for item in islice(iterator, max(0, max_in_flight - len(pending))):
            pending[pool.submit(fn, item)] = item

    fill()
    try:
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                item = pending.pop(future)
                yield item, future.result()
            fill()
    finally:
        for future in pending:
            future.cancel()


class Scanner:
    """Runs the scan phases against one cache and (unless offline) one provider.

    Args:
        store: Metadata cache.
        provider: Backend, or ``None`` for offline processing.
        registry: Filename parsers.
        progress: Progress bar factory.
    """

    def __init__(
        self,
        store: MetadataStore,
        provider: PhotosProvider | None,
        registry: ParserRegistry,
        progress: Progress,
    ) -> None:
        self._store = store
        self._provider = provider
        self._registry = registry
        self._progress = progress

    def _require_provider(self) -> PhotosProvider:
        if self._provider is None:
            raise ScanError("this step needs network access, but the scan runs --offline")
        return self._provider

    def prepare(self, options: ScanOptions) -> ScanState:
        """Select or create the scan to work on.

        Raises:
            ScanError: If offline/resume preconditions are not met.
        """
        latest = self._store.latest_scan()
        if options.offline:
            if latest is None:
                raise ScanError("no cached scan to process offline; run 'scan' online first")
            pending = self._store.detail_counts(latest.scan_id)["pending"]
            if not latest.enumeration_complete or pending:
                raise ScanError(
                    "the cached scan is incomplete (enumeration unfinished or filenames missing); "
                    "run 'scan --resume' online to finish it before processing offline"
                )
            return latest
        provider = self._require_provider()
        if options.resume:
            if latest is None:
                raise ScanError("there is no previous scan to resume")
            if latest.scope != options.scope:
                raise ScanError(
                    "--resume needs the same --from-date/--to-date/--max-images as the "
                    "interrupted scan"
                )
            if latest.account.casefold() != provider.account.casefold():
                raise ScanError("the cached scan belongs to a different account")
            return latest
        self._store.set_meta(URL_PREFIX_META, provider.item_url(""))
        self._store.set_meta("account", provider.account)
        return self._store.start_scan(options.scope, provider.account, provider.name)

    def enumerate(self, scan: ScanState) -> int:
        """List the library into the cache (resumable). Returns the number of distinct images."""
        scope = scan.scope
        count = self._store.count_images(scan.scan_id)
        if scan.enumeration_complete:
            return count
        provider = self._require_provider()
        cursor = scan.cursor or PageCursor(
            before_ms=scope.to_ms - 1 if scope.to_ms is not None else None
        )
        resuming = scan.cursor is not None
        with self._progress.counter("Enumerating library", initial=count) as bar:
            while True:
                try:
                    page = provider.list_library_page(cursor)
                except ProviderError:
                    if not (resuming and cursor.page_id and cursor.before_ms is not None):
                        raise
                    # A page token saved before an interruption may have expired. Continue from
                    # the timestamp instead; including that instant again only adds duplicates,
                    # which the cache de-duplicates.
                    logger.warning("saved page token rejected; resuming from its timestamp")
                    cursor = PageCursor(page_id=None, before_ms=cursor.before_ms + 1)
                    page = provider.list_library_page(cursor)
                resuming = False
                items, reached_lower = self._in_scope(page.items, scope)
                if scope.max_images is not None:
                    items, reached_limit = _limit_images(items, scope.max_images - count)
                else:
                    reached_limit = False
                complete = page.next_cursor is None or reached_lower or reached_limit
                self._store.record_page(
                    scan.scan_id, items, None if complete else page.next_cursor, complete
                )
                new_count = self._store.count_images(scan.scan_id)
                bar.update(new_count - count)
                count = new_count
                if complete:
                    break
                assert page.next_cursor is not None  # not complete implies a next page
                cursor = page.next_cursor
        logger.info("enumeration complete: %d images", count)
        return count

    @staticmethod
    def _in_scope(items: Sequence[LibraryItem], scope: ScanScope) -> tuple[list[LibraryItem], bool]:
        reached_lower = scope.from_ms is not None and any(
            item.capture is not None and item.capture.timestamp_ms < scope.from_ms for item in items
        )
        return [item for item in items if scope.contains(item.capture)], reached_lower

    def fetch_details(self, scan: ScanState, options: ScanOptions) -> None:
        """Fetch filenames for all images still pending (resumable)."""
        pending = self._store.detail_counts(scan.scan_id)["pending"]
        if pending == 0:
            return
        provider = self._require_provider()

        def batches() -> Iterator[list[str]]:
            after: str | None = None
            while True:
                keys = self._store.pending_detail_keys(
                    scan.scan_id, after, options.details_batch_size
                )
                if not keys:
                    return
                yield keys
                after = keys[-1]

        def fetch(keys: list[str]) -> dict[str, ItemDetails]:
            return provider.get_details(keys)

        workers = options.num_download_workers
        with (
            self._progress.bar("Fetching metadata", pending) as bar,
            ThreadPoolExecutor(max_workers=workers, thread_name_prefix="metadata") as pool,
        ):
            try:
                for keys, details in bounded_map(pool, fetch, batches(), workers * 2):
                    self._store.save_details(keys, details)
                    bar.update(len(keys))
            except BaseException:
                pool.shutdown(wait=True, cancel_futures=True)
                raise
        missing = self._store.detail_counts(scan.scan_id)["missing"]
        if missing:
            logger.warning(
                "%d images returned no metadata and are reported as inaccessible", missing
            )

    def process(
        self, scan: ScanState, options: ScanOptions, comparison: ComparisonSettings
    ) -> dict[str, int]:
        """Classify every cached image of the scan. Returns counts per category value.

        ``comparison.timezone`` is used only for images without a zone of their own.
        """
        total = self._store.count_images(scan.scan_id)
        prefix = self._store.get_meta(URL_PREFIX_META) or "https://photos.google.com/photo/"
        self._store.replace_results(scan.scan_id, [])

        def url_for(key: str) -> str:
            return f"{prefix}{key}"

        def classify(records: list[MediaRecord]) -> list[AuditResult]:
            return [audit_record(r, self._registry, comparison) for r in records]

        mismatches = errors = 0
        workers = options.num_workers
        with (
            self._progress.bar("Comparing timestamps", total) as bar,
            ThreadPoolExecutor(max_workers=workers, thread_name_prefix="compare") as pool,
        ):
            chunks = self._store.iter_records(scan.scan_id, url_for, options.chunk_size)
            try:
                for _records, results in bounded_map(pool, classify, chunks, workers * 2):
                    self._store.save_results(scan.scan_id, results)
                    mismatches += sum(r.category in MISMATCH_CATEGORIES for r in results)
                    errors += sum(r.category is Category.PROCESSING_ERROR for r in results)
                    bar.set_postfix(mismatches=mismatches, errors=errors, refresh=False)
                    bar.update(len(results))
            except BaseException:
                pool.shutdown(wait=True, cancel_futures=True)
                raise
        return self._store.category_counts(scan.scan_id)


def _limit_images(items: list[LibraryItem], remaining: int) -> tuple[list[LibraryItem], bool]:
    """Keep items until ``remaining`` images are included; videos don't count."""
    if remaining <= 0:
        return [], True
    kept = []
    images = 0
    for item in items:
        if not item.is_video:
            if images == remaining:
                return kept, True
            images += 1
        kept.append(item)
    return kept, images >= remaining
