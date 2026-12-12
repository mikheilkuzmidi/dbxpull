"""Content-hash, stored-file verification and download failure regressions."""

import hashlib
import os
from datetime import datetime
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest
from dropbox.exceptions import RateLimitError
from dropbox.files import FileMetadata

from dbxpull.config import Config
from dbxpull.downloader import Downloader, destination_path, run_backup
from dbxpull.integrity import BLOCK_SIZE, IntegrityError, content_hash, verify_file
from dbxpull.models import DownloadStats, FilterOptions
from dbxpull.rate_limiter import AdaptiveRateLimiter

# Golden values generated with DropboxContentHasher in Dropbox SDK 12.2.2.
# Keeping the vectors here also tests older supported SDKs without that helper.
HASH_VECTORS = {
    0: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    1: "1406e05881e299367766d313e26c05564ec91bf721d31726bd6e46e60689539a",
    4194303: "99784285b9f600a39f815b655325968cd32cc753af9786ed51c2d03e50be07ad",
    4194304: "894bbb52d1212d6bcbe9967f1a2169138c4d4af0c8dfbaeae86cd1d3f0c03faf",
    4194305: "9eb62f609dee341fdcc4521fd6d5a78d9e5c5bb36d844618d9e8d1b32f28ba95",
    8388608: "4c833f46fdaee9f5022ee03154edbd32606ddb329f9f55546bc33eea1a30ffe5",
    8388645: "f597187dca91940f54257a374b9df1293b474be1b327caad124fe3fdd3794162",
}


def reference_hash(data):
    """Construct server-side test metadata independently of the file reader."""
    hashes = [hashlib.sha256(data[i:i + 4194304]).digest()
              for i in range(0, len(data), 4194304)]
    return hashlib.sha256(b"".join(hashes)).hexdigest()


def metadata(data=b"correct bytes", path="/folder/file.txt", rev="123456789ab"):
    return FileMetadata(
        name=path.rsplit("/", 1)[-1], id="id:" + rev, rev=rev,
        client_modified=datetime(2026, 1, 1), server_modified=datetime(2026, 1, 1),
        size=len(data), path_lower=path.lower(), path_display=path,
        content_hash=reference_hash(data),
    )


class Response:
    def __init__(self, data, stop=None, error=None):
        self.data, self.stop, self.error = data, stop, error
        self.closed = False

    def iter_content(self, chunk_size):
        yield b""  # requests can emit keep-alive chunks
        for start in range(0, len(self.data), chunk_size):
            if self.stop:
                self.stop.set()
            yield self.data[start:start + chunk_size]
        if self.error:
            raise self.error

    def close(self):
        self.closed = True


@pytest.fixture
def context(tmp_path):
    config = Config(dest_root=str(tmp_path), max_retries=2, backoff_base=0,
                    backoff_max=0, min_download_delay=0, chunk_size=7)
    stats, stop, dbx = DownloadStats(), Event(), Mock()
    downloader = Downloader(dbx, AdaptiveRateLimiter(0), stats, stop, config)
    return downloader, dbx, stats, stop, config


@pytest.mark.parametrize("size", [0, 1, BLOCK_SIZE - 1, BLOCK_SIZE, BLOCK_SIZE + 1,
                                  2 * BLOCK_SIZE, 2 * BLOCK_SIZE + 37])
