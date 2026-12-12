"""Dropbox folder scanning functionality."""

import time
from collections.abc import Callable
from functools import partial
from threading import Event
from typing import TYPE_CHECKING, Any
from unicodedata import normalize

if TYPE_CHECKING:
    import dropbox
    from dropbox.files import FileMetadata

from .config import Config
from .display import Status, count, print_fact, print_info, size
from .filters import check_filters
from .models import FilterOptions
from .utils import exponential_backoff_with_jitter, normalize_dropbox_path


class ScanError(RuntimeError):
    """Dropbox could not be fully listed; a partial scan must not be used."""


def _list_with_retries(request: Callable[[], Any], config: Config, stop_event: Event) -> Any:
    from dropbox.exceptions import ApiError, AuthError, RateLimitError

    for attempt in range(config.max_retries):
        if stop_event.is_set():
            raise InterruptedError("Scan interrupted")
        try:
            return request()
        except (ApiError, AuthError) as error:
            raise ScanError(f"Failed to scan Dropbox ({type(error).__name__}).") from None
        except Exception as error:
            if attempt == config.max_retries - 1:
                raise ScanError(f"Failed to scan Dropbox ({type(error).__name__}).") from None
            delay = exponential_backoff_with_jitter(
                attempt,
                config.backoff_base,
                config.backoff_factor,
                config.backoff_max,
            )
            if isinstance(error, RateLimitError) and error.backoff:
                delay = error.backoff
            if stop_event.wait(delay):
                raise InterruptedError("Scan interrupted") from error
    raise ScanError("No scan attempts configured")


def scan_dropbox(
    dbx: "dropbox.Dropbox",
    root_path: str,
    filters: FilterOptions,
    config: Config,
    stop_event: Event | None = None,
    *,
    compact: bool = False,
) -> tuple[list["FileMetadata"], int, int]:
    """
    Scan Dropbox folder recursively and return files to download.

    Args:
        dbx: Authenticated Dropbox client
        root_path: Root path to scan (empty string for entire Dropbox)
        filters: Filter options
        config: Application config

    Returns:
        Tuple of (files_to_download, skipped_dependency_count, skipped_other_count)
    """
    from dropbox.files import FileMetadata

    stop_event = stop_event if stop_event is not None else Event()

    status = None if compact else Status("listed")
    if status:
        status.show("reading the file list")

    skip_names = {name.casefold() for name in config.skip_dir_names}
    total_size = 0
    seen: set[str] = set()
    cursors: set[str] = set()
    api_root = normalize_dropbox_path(root_path)

    files: list[FileMetadata] = []
    total_scanned = 0
    skip_dependency = 0
    skip_other = 0

    # Start listing
    result = _list_with_retries(
        lambda: dbx.files_list_folder(api_root, recursive=True),
        config,
        stop_event,
    )

    start_time = time.monotonic()

    while True:
        for entry in result.entries:
            if stop_event.is_set():
                raise InterruptedError("Scan interrupted")
            if not isinstance(entry, FileMetadata):
                continue

            total_scanned += 1

            # Check filters
            if (
                not entry.path_lower
                or not entry.path_display
                or not entry.path_display.startswith("/")
            ):
                raise ScanError("Missing Dropbox file path. Run again to rescan.")
            should_skip, reason = check_filters(entry, filters, skip_names)

            if should_skip:
                if reason == "dependency":
                    skip_dependency += 1
                else:
                    skip_other += 1
                continue

            key = normalize("NFC", entry.path_display).casefold()
            if key in seen:
                raise ScanError("Duplicate destination in Dropbox listing. Run again to rescan.")
            seen.add(key)
            files.append(entry)
            total_size += entry.size

            # Update progress every 100 files, in place and at fixed widths.
            if status and total_scanned % 100 == 0:
                elapsed = time.monotonic() - start_time
                pace = total_scanned / elapsed if elapsed > 0 else 0
                status.show(f"{total_scanned:>9,} listed   {len(files):>9,} selected   "
                            f"{size(total_size):>10}   {pace:>6,.0f} per second")
                if not status.live:
                    print_info(f"{total_scanned:,} listed, {len(files):,} selected ({size(total_size)})")

        # Check for more results
        if not result.has_more:
            break

        cursor = result.cursor
        if not cursor or cursor in cursors:
            raise ScanError("Invalid or repeated Dropbox cursor. Run again to rescan.")
        cursors.add(cursor)
        result = _list_with_retries(
            partial(dbx.files_list_folder_continue, cursor),
            config,
            stop_event,
        )

    if stop_event.is_set():
        raise InterruptedError("Scan interrupted")
    if compact:
        print_info(f"Selected {len(files):,} files ({size(total_size)})")
        return files, skip_dependency, skip_other

    assert status is not None  # set whenever the output is not compact
    status.done(count(total_scanned, "file"))
    print_fact("selected", f"{count(len(files), 'file')} · {size(total_size)}")
    skipped = []
    if skip_dependency:
        skipped.append(f"{skip_dependency:,} in build folders")
    if skip_other:
        skipped.append(f"{skip_other:,} by filters")
    if skipped:
        print_fact("skipped", " · ".join(skipped))
    return files, skip_dependency, skip_other
