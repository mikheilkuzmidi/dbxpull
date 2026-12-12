"""Terminal display for dbxpull.

Every line sits on one grid: a two-space indent, a label column, then the value.
Facts, questions and the summary all use it, so an answered question settles into
an aligned row instead of scrolling the screen. Progress is one block with a fixed
number of lines, fixed-width numbers and a fixed lane per worker, cut to the
window so it never wraps. Nothing on screen moves except the values themselves.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import signal
import sys
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, Any

from .utils import is_tty

if TYPE_CHECKING:
    from .models import DownloadStats
    from .rate_limiter import AdaptiveRateLimiter


class Colors:
    """ANSI codes, kept for callers. Empty strings when output is not a terminal."""

    RED = "\033[31m"
    GREEN = "\033[32m"
    YELLOW = "\033[33m"
    BLUE = "\033[34m"
    MAGENTA = "\033[35m"
    CYAN = "\033[36m"
    WHITE = "\033[37m"
    GRAY = "\033[90m"
    BOLD = "\033[1m"
    DIM = "\033[2m"
    RESET = "\033[0m"
    HIDE_CURSOR = "\033[?25l"
    SHOW_CURSOR = "\033[?25h"
    CLEAR_LINE = "\033[2K"

    _disabled = False

    @classmethod
    def disable(cls) -> None:
        """Disable all color codes (for non-TTY output)."""
        if cls._disabled:
            return
        cls._disabled = True
        for attr in dir(cls):
            if not attr.startswith("_") and attr.isupper():
                setattr(cls, attr, "")

    @classmethod
    def init(cls) -> None:
        """Initialize colors based on terminal capability."""
        if not is_tty() or os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
            cls.disable()


Colors.init()

_STYLES = {
    "bold": "1", "dim": "2", "accent": "34", "strong": "1;34",
    "ok": "32", "warn": "33", "error": "31",
}
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def paint(text: str, style: str) -> str:
    if not text or Colors._disabled:
        return text
    return f"\033[{_STYLES[style]}m{text}\033[0m"


def _cell(char: str) -> int:
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def cells(text: str) -> int:
    """How many terminal columns a string takes, escape codes excluded."""
    return sum(_cell(c) for c in _ANSI.sub("", text))


def fit(text: str, limit: int) -> str:
    """Cut to a visible width without splitting an escape sequence."""
    if cells(text) <= limit:
        return text
    out, seen, index = [], 0, 0
    while index < len(text):
        match = _ANSI.match(text, index)
        if match:
            out.append(match.group())
            index = match.end()
            continue
        if seen + _cell(text[index]) > limit - 1:
            break
        seen += _cell(text[index])
        out.append(text[index])
        index += 1
    return "".join(out) + "…" + ("" if Colors._disabled else "\033[0m")


def pad(text: str, size: int) -> str:
    return text + " " * max(0, size - cells(text))


def clip_path(path: str, limit: int) -> str:
    """Shorten in the middle, keeping the file name."""
    path = "".join("?" if unicodedata.category(c)[0] == "C" else c for c in path)
    if cells(path) <= limit:
        return path
    head, _, name = path.rpartition("/")
    if not head or cells(name) + 2 > limit:
        return fit(path, max(1, limit))
    room, kept = limit - cells(name) - 2, ""
    for char in head:
        if cells(kept + char) > room:
            break
        kept += char
    return f"{kept}…/{name}"


def tilde(path: str | os.PathLike[str]) -> str:
    text = str(path)
    home = os.path.expanduser("~")
    if home and home != "/" and (text == home or text.startswith(home + os.sep)):
        return "~" + text[len(home):]
    return text


def width() -> int:
    return shutil.get_terminal_size((100, 30)).columns


def height() -> int:
    return shutil.get_terminal_size((100, 30)).lines


def label_width() -> int:
    return 20 if width() >= 60 else 14


def emit(line: str = "") -> None:
    """Print one line. On a terminal it is cut to the window so it cannot wrap."""
    print(fit(line, width() - 1) if is_tty() else line, flush=True)


def size(num: float) -> str:
    """Binary units with one decimal: 512 B, 14.0 MiB."""
    value = float(num)
    if abs(value) < 1024:
        return f"{value:.0f} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if abs(value) < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
    return f"{value:.1f} TiB"


def rate(bps: float) -> str:
    return size(bps) + "/s"


def clock(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "--:--"
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def count(n: int, word: str) -> str:
    return f"{n:,} {word}" + ("" if n == 1 else "s")


def make_bar(percent: float, width: int = 30) -> str:
    """An ASCII progress bar body: =======>------ ."""
    percent = max(0.0, min(100.0, percent))
    filled = int(round(percent / 100 * width))
    if filled >= width:
        return paint("=" * width, "accent")
    if filled <= 0:
        return paint("-" * width, "dim")
    return paint("=" * (filled - 1) + ">", "accent") + paint("-" * (width - filled), "dim")


# ----------------------------------------------------------------------------
# Lines


def print_banner() -> None:
    from . import __version__

    print()
    emit(f"  {paint('dbxpull', 'bold')} {paint(__version__, 'dim')}   "
         f"{paint('Dropbox to a local folder, verified by content hash', 'dim')}")
    print()


def print_header(text: str) -> None:
    print()
    emit(f"  {paint(text, 'bold')}")


def print_fact(label: str, value: str, style: str = "dim") -> None:
    emit(f"  {paint(pad(label, label_width()), style)}{value}")


def print_success(text: str) -> None:
    emit(f"  {paint(text, 'ok')}")


def print_error(text: str) -> None:
    emit(f"  {paint('error', 'error')}  {text}")


def print_warning(text: str) -> None:
    emit(f"  {paint('warning', 'warn')}  {text}")


def print_info(text: str) -> None:
    emit(f"  {text}")


def print_note(text: str) -> None:
    emit(f"  {paint(text, 'dim')}")


class Status:
    """A fact that shows work in progress, then settles into its final value."""

    def __init__(self, label: str):
        self.label = label
        self.live = is_tty()

    def show(self, text: str) -> None:
        if self.live:
            line = f"  {paint(pad(self.label, label_width()), 'dim')}{paint(text, 'dim')}"
            sys.stdout.write("\r\033[K" + fit(line, width() - 1))
            sys.stdout.flush()

    def done(self, text: str) -> None:
        if self.live:
            sys.stdout.write("\r\033[K")
        print_fact(self.label, text)


# ----------------------------------------------------------------------------
# Questions


class Cancelled(KeyboardInterrupt):
    """Esc or Ctrl+C at a question."""


def interactive() -> bool:
    """Arrow-key questions need termios. Elsewhere, including Windows, prompts are typed."""
    try:
        import termios  # noqa: F401
    except ImportError:
        return False
    return sys.stdin.isatty() and sys.stdout.isatty()


@contextmanager
def _keys() -> Iterator[int]:
    import termios
    import tty

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        attrs = termios.tcgetattr(fd)
        # Ctrl+C arrives as a key, so a question can cancel cleanly.
        attrs[3] &= ~(termios.ECHO | termios.ISIG)
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        sys.stdout.write(Colors.HIDE_CURSOR)
        sys.stdout.flush()
        yield fd
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write(Colors.SHOW_CURSOR)
        sys.stdout.flush()


def _read_key(fd: int) -> str:
    data = os.read(fd, 1)
    if data == b"\x1b":
        if not select.select([fd], [], [], 0.05)[0]:
            return "escape"
        kind = os.read(fd, 1)
        if kind not in (b"[", b"O"):
            return "other"
        body = b""
        while len(body) < 16 and select.select([fd], [], [], 0.05)[0]:
            char = os.read(fd, 1)
            body += char
            if 0x40 <= char[0] <= 0x7E:
                break
        return {b"A": "up", b"B": "down", b"C": "right", b"D": "left", b"Z": "backtab"}.get(body, "other")
    if data in (b"\r", b"\n"):
        return "enter"
    if data in (b"\x03", b"\x04"):
        return "interrupt"
    if data == b"\t":
        return "tab"
    if data and data[0] >= 0x80:
        lead = data[0]
        for _ in range(3 if lead >= 0xF0 else 2 if lead >= 0xE0 else 1):
            if select.select([fd], [], [], 0.05)[0]:
                os.read(fd, 1)
        return "other"
    return data.decode("ascii", "replace").lower()


def _question(text: str) -> str:
    return "  " + pad(fit(text, label_width() - 1), label_width())


def _settle(question: str, answer: str) -> None:
    sys.stdout.write("\r\033[K" + fit(_question(question) + paint(answer, "bold"), width() - 1) + "\n")
    sys.stdout.flush()


def _inline(question: str, options: list[str], index: int, shortcuts: dict[str, int], note: str) -> int:
    with _keys() as fd:
        while True:
            parts = [paint(f"[{o}]", "strong") if i == index else paint(f" {o} ", "dim")
                     for i, o in enumerate(options)]
            line = _question(question) + " ".join(parts)
            hint = note or "Left/Right choose   Enter confirm   Esc cancel"
            line += "    " + paint(hint, "dim")
            sys.stdout.write("\r\033[K" + fit(line, width() - 1))
            sys.stdout.flush()
            key = _read_key(fd)
            if key in ("left", "right", "up", "down", "tab", "backtab"):
                step = -1 if key in ("left", "up", "backtab") else 1
                index = (index + step) % len(options)
            elif key in shortcuts:
                index = shortcuts[key]
                break
            elif key == "enter":
                break
            elif key in ("escape", "interrupt"):
                sys.stdout.write("\r\033[K")
                raise Cancelled
    _settle(question, options[index])
    return index


def ask_yes_no(question: str, default: bool = True, *, note: str = "") -> bool:
    """Ask a yes/no question. Returns boolean."""
    if interactive():
        return _inline(question, ["Yes", "No"], 0 if default else 1, {"y": 0, "n": 1}, note) == 0

    hint = "[Y/n]" if default else "[y/N]"
    while True:
        try:
            ans = input(f"  {question} {hint}: ").strip().lower()
        except EOFError:
            return default
        except KeyboardInterrupt:
            print()
            return default
        if not ans:
            return default
        if ans in ("y", "yes"):
            return True
        if ans in ("n", "no"):
            return False
        print_warning("Please enter 'y' or 'n'.")


def ask_choice(question: str, choices: list[str], default: int = 0) -> int:
    """Ask user to choose from a list. Returns index."""
    if interactive():
        index = default
        with _keys() as fd:
            drawn = 0
            while True:
                lines = [_question(question) + paint("Up/Down choose   Enter confirm   Esc cancel", "dim")]
                for i, choice in enumerate(choices):
                    marker = paint(">", "strong") if i == index else " "
                    text = paint(choice, "bold") if i == index else choice
                    lines.append(" " * (label_width()) + f"{marker} {text}")
                if drawn:
                    sys.stdout.write(f"\033[{drawn - 1}A\r")
                sys.stdout.write("\n".join("\033[K" + fit(line, width() - 1) for line in lines))
                sys.stdout.flush()
                drawn = len(lines)
                key = _read_key(fd)
                if key in ("up", "down", "tab", "backtab"):
                    index = (index + (-1 if key in ("up", "backtab") else 1)) % len(choices)
                elif key.isdigit() and 1 <= int(key) <= len(choices):
                    index = int(key) - 1
                elif key == "enter":
                    break
                elif key in ("escape", "interrupt"):
                    sys.stdout.write(f"\033[{drawn - 1}A\r\033[J")
                    raise Cancelled
            sys.stdout.write(f"\033[{drawn - 1}A\r\033[J")
        _settle(question, choices[index])
        return index

    print(f"\n  {question}\n")
    for i, choice in enumerate(choices):
        tag = " (default)" if i == default else ""
        print(f"    [{i + 1}] {choice}{tag}")
    while True:
        try:
            ans = input(f"\n  Choice [1-{len(choices)}]: ").strip()
        except (EOFError, KeyboardInterrupt):
            return default
        if not ans:
            return default
        try:
            idx = int(ans) - 1
            if 0 <= idx < len(choices):
                return idx
        except ValueError:
            pass
        print_warning(f"Enter a number from 1 to {len(choices)}.")


def ask_text(question: str, parse: Callable[[str], Any], *, example: str = "") -> Any:
    """Ask for a value. Blank means none. Invalid input is explained and asked again."""
    while True:
        prompt = _question(question)
        if example and interactive():
            prompt += paint(f"e.g. {example}  ", "dim")
        try:
            raw = input(prompt).strip()
        except EOFError:
            return None
        if not raw or raw == "0":
            return None
        try:
            return parse(raw)
        except ValueError:
            print_warning(f"Could not read {raw!r}. Try again, or leave it blank.")


# ----------------------------------------------------------------------------
# Summary


def _rows(rows: list[tuple[str, int | None, str, str, str]]) -> None:
    """Rows of label, file count, size and note, with every column aligned."""
    digits = max((len(f"{r[1]:,}") for r in rows if r[1] is not None), default=1)
    for label, files, amount, note, style in rows:
        if files is None:
            print_fact(label, note, style)
            continue
        number = f"{files:>{digits},} {'file ' if files == 1 else 'files'}"
        value = f"{number}  {amount:>10}" if amount else f"{number}  {'':>10}"
        print_fact(label, f"{value}   {paint(note, 'dim')}".rstrip(), style)


def print_summary(
    stats: DownloadStats, interrupted: bool = False, dry_run: bool = False,
    *, compact: bool = False, conflict: str = "keep",
) -> None:
    """Print the backup summary."""
    if compact:
        if stats.copies_saved:
            print_info(f"Local copies saved: {stats.copies_saved:,}")
        if stats.copies_replaced:
            print_warning(f"Replaced without a copy: {stats.copies_replaced:,}")
        print_info(f"Downloaded {stats.files_downloaded:,}    Skipped {stats.files_skipped_exists:,}")
        if dry_run:
            print_info(f"Would download: {stats.files_planned:,}  Conflicts: "
                       f"{stats.files_conflicting:,} ({conflict})")
        if interrupted:
            print_warning("Interrupted. Run again to continue.")
        if stats.files_failed:
            print_error(f"Failed: {stats.files_failed:,}. Check dbxpull.log.")
        if stats.files_deferred:
            print_warning(f"Deferred by run limit: {stats.files_deferred:,}")
        if not interrupted and not stats.files_failed and not stats.files_deferred:
            if dry_run:
                print_info("Dry run. No files were downloaded.")
            else:
                print_success(f"Verified {stats.files_verified:,}/{stats.files_total:,} content hashes")
        return

    if interrupted:
        title, style = "Backup interrupted", "warn"
    elif dry_run:
        incomplete = stats.files_failed or stats.files_deferred
        title, style = ("Dry run incomplete", "warn") if incomplete else ("Dry run complete", "ok")
    elif stats.files_failed or stats.files_deferred:
        title, style = "Backup incomplete", "warn"
    else:
        title, style = "Backup complete", "ok"

    elapsed = clock(stats.elapsed_seconds)
    pace = f"{rate(stats.speed_bps)} average" if stats.speed_bps > 0 else "nothing transferred"
    emit(f"  {paint(title, style)}   {paint(f'{elapsed} elapsed · {pace}', 'dim')}")
    print()
    rows: list[tuple[str, int | None, str, str, str]] = [
            ("downloaded", stats.files_downloaded, size(stats.bytes_downloaded), "", "dim"),
            ("already there", stats.files_skipped_exists, size(stats.bytes_skipped),
             "matched Dropbox, not downloaded again", "dim")]
    if dry_run:
        rows.append(("would download", stats.files_planned, size(stats.bytes_planned), "", "dim"))
    if stats.files_conflicting:
        if dry_run:
            note = f"differ from Dropbox, policy {conflict}"
        elif stats.copies_saved:
            names = getattr(stats, "saved_copies", [])
            note = (f"kept your version as {names[0].replace(chr(92), '/').rsplit('/', 1)[-1]}" if len(names) == 1
                    else "kept your versions beside the downloads")
        else:
            note = "replaced without a copy"
        rows.append(("local edits", stats.files_conflicting, "", note, "warn"))
    if stats.files_skipped_dependency:
        rows.append(("build folders", stats.files_skipped_dependency, "", "skipped", "dim"))
    if stats.files_skipped_filter:
        rows.append(("filtered", stats.files_skipped_filter, "", "skipped by your filters", "dim"))
    if stats.files_deferred:
        rows.append(("deferred", stats.files_deferred, "", "run limit reached", "warn"))
    if stats.integrity_failures:
        rows.append(("hash mismatches", stats.integrity_failures, "", "downloaded again or failed", "warn"))
    if stats.files_failed:
        rows.append(("failed", stats.files_failed, "", "details in dbxpull.log", "error"))
    if stats.rate_limit_hits:
        rows.append(("rate limited", None, "",
                     f"{stats.rate_limit_hits:,} times, {stats.retries_total:,} retries", "dim"))
    match = ("all match Dropbox content hashes" if stats.files_verified == stats.files_total
             else f"of {stats.files_total:,} match Dropbox content hashes")
    rows.append(("verified", stats.files_verified, "", match, "dim"))
    _rows(rows)
    print()
    if interrupted:
        print_warning("Interrupted. Run again to continue.")
    elif dry_run:
        print_info("Dry run finished. No files were downloaded.")
    elif stats.files_deferred:
        print_warning("Run limit reached. Some files were deferred. Run again or increase the limit.")
    elif stats.files_failed == 0:
        print_success("All selected files match Dropbox content hashes.")
    else:
        print_warning(f"Completed with {stats.files_failed} failures. Check dbxpull.log.")
    print()


# ----------------------------------------------------------------------------
# Live progress


class ProgressDisplay:
    """
    A block of fixed height redrawn in place.

    Each worker keeps its lane until it finishes, so a completed download never
    shifts the rows below it. Every number has a fixed width, speed is smoothed,
    and each line is cut to the window, so the block never wraps or jitters.
    """

    REFRESH_INTERVAL = 0.25

    def __init__(self, stats: DownloadStats, rate_limiter: AdaptiveRateLimiter,
                 max_slots: int = 6, *, dry_run: bool = False):
        self.stats = stats
        self.rate_limiter = rate_limiter
        self.max_slots = max_slots
        self.dry_run = dry_run
        self.total_lines = 3 + max_slots
        self.lock = Lock()
        self.running = False
        self.thread: Thread | None = None
        self.stop_event = Event()
        self.lanes: list[int | None] = [None] * max_slots
        self.drawn = 0
        self.speed = 0.0
        self.last: tuple[float, int] | None = None
        self.started = time.monotonic()
        self._previous_winch: Any = None

    def start(self) -> None:
        self.running = True
        self.stop_event.clear()
        self.started = time.monotonic()
        winch = getattr(signal, "SIGWINCH", None)  # absent on Windows
        try:
            self._previous_winch = signal.signal(winch, lambda *_: None) if winch else None
        except ValueError:
            self._previous_winch = None  # not the main thread
        sys.stdout.write(Colors.HIDE_CURSOR)
        self.thread = Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self, *, clear: bool = True) -> None:
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=1)
        self.running = False
        with self.lock:
            if clear and self.drawn:
                sys.stdout.write(f"\033[{self.drawn}A\r\033[J")
                self.drawn = 0
            else:
                self._render_locked()
            sys.stdout.write(Colors.SHOW_CURSOR)
            sys.stdout.flush()
        if self._previous_winch is not None:
            signal.signal(signal.SIGWINCH, self._previous_winch)
            self._previous_winch = None

    def _run(self) -> None:
        while not self.stop_event.is_set():
            self._render()
            self.stop_event.wait(self.REFRESH_INTERVAL)

    def _lanes(self) -> list:
        active = {a.slot: a for a in self.stats.get_active_downloads()}
        for i, slot in enumerate(self.lanes):
            if slot is not None and slot not in active:
                self.lanes[i] = None
        for slot in sorted(active):
            if slot not in self.lanes and None in self.lanes:
                self.lanes[self.lanes.index(None)] = slot
        return [active.get(slot) if slot is not None else None for slot in self.lanes]

    def lines(self, cols: int, rows: int) -> list[str]:
        stats = self.stats
        lanes = self._lanes()
        partial = sum(a.downloaded_bytes for a in lanes if a is not None)
        moved = stats.bytes_downloaded + partial
        now = time.monotonic()
        if self.last is not None:
            elapsed = now - self.last[0]
            if elapsed > 0.05:
                instant = max(0, moved - self.last[1]) / elapsed
                self.speed = instant if self.speed == 0 else 0.3 * instant + 0.7 * self.speed
                self.last = (now, moved)
        else:
            self.last = (now, moved)
        total = stats.bytes_total
        done = min(total, moved + stats.bytes_skipped) if total else 0
        percent = done / total * 100 if total else 100.0
        remaining = max(0, total - done)
        eta = remaining / self.speed if self.speed > 1024 and now - self.started > 1.5 else None

        room = cols - 1
        options = [
            f" {percent:>3.0f}%  {size(done):>10} of {size(total):<10}{rate(self.speed):>12}{clock(eta):>9} left",
            f" {percent:>3.0f}%{rate(self.speed):>12}{clock(eta):>9} left",
            f" {percent:>3.0f}%{clock(eta):>9} left",
        ]
        numbers = next((o for o in options if room - 4 - cells(o) >= 12), options[-1])
        bar_room = room - 4 - cells(numbers)
        overall = "  [" + make_bar(percent, max(4, min(40, bar_room))) + "]" + numbers

        processed = stats.files_downloaded + stats.files_skipped_exists + stats.files_failed + stats.files_planned
        detail = f"  {processed:,} of {stats.files_total:,} files done"
        if stats.files_skipped_exists:
            detail += f" · {stats.files_skipped_exists:,} already there"
        if stats.files_failed:
            detail += f" · {stats.files_failed:,} failed"
        detail = paint(detail, "dim")
        if self.rate_limiter.is_throttled:
            detail += paint("  ·  Dropbox asked to slow down, retrying", "warn")

        lines = [overall, detail, ""]
        visible = max(0, min(len(lanes), rows - 5))
        wide = room >= 84
        lane_bar = 16 if wide else 8
        for n, active in enumerate(lanes[:visible], 1):
            if active is None:
                lines.append(f"  {n:02d}  " + paint("idle", "dim"))
                continue
            pct = active.progress_percent
            head = f"  {n:02d}  [{make_bar(pct, lane_bar)}] {pct:>3.0f}%  "
            if wide:
                head += f"{size(active.downloaded_bytes):>10} / {size(active.total_bytes):<10} "
            name = clip_path(active.path.lstrip("/"), max(4, room - cells(head)))
            lines.append(head + name)
        if len(lanes) > visible:
            hidden = sum(1 for a in lanes[visible:] if a is not None)
            if hidden:
                lines.append(paint(f"  and {hidden} more in progress", "dim"))
        return [fit(line, room) for line in lines]

    def _render(self) -> None:
        with self.lock:
            self._render_locked()

    def _render_locked(self) -> None:
        cols, rows = shutil.get_terminal_size((100, 30))
        lines = self.lines(cols, rows)
        out = []
        if self.drawn:
            out.append(f"\033[{self.drawn}A")
        out.extend(f"\r\033[K{line}\n" for line in lines)
        if len(lines) < self.drawn:
            out.append("\033[J")
        sys.stdout.write("".join(out))
        sys.stdout.flush()
        self.drawn = len(lines)