def test_hash_matches_dropbox_reference(tmp_path, size):
    data = (bytes(range(256)) * (size // 256 + 1))[:size]
    path = tmp_path / "fixture"
    path.write_bytes(data)
    assert reference_hash(data) == HASH_VECTORS[size]
    assert content_hash(path) == (size, HASH_VECTORS[size])
    verify_file(path, size, HASH_VECTORS[size])


def test_empty_file_known_hash(tmp_path):
    path = tmp_path / "empty"
    path.touch()
    assert content_hash(path) == (
        0, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    )


@pytest.mark.parametrize("bad_hash", [None, "", "x" * 64, "a" * 63])
def test_missing_or_invalid_hash_fails_closed(tmp_path, bad_hash):
    path = tmp_path / "data"
    path.write_bytes(b"data")
    with pytest.raises(IntegrityError):
        verify_file(path, 4, bad_hash)


def test_cancellation_during_hash(tmp_path):
    stop = Event()
    stop.set()
    path = tmp_path / "file"
    path.write_bytes(b"content")
    with pytest.raises(InterruptedError):
        content_hash(path, stop)


@pytest.mark.parametrize("data", [b"", b"correct bytes", b"a" * (BLOCK_SIZE + 11)])
def test_download_verified_before_publish(context, tmp_path, data):
    downloader, dbx, stats, _, config = context
    config.chunk_size = 8191
    entry, response = metadata(data), Response(data)
    dbx.files_download.return_value = (entry, response)
    dest = tmp_path / "result"
    assert downloader.download_file(entry, dest)
    assert dest.read_bytes() == data
    assert stats.files_verified == 1
    assert response.closed
    assert stats.active_count == 0
    assert not list(tmp_path.glob("*.part"))
    dbx.files_download.assert_called_once_with("rev:" + entry.rev)


@pytest.mark.parametrize("bad", [b"wrong content", b"short", b"too long" * 10])
def test_corrupt_download_retried_then_succeeds(context, tmp_path, bad):
    downloader, dbx, stats, _, _ = context
    entry = metadata()
    responses = [Response(bad), Response(b"correct bytes")]
    dbx.files_download.side_effect = [(entry, r) for r in responses]
    dest = tmp_path / "result"
    assert downloader.download_file(entry, dest)
    assert dest.read_bytes() == b"correct bytes"
    assert stats.integrity_failures == 1
    assert stats.retries_total == 1
    assert all(r.closed for r in responses)


@pytest.mark.parametrize("existing", [False, True])
def test_retry_exhaustion_never_publishes_corruption(context, tmp_path, existing):
    downloader, dbx, stats, _, _ = context
    entry, dest = metadata(), tmp_path / "result"
    if existing:
        dest.write_bytes(b"previous version")
    responses = [Response(b"wrong content"), Response(b"wrong content")]
    dbx.files_download.side_effect = [(entry, r) for r in responses]
    assert not downloader.download_file(entry, dest)
    assert dest.read_bytes() == b"previous version" if existing else not dest.exists()
    assert stats.files_verified == 0
    assert stats.integrity_failures == 2
    assert stats.active_count == 0
    assert not list(tmp_path.glob("*.part"))
    assert all(r.closed for r in responses)


def test_verifies_disk_bytes_not_only_response(context, tmp_path, monkeypatch):
    import dbxpull.downloader as module
    downloader, dbx, stats, _, _ = context
    entry = metadata()
    dbx.files_download.side_effect = lambda *_: (entry, Response(b"correct bytes"))
    real_verify = module.verify_file

    def corrupt_then_verify(path, *args):
        path.write_bytes(b"wrong content")
        return real_verify(path, *args)

    monkeypatch.setattr(module, "verify_file", corrupt_then_verify)
    assert not downloader.download_file(entry, tmp_path / "result")
    assert stats.integrity_failures == 2
    assert not (tmp_path / "result").exists()


@pytest.mark.parametrize("field,value", [("rev", "abcdef12345"), ("id", "id:other"),
                                         ("size", 20), ("content_hash", "0" * 64)])
def test_response_metadata_must_match_scanned_revision(context, tmp_path, field, value):
    downloader, dbx, stats, _, _ = context
    returned = metadata()
    setattr(returned, field, value)
    response = Response(b"correct bytes")
    dbx.files_download.return_value = (returned, response)
    assert not downloader.download_file(metadata(), tmp_path / "result")
    assert response.closed
    assert stats.files_verified == 0


def test_interruption_cleans_partial_and_closes_response(context, tmp_path):
    downloader, dbx, stats, stop, _ = context
    entry, response = metadata(), Response(b"correct bytes", stop=stop)
    dbx.files_download.return_value = (entry, response)
    dest = tmp_path / "result"
    assert not downloader.download_file(entry, dest)
    assert not dest.exists()
    assert not list(tmp_path.glob("*.part"))
    assert response.closed
    assert stats.active_count == 0


def test_interrupted_stream_retries(context, tmp_path):
    downloader, dbx, stats, _, _ = context
    entry = metadata()
    responses = [Response(b"correct", error=ConnectionError("connection lost")),
                 Response(b"correct bytes")]
    dbx.files_download.side_effect = [(entry, r) for r in responses]
    assert downloader.download_file(entry, tmp_path / "result")
    assert stats.retries_total == 1
    assert all(r.closed for r in responses)


def test_rate_limit_retries_are_bounded(context, tmp_path):
    downloader, dbx, stats, _, _ = context
    dbx.files_download.side_effect = RateLimitError("request", backoff=0)
    assert not downloader.download_file(metadata(), tmp_path / "result")
    assert dbx.files_download.call_count == 2
    assert stats.rate_limit_hits == 2
    assert stats.retries_total == 1


def test_write_failure_keeps_existing_destination(context, tmp_path, monkeypatch):
    downloader, dbx, _, _, _ = context
    entry = metadata()
    dbx.files_download.side_effect = lambda *_: (entry, Response(b"correct bytes"))
    dest = tmp_path / "result"
    dest.write_bytes(b"old file")
    monkeypatch.setattr("dbxpull.downloader.os.fsync", Mock(side_effect=OSError("disk full")))
    assert not downloader.download_file(entry, dest)
    assert dest.read_bytes() == b"old file"
    assert not list(tmp_path.glob("*.part"))


@pytest.mark.parametrize("existing,expected_downloads", [(b"correct bytes", 0),
                                                        (b"wrong content", 1), (b"short", 1)])
def test_resume_checks_hash_not_only_size(context, tmp_path, existing, expected_downloads):
    _, dbx, stats, stop, config = context
    entry = metadata(path="/file.txt")
    (tmp_path / "file.txt").write_bytes(existing)
    dbx.files_download.return_value = (entry, Response(b"correct bytes"))
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    assert stats.files_downloaded == expected_downloads
    assert stats.files_skipped_exists == 1 - expected_downloads
    assert stats.files_verified == 1
    assert stats.files_failed == 0
    assert (tmp_path / "file.txt").read_bytes() == b"correct bytes"


def test_real_part_filename_does_not_collide(context, tmp_path):
    _, dbx, stats, stop, config = context
    entries = [metadata(b"one", "/file", "11111111111"),
               metadata(b"two", "/file.part", "22222222222")]
    mapping = {"rev:" + e.rev: (e, Response(data)) for e, data in zip(entries, [b"one", b"two"], strict=True)}
    dbx.files_download.side_effect = lambda path: mapping[path]
    run_backup(dbx, entries, FilterOptions(), stats, stop, config)
    assert (tmp_path / "file").read_bytes() == b"one"
    assert (tmp_path / "file.part").read_bytes() == b"two"
    assert stats.files_verified == 2


def test_dry_run_does_not_claim_download_or_verification(context, tmp_path):
    _, dbx, stats, stop, config = context
    run_backup(dbx, [metadata()], FilterOptions(dry_run=True), stats, stop, config)
    assert stats.files_downloaded == stats.files_verified == stats.bytes_downloaded == 0
    assert stats.files_planned == 1
    dbx.files_download.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_parallel_budget_never_reports_full_completion(context):
    _, dbx, stats, stop, config = context
    config.max_gb_per_run = 13 / 1e9
    entries = [metadata(path=f"/file{i}", rev=f"{i + 1:011x}") for i in range(10)]
    mapping = {"rev:" + e.rev: e for e in entries}
    dbx.files_download.side_effect = lambda path: (mapping[path], Response(b"correct bytes"))
    run_backup(dbx, entries, FilterOptions(), stats, stop, config)
    assert stats.files_downloaded == stats.files_verified == 1
    assert stats.bytes_downloaded == 13
    assert stats.files_deferred == 9


@pytest.mark.parametrize("path", ["/../outside", "//absolute", "/folder/../../escape", "/C:/file", "/a\\b"])
def test_rejects_unsafe_paths(tmp_path, path):
    with pytest.raises(ValueError):
        destination_path(tmp_path, path)


def test_rejects_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError):
        destination_path(root, "/link/outside")


def test_missing_hash_existing_file_is_failure(context, tmp_path):
    _, dbx, stats, stop, config = context
    entry = metadata(path="/file")
    entry.content_hash = None
    (tmp_path / "file").write_bytes(b"correct bytes")
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    assert stats.files_failed == 1
    assert stats.files_verified == stats.files_skipped_exists == 0
    dbx.files_download.assert_not_called()


@pytest.mark.parametrize("policy", ["keep", "replace"])
@pytest.mark.parametrize("start", [None, b"old"])
def test_edit_during_download_is_never_replaced(context, tmp_path, policy, start):
    _, dbx, stats, stop, config = context
    config.conflict = policy
    dest = tmp_path / "item"
    if start:
        dest.write_bytes(start)
    entry = metadata(path="/item")

    class Edit(Response):
        def iter_content(self, chunk_size):
            yield from super().iter_content(chunk_size)
            dest.write_bytes(b"new")

    dbx.files_download.return_value = entry, Edit(b"correct bytes")
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    assert stats.files_failed == 1 and stats.files_verified == 0
    assert dest.read_bytes() == b"new" and list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize("policy", ["keep", "replace"])
@pytest.mark.parametrize("remote", [b"server", b"correct bytes"], ids=["same-size", "other-size"])
@pytest.mark.parametrize("retry", [False, True], ids=["first", "retry"])
def test_edit_with_unchanged_metadata_stays_at_destination(
    context, tmp_path, monkeypatch, policy, remote, retry,
):
    """An in-place edit can land in the same filesystem timestamp tick."""
    _, dbx, stats, stop, config = context
    config.conflict = policy
    dest = tmp_path / "item"
    dest.write_bytes(b"before")
    before = dest.lstat()
    lstat = Path.lstat

    def same_tick(path):
        current = lstat(path)
        if path == dest and os.path.samestat(before, current) and before.st_size == current.st_size:
            return before
        return current

    monkeypatch.setattr(Path, "lstat", same_tick)
    entry = metadata(remote, path="/item")

    class Edit(Response):
        def iter_content(self, chunk_size):
            yield from super().iter_content(chunk_size)
            dest.write_bytes(b"edited")

    responses = [Edit(b"bad"), Response(remote)] if retry else [Edit(remote)]
    dbx.files_download.side_effect = [(entry, response) for response in responses]
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)

    assert dbx.files_download.call_count == len(responses)
    assert all(response.closed for response in responses)
    assert dest.read_bytes() == b"edited"
    assert list(tmp_path.iterdir()) == [dest]
    assert stats.files_failed == 1
    assert stats.files_verified == stats.files_downloaded == 0
    assert stats.copies_saved == stats.copies_replaced == 0


