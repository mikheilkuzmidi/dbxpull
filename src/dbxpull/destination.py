"""Local file safety for verified downloads."""

import contextlib
import errno
import logging
import os
import secrets
import stat
from collections.abc import Iterator
from pathlib import Path
from threading import Event
from typing import BinaryIO

from .integrity import hash_stream

logger = logging.getLogger(__name__)


class DestinationChanged(OSError):
    """Publishing could discard an edit or write to a different directory."""


def _redirect(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def destination_path(root: Path, remote_path: str) -> Path:
    """Check every component, including redirects inside the destination."""
    parts = remote_path.removeprefix("/").split("/")
    if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
        raise ValueError("Unsafe destination path")
    if os.name == "nt" and any(
        part.rstrip(" .") != part or Path(part).is_reserved() for part in parts
    ):
        raise ValueError("Unsafe Windows destination path")
    dest = root.joinpath(*parts)
    current = root
    for part in parts:
        try:
            info = current.lstat()
        except FileNotFoundError:
            break
        if _redirect(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("Unsafe destination directory")
        current = current / part
    if current == dest and dest.is_symlink():
        raise ValueError("Unsafe destination link")
    return dest


def snapshot(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if _redirect(info) or not stat.S_ISREG(info.st_mode):
        raise DestinationChanged("Unsafe local file")
    return info


def check_snapshot(path: Path, before: os.stat_result | None) -> None:
    now = snapshot(path)
    # Access time can change as a result of our own read-back.
    if now is None and before is None:
        return
    if (
        now is None
        or before is None
        or not os.path.samestat(now, before)
        or now.st_size != before.st_size
        or now.st_mtime_ns != before.st_mtime_ns
        or now.st_ctime_ns != before.st_ctime_ns
    ):
        raise DestinationChanged("Local file changed during the run")


class Destination:
    """Pin the parent on POSIX and recheck both names before committing."""

    def __init__(self, root: Path, path: Path, before: os.stat_result | None):
        self.root = root
        self.path = path
        self.before = before
        self._initial_hash: str | None = None
        self.fd: int | None = None

    @contextlib.contextmanager
    def open_parent(self) -> Iterator[None]:
        self.relative = self.path.relative_to(self.root).as_posix()
        destination_path(self.root, self.relative)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.parent = self.path.parent.lstat()
        if os.name == "posix":
            self.fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.check()
            yield
        finally:
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None

    def check(self) -> None:
        destination_path(self.root, self.relative)
        if not os.path.samestat(self.parent, self.path.parent.lstat()) or (
            self.fd is not None and not os.path.samestat(self.parent, os.fstat(self.fd))
        ):
            raise DestinationChanged("Destination directory changed")
        check_snapshot(self.path, self.before)

    def name(self, path: Path) -> str:
        return path.name if self.fd is not None else str(path)

    def create(self, path: Path) -> int:
        return os.open(self.name(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=self.fd)

    def remove(self, path: Path) -> None:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.name(path), dir_fd=self.fd)

    @contextlib.contextmanager
    def _open_local(self) -> Iterator[BinaryIO]:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        src = os.open(self.name(self.path), flags, dir_fd=self.fd)
        with os.fdopen(src, "rb") as source:
            if self.before is None or not os.path.samestat(self.before, os.fstat(src)):
                raise DestinationChanged("Local file changed before reading")
            yield source

    def _local_hash(self, stop: Event) -> str:
        with self._open_local() as source:
            size, digest = hash_stream(source, stop)
        check_snapshot(self.path, self.before)
        if self.before is None or size != self.before.st_size:
            raise DestinationChanged("Local file changed while reading")
        return digest

    def initial_hash(self, stop: Event) -> str:
        """Keep the original local hash across resume checks and all retries."""
        if self._initial_hash is None:
            self._initial_hash = self._local_hash(stop)
        return self._initial_hash

    def _check_content(self, stop: Event) -> None:
        # Same-size writes can share a timestamp. Never take a new baseline here.
        if self._initial_hash is None or self._local_hash(stop) != self._initial_hash:
            raise DestinationChanged("Local file changed during the download")

    def preserve(self, stop: Event) -> Path:
        """Make a separate copy without overwriting any existing sibling."""
        self.check()
        backup = self.path.with_name(f"{self.path.name}.local-{secrets.token_hex(5)}")
        with self._open_local() as source:
            out = self.create(backup)
            try:
                with os.fdopen(out, "wb") as target:
                    while block := source.read(1024 * 1024):
                        if stop.is_set():
                            raise InterruptedError
                        target.write(block)
                    target.flush()
                    os.fsync(target.fileno())
                self.check()
                self._check_content(stop)
            except BaseException:
                self.remove(backup)
                raise
        return backup

    def publish(
        self, temp: Path, verified: os.stat_result, policy: str, stop: Event
    ) -> Path | None:
        """A failed publication leaves the original destination untouched."""
        self.check()
        saved = None
        if self.before is not None:
            if policy == "replace":
                self._check_content(stop)
            else:
                saved = self.preserve(stop)
                logger.info("Saved local copy: %s", saved)
        self.check()
        check_snapshot(temp, verified)
        if stop.is_set():
            raise InterruptedError
        src, dest = self.name(temp), self.name(self.path)
        if self.before is None:
            if os.name == "nt":
                os.rename(src, dest)  # Windows refuses existing names.
                return None
            try:
                os.link(src, dest, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
                return None
            except FileExistsError as error:
                raise DestinationChanged("A local file appeared") from error
            except OSError as error:
                # Reserve a new name on volumes without hard links. A competing
                # writer still cannot create a file between our check and rename.
                if error.errno not in {errno.ENOTSUP, errno.EPERM, errno.ENOSYS, errno.EINVAL}:
                    raise
                handle = self.create(self.path)
                reserved = os.fstat(handle)
                os.close(handle)
                try:
                    check_snapshot(self.path, reserved)
                    os.replace(src, dest, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                except OSError:
                    check_snapshot(self.path, reserved)
                    self.remove(self.path)
                    raise
                return None
        os.replace(src, dest, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        return saved
