"""Download engine for dbxpull."""

import contextlib
import logging
import os
import secrets
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import dropbox
    from dropbox.files import FileMetadata

from .config import Config
from .destination import Destination, DestinationChanged, destination_path, snapshot
from .display import ProgressDisplay, print_header, print_note, print_warning
from .integrity import IntegrityError, require_content_hash, verify_file
from .models import DownloadStats, FilterOptions
from .rate_limiter import AdaptiveRateLimiter
from .utils import exponential_backoff_with_jitter, human_size, is_tty

logger = logging.getLogger(__name__)


class Downloader:
    """Download, read back and verify a file before replacing its destination."""

    def __init__(
        self,
        dbx: "dropbox.Dropbox",
        limiter: AdaptiveRateLimiter,
        stats: DownloadStats,
        stop_event: Event,
        config: Config,
    ):
        self.dbx = dbx
        self.limiter = limiter
        self.stats = stats
        self.stop_event = stop_event
        self.config = config

    def download_file(
        self,
        entry: "FileMetadata",
        dest: Path,
        target: Destination | None = None,
    ) -> bool:
        """Return True only after stored bytes match the scanned Dropbox revision."""
        if self.stop_event.is_set():
            return False

        slot = self.stats.start_download(entry.path_display, entry.size)
        try:
            expected_hash = require_content_hash(entry.content_hash)
            if not entry.rev:
                raise IntegrityError("Missing Dropbox revision; file cannot be verified")
            if target is None:
                target = Destination(Path(self.config.dest_root), dest, snapshot(dest))
            with target.open_parent():
                if target.before is not None:
                    # Size mismatches and direct downloads have no resume hash yet.
                    target.initial_hash(self.stop_event)
                return self._transfer(entry, target, expected_hash, slot)
        except (OSError, ValueError) as error:
            logger.error("Cannot download %s: %s", entry.path_display, type(error).__name__)
            if isinstance(error, IntegrityError):
                self.stats.increment("integrity_failures")
            return False
        finally:
            self.stats.finish_download(slot)

    def _transfer(
        self,
        entry: "FileMetadata",
        target: Destination,
        expected_hash: str,
        slot: int,
    ) -> bool:
        from dropbox.exceptions import RateLimitError

        for attempt in range(self.config.max_retries):
            tmp_path = None
            try:
                self.limiter.wait(self.stop_event)
                if self.stop_event.is_set():
                    return False
                self.stats.update_download(slot, 0)
                logger.debug("Downloading: %s (%s)", entry.path_display, human_size(entry.size))
                metadata, response = self.dbx.files_download(f"rev:{entry.rev}")
                with contextlib.closing(response):
                    if (
                        metadata.id != entry.id
                        or metadata.rev != entry.rev
                        or metadata.size != entry.size
                        or require_content_hash(metadata.content_hash) != expected_hash
                    ):
                        raise IntegrityError("Download metadata does not match scanned revision")
                    target.check()
                    candidate = target.path.with_name(f".dbxpull-{secrets.token_hex(12)}.part")
                    descriptor = target.create(candidate)
                    tmp_path = candidate
                    with os.fdopen(descriptor, "wb") as stream:
                        downloaded = 0
                        for chunk in response.iter_content(self.config.chunk_size):
                            if self.stop_event.is_set():
                                return False
                            if chunk:
                                downloaded += len(chunk)
                                if downloaded > entry.size:
                                    raise IntegrityError("Download exceeds expected size")
                                stream.write(chunk)
                                self.stats.update_download(slot, downloaded)
                        stream.flush()
                        os.fsync(stream.fileno())
                # Read back the stored file, not just the incoming network buffers.
                target.check()
                temp_info = snapshot(tmp_path)
                if temp_info is None:
                    raise DestinationChanged("Temporary file disappeared")
                verify_file(tmp_path, entry.size, expected_hash, self.stop_event)
                if self.stop_event.is_set():
                    return False
                try:
                    saved = target.publish(
                        tmp_path, temp_info, self.config.conflict, self.stop_event
                    )
                except OSError as error:
                    # Retrying publication could create extra copies of an edit.
                    logger.error("Cannot publish %s: %s", entry.path_display, type(error).__name__)
                    return False
                if saved:
                    self.stats.increment("copies_saved")
                    try:
                        self.stats.note_copy(
                            Path(saved).resolve().relative_to(Path(self.config.dest_root).resolve()).as_posix())
                    except (TypeError, ValueError):
                        self.stats.note_copy(Path(saved).name)
                elif target.before is not None:
                    self.stats.increment("copies_replaced")
                self.stats.increment("files_verified")
                self.limiter.record_success()
                return True
            except InterruptedError:
                return False
            except DestinationChanged:
                logger.error("Local destination changed: %s", entry.path_display)
                return False
            except Exception as error:
                if isinstance(error, IntegrityError):
                    self.stats.increment("integrity_failures")
                if isinstance(error, RateLimitError):
                    self.stats.increment("rate_limit_hits")
                    self.limiter.record_rate_limit()
                if attempt == self.config.max_retries - 1:
                    logger.error(
                        "Failed to download %s after %d attempts: %s",
                        entry.path_display,
                        self.config.max_retries,
                        type(error).__name__,
                    )
                    return False
                self.stats.increment("retries_total")
                wait_time = exponential_backoff_with_jitter(
                    attempt,
                    self.config.backoff_base,
                    self.config.backoff_factor,
                    self.config.backoff_max,
                )
                if isinstance(error, RateLimitError) and error.backoff:
                    wait_time = error.backoff
                logger.warning(
                    "Error downloading %s: %s, retrying in %.1fs",
                    entry.path_display,
                    type(error).__name__,
                    wait_time,
                )
                if self.stop_event.wait(wait_time):
                    return False
            finally:
                if tmp_path is not None:
                    target.remove(tmp_path)
        return False


