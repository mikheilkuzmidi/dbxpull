"""Run with an installed dbxpull on macOS or Linux. No account or network needed."""

import argparse
import contextlib
import json
import os
import resource
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace

from dropbox.files import FileMetadata

from dbxpull.config import Config
from dbxpull.downloader import run_backup
from dbxpull.models import DownloadStats, FilterOptions
from dbxpull.scanner import scan_dropbox


class Listing:
    """Generate SDK metadata one page at a time. No payloads or download method."""

    def __init__(self, count, page_size):
        self.count = count
        self.page_size = page_size
        self.offset = 0
        self.pages = 0

    def files_list_folder(self, root, recursive):
        assert root == "" and recursive and self.pages == 0
        return self.page()

    def files_list_folder_continue(self, cursor):
        assert cursor == str(self.offset)
        return self.page()

    def page(self):
        end = min(self.offset + self.page_size, self.count)
        stamp = datetime(2026, 1, 1)
        entries = []
        for index in range(self.offset, end):
            name = f"file-{index:08d}.bin"
            path = f"/archive/{index // 1000}/{name}"
            entries.append(
                FileMetadata(
                    name=name,
                    path_display=path,
                    path_lower=path,
                    id=f"id:{index}",
                    client_modified=stamp,
                    server_modified=stamp,
                    rev=f"{index + 1:011x}",
                    size=1024,
                    content_hash="0" * 64,
                )
            )
        self.offset = end
        self.pages += 1
        return SimpleNamespace(entries=entries, has_more=end < self.count, cursor=str(end))


def peak_mib():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return round(rss / (1024**2 if sys.platform == "darwin" else 1024), 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=700_000)
    parser.add_argument("--page-size", type=int, default=1000)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    if min(args.files, args.page_size, args.workers) < 1 or args.workers > 20:
        parser.error("Use positive sizes and 1 to 20 workers.")
    dbx = Listing(args.files, args.page_size)
    filters = FilterOptions(dry_run=True)
    stats = DownloadStats()
    with tempfile.TemporaryDirectory() as directory, open(os.devnull, "w") as sink:
        config = Config(dest_root=directory, max_concurrent_downloads=args.workers)
        start = time.perf_counter()
        # Keep progress calculations enabled to catch quadratic regressions.
        with contextlib.redirect_stdout(sink):
            files, deps, other = scan_dropbox(dbx, "", filters, config)
            scanned = time.perf_counter()
            scan_peak = peak_mib()
            assert len(files) == dbx.offset == args.files and deps == other == 0
            assert dbx.pages == (args.files + args.page_size - 1) // args.page_size
            run_backup(dbx, files, filters, stats, Event(), config)
            finished = time.perf_counter()
        assert not list(Path(directory).iterdir())
        assert stats.files_planned == stats.files_processed == stats.files_total == args.files
        assert stats.bytes_planned == stats.bytes_total == args.files * 1024
        assert stats.files_downloaded == stats.files_verified == stats.files_failed == 0
        assert 0 < stats.peak_in_flight <= args.workers * 2
        print(
            json.dumps(
                {
                    "python": sys.version.split()[0],
                    "files": len(files),
                    "pages": dbx.pages,
                    "page_size": args.page_size,
                    "planned": stats.files_planned,
                    "bytes_planned": stats.bytes_planned,
                    "failed": stats.files_failed,
                    "downloaded": stats.files_downloaded,
                    "verified": stats.files_verified,
                    "workers": args.workers,
                    "peak_in_flight": stats.peak_in_flight,
                    "bound": 2 * args.workers,
                    "scan_seconds": round(scanned - start, 3),
                    "schedule_seconds": round(finished - scanned, 3),
                    "total_seconds": round(finished - start, 3),
                    "scan_peak_mib": scan_peak,
                    "peak_mib": peak_mib(),
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