@pytest.mark.parametrize("policy", ["keep", "replace"])
def test_unreadable_local_recheck_aborts_publication(context, tmp_path, monkeypatch, policy):
    import dbxpull.destination as module

    _, dbx, stats, stop, config = context
    config.conflict = policy
    dest = tmp_path / "item"
    dest.write_bytes(b"local")
    entry = metadata(b"other", path="/item")
    dbx.files_download.return_value = entry, Response(b"other")
    original = module.hash_stream

    def read_local(source, event):
        if dbx.files_download.called:
            raise OSError("read failure")
        return original(source, event)

    monkeypatch.setattr(module, "hash_stream", read_local)
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    dbx.files_download.assert_called_once()
    assert stats.files_failed == 1 and stats.files_verified == 0
    assert dest.read_bytes() == b"local" and list(tmp_path.iterdir()) == [dest]


def test_matching_resume_reads_local_bytes_once(context, tmp_path, monkeypatch):
    import dbxpull.destination as module

    _, dbx, stats, stop, config = context
    entry = metadata(path="/item")
    (tmp_path / "item").write_bytes(b"correct bytes")
    reader = Mock(wraps=module.hash_stream)
    monkeypatch.setattr(module, "hash_stream", reader)
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    reader.assert_called_once()
    dbx.files_download.assert_not_called()
    assert stats.files_verified == stats.files_skipped_exists == 1