def run_backup(
    dbx: "dropbox.Dropbox",
    files: list["FileMetadata"],
    filters: FilterOptions,
    stats: DownloadStats,
    stop_event: Event,
    config: Config,
    *,
    compact: bool = False,
) -> None:
    """Run parallel downloads with mandatory verification on downloads and resume."""
    max_bytes = int(config.max_gb_per_run * 1e9) if config.max_gb_per_run > 0 else 0
    stats.files_total = len(files)
    stats.bytes_total = sum(f.size for f in files)
    limiter = AdaptiveRateLimiter(config.min_download_delay)
    display = ProgressDisplay(stats, limiter, config.max_concurrent_downloads, dry_run=filters.dry_run)
    downloader = Downloader(dbx, limiter, stats, stop_event, config)

    if not compact:
        print_header("Dry run" if filters.dry_run else "Download")
        workers = config.max_concurrent_downloads
        print_note(f"Started {datetime.now().strftime('%H:%M:%S')} with {workers} "
                   f"worker{'' if workers == 1 else 's'}.")
        if filters.dry_run:
            print_note("Nothing is downloaded. Local files are verified and downloads are planned.")
        else:
            print_note("Every file is verified against its Dropbox content hash.")
        print()

    show_progress = not compact and is_tty()
    if show_progress:
        display.start()
    reserved_bytes = 0
    budget_lock = Lock()
    dest_root = Path(config.dest_root)

    def process_file(entry: "FileMetadata") -> str:
        nonlocal reserved_bytes
        if stop_event.is_set():
            return "cancelled"
        dest = destination_path(dest_root, entry.path_display)
        expected_hash = require_content_hash(entry.content_hash)
        if not entry.rev:
            raise IntegrityError("Missing Dropbox revision")
        before = snapshot(dest)
        target = Destination(dest_root, dest, before)
        if before is not None:
            try:
                if before.st_size == entry.size and target.initial_hash(stop_event) == expected_hash:
                    stats.increment("files_verified")
                    return "exists"
            except InterruptedError:
                return "cancelled"
            stats.increment("files_conflicting")
            logger.warning("Local file differs: %s", entry.path_display)
            if compact:
                reason = "Hash mismatch" if before.st_size == entry.size else "Size mismatch"
                print_warning(f"{reason}: {entry.path_display.lstrip('/')}")

        # Reserve the whole file so concurrent workers cannot exceed the budget.
        with budget_lock:
            if config.max_gb_per_run > 0 and reserved_bytes + entry.size > max_bytes:
                return "limit"
            reserved_bytes += entry.size
        if filters.dry_run:
            return "dry"
        success = False
        try:
            success = downloader.download_file(entry, dest, target)
            return "ok" if success else "fail"
        finally:
            if not success:
                with budget_lock:
                    reserved_bytes -= entry.size

    def record(entry: "FileMetadata", result: str) -> None:
        if result == "exists":
            stats.increment("files_skipped_exists")
            stats.increment("bytes_skipped", entry.size)
        elif result == "ok":
            stats.increment("files_downloaded")
            stats.increment("bytes_downloaded", entry.size)
        elif result == "dry":
            stats.increment("files_planned")
            stats.increment("bytes_planned", entry.size)
        elif result == "limit":
            stats.increment("files_deferred")
        elif not stop_event.is_set():
            stats.increment("files_failed")

    # Keep one extra batch ready. Stop feeding on cancellation but account for
    # any workers that committed a file while the signal was being delivered.
    pending: dict[Future[str], FileMetadata] = {}
    remaining = iter(files)
    workers = config.max_concurrent_downloads
    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            while True:
                while not stop_event.is_set() and len(pending) < 2 * workers:
                    entry = next(remaining, None)
                    if entry is None:
                        break
                    pending[executor.submit(process_file, entry)] = entry
                stats.peak_in_flight = max(stats.peak_in_flight, len(pending))
                if stop_event.is_set():
                    for future in list(pending):
                        if future.cancel():
                            del pending[future]
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED, timeout=0.2)
                for future in done:
                    item = pending.pop(future)
                    try:
                        record(item, future.result())
                    except Exception as error:
                        logger.error(
                            "Failed processing %s: %s", item.path_display, type(error).__name__
                        )
                        stats.increment("files_failed")
    finally:
        if show_progress:
            display.stop()