@pytest.mark.parametrize("where", ["directory", "file", "broken"])
def test_rejects_links_even_within_destination(context, tmp_path, where):
    _, dbx, stats, stop, config = context
    target = tmp_path / "other"
    target.write_bytes(b"correct bytes")
    if where == "directory":
        (tmp_path / "folder").symlink_to(tmp_path, target_is_directory=True)
    else:
        (tmp_path / "folder").mkdir()
        (tmp_path / "folder/other").symlink_to(target if where == "file" else tmp_path / "gone")
    run_backup(dbx, [metadata(path="/folder/other")], FilterOptions(), stats, stop, config)
    assert stats.files_failed == 1 and not stats.files_skipped_exists
    dbx.files_download.assert_not_called()
    assert target.read_bytes() == b"correct bytes"


def test_multiple_local_versions_survive(context, tmp_path):
    _, dbx, stats, stop, config = context
    entry = metadata(path="/work.txt")
    dbx.files_download.return_value = (entry, Response(b"correct bytes"))
    dest = tmp_path / "work.txt"
    for version in [b"my first edit", b"my second edit"]:
        dest.write_bytes(version)
        run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
        assert dest.read_bytes() == b"correct bytes"
    assert stats.copies_saved == stats.files_conflicting == 2
    assert sorted(p.read_bytes() for p in tmp_path.glob("work.txt.local-*")) == [
        b"my first edit", b"my second edit",
    ]


def test_original_survives_failed_preservation(context, tmp_path, monkeypatch):
    _, dbx, stats, stop, config = context
    dest = tmp_path / "work.txt"
    dest.write_bytes(b"edit")
    config.max_retries = 1
    entry = metadata(path="/work.txt")
    dbx.files_download.return_value = entry, Response(b"correct bytes")
    monkeypatch.setattr("os.fsync", Mock(side_effect=[None, OSError("disk full")]))
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    assert stats.files_failed == 1 and not stats.copies_saved
    assert dest.read_bytes() == b"edit" and list(tmp_path.iterdir()) == [dest]


def test_existing_sibling_is_never_overwritten(context, tmp_path, monkeypatch):
    _, dbx, stats, stop, config = context
    config.max_retries = 1
    dest = tmp_path / "item"
    dest.write_bytes(b"edit")
    previous = tmp_path / "item.local-taken"
    previous.write_bytes(b"keep")
    monkeypatch.setattr("secrets.token_hex", lambda n: "taken")
    entry = metadata(path="/item")
    dbx.files_download.return_value = entry, Response(b"correct bytes")
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    assert stats.files_failed == 1
    assert dest.read_bytes() == b"edit" and previous.read_bytes() == b"keep"


def test_bounded_schedule_cancels_queued_work(context):
    _, dbx, stats, stop, config = context
    config.max_concurrent_downloads = 1
    entries = [metadata(path=f"/file{i}") for i in range(1000)]
    dbx.files_download.return_value = entries[0], Response(b"correct bytes", stop=stop)
    run_backup(dbx, entries, FilterOptions(), stats, stop, config)
    assert stop.is_set() and stats.peak_in_flight <= 2
    assert dbx.files_download.call_count == 1
    assert stats.files_processed == stats.active_count == 0


def test_failed_request_payload_is_not_logged(context, tmp_path, caplog):
    downloader, dbx, _, _, _ = context
    dbx.files_download.side_effect = RuntimeError("sensitive-payload")
    assert not downloader.download_file(metadata(), tmp_path / "file")
    assert "sensitive-payload" not in caplog.text


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory handle")
def test_parent_redirect_during_transfer(context, tmp_path):
    _, dbx, stats, stop, config = context
    config.max_retries = 1
    entry = metadata()
    old = tmp_path / "original"
    other = tmp_path / "other"
    other.mkdir()

    class Redirect(Response):
        def iter_content(self, chunk_size):
            yield from super().iter_content(chunk_size)
            (tmp_path / "folder").rename(old)
            (tmp_path / "folder").symlink_to(other, target_is_directory=True)

    dbx.files_download.return_value = entry, Redirect(b"correct bytes")
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    assert stats.files_failed == 1 and stats.files_verified == 0
    assert not list(old.iterdir()) and not list(other.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="POSIX link fallback")
@pytest.mark.parametrize("fail", [True, False])
def test_volume_without_hardlinks(context, tmp_path, monkeypatch, fail):
    import errno

    _, dbx, stats, stop, config = context
    entry = metadata(path="/item")
    dbx.files_download.return_value = entry, Response(b"correct bytes")
    monkeypatch.setattr("os.link", Mock(side_effect=OSError(errno.ENOTSUP, "no links")))
    if fail:
        monkeypatch.setattr("os.replace", Mock(side_effect=OSError("read-only")))
    run_backup(dbx, [entry], FilterOptions(), stats, stop, config)
    if fail:
        assert stats.files_failed == 1 and not list(tmp_path.iterdir())
    else:
        assert stats.files_downloaded == 1
        assert (tmp_path / "item").read_bytes() == b"correct bytes"
