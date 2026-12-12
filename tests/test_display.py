"""The terminal display: fixed layout, stable lanes, questions in a real terminal."""

import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from dbxpull import display
from dbxpull.models import DownloadStats

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
ROOT = Path(__file__).resolve().parents[1]


def plain(text: str) -> str:
    return ANSI.sub("", text)


def progress(stats=None, slots=4):
    stats = stats or DownloadStats(files_total=12, bytes_total=97 << 20)
    limiter = SimpleNamespace(is_throttled=False)
    return stats, display.ProgressDisplay(stats, limiter, slots)


@pytest.mark.parametrize("cols, rows", [(40, 10), (64, 18), (80, 24), (140, 40)])
def test_progress_lines_never_wrap(cols, rows):
    stats, view = progress()
    for i in range(4):
        slot = stats.start_download(f"/Photos/2026/Baker-Beach/a-very-long-folder-name/DSC_01{i}.NEF", 14 << 20)
        stats.update_download(slot, (i + 1) << 20)
    for line in view.lines(cols, rows):
        assert display.cells(plain(line)) <= cols - 1, line
    assert len(view.lines(cols, rows)) <= max(rows - 2, 3)


def test_a_finished_download_does_not_move_the_other_lanes():
    stats, view = progress()
    slots = [stats.start_download(f"/file-{i}.bin", 100) for i in range(4)]
    before = [plain(line) for line in view.lines(120, 30)]
    assert "file-2.bin" in before[5]
    stats.finish_download(slots[0])
    after = [plain(line) for line in view.lines(120, 30)]
    assert "idle" in after[3]
    assert after[5] == before[5], "lane 3 stays on the same row"
    new = stats.start_download("/file-4.bin", 100)
    assert "file-4.bin" in plain(view.lines(120, 30)[3]), "a new download takes the free lane"
    assert new not in slots


def test_overall_line_keeps_its_width_as_values_change():
    stats, view = progress()
    widths = set()
    for done in (0, 1 << 10, 5 << 20, 50 << 20, 97 << 20):
        stats.bytes_downloaded = done
        widths.add(display.cells(plain(view.lines(120, 30)[0])))
    assert len(widths) == 1


def test_fixed_width_numbers():
    assert display.size(0) == "0 B"
    assert display.size(1536) == "1.5 KiB"
    assert display.size(14 << 20) == "14.0 MiB"
    assert display.clock(None) == "--:--"
    assert display.clock(65) == "1:05"
    assert display.clock(3725) == "1:02:05"
    assert display.cells(display.make_bar(50, 20)) == 20


def test_clip_path_keeps_the_file_name():
    clipped = display.clip_path("Photos/2026/Baker-Beach/Long/Nested/DSC_0118.NEF", 24)
    assert clipped.endswith("/DSC_0118.NEF") and display.cells(clipped) <= 24


def test_summary_columns_line_up(capsys):
    stats = DownloadStats(files_total=12, files_downloaded=11, bytes_downloaded=93 << 20,
                          files_skipped_exists=1, bytes_skipped=4 << 20, files_verified=12,
                          files_conflicting=1, copies_saved=1, files_skipped_dependency=2)
    stats.saved_copies.append("Finance/sales.csv.local-0a1b2c")
    display.print_summary(stats)
    lines = [plain(line) for line in capsys.readouterr().out.splitlines()]
    rows = [line for line in lines if re.match(r"  [a-z ]+ {2,}\d", line)]
    assert len(rows) >= 5
    starts = {line.index("file") for line in rows}
    assert len(starts) == 1, rows
    assert any("kept your version as sales.csv.local-0a1b2c" in line for line in lines)
    assert "Backup complete" in lines[0]


needs_pty = pytest.mark.skipif(sys.platform == "win32", reason="pseudo-terminals are POSIX only")

def run_in_pty(script, env_extra=None, cols=90, rows=24):
    import pty

    master, slave = pty.openpty()
    import fcntl
    import struct
    import termios
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r})\n"
        "from dbxpull import display\n"
        "try:\n"
        "    a = display.ask_yes_no('Skip build folders', True)\n"
        "    b = display.ask_choice('Local edits', ['Keep a copy', 'Replace'])\n"
        "    print('RESULT', a, b)\n"
        "except display.Cancelled:\n"
        "    print('CANCELLED')\n"
    )
    proc = subprocess.Popen([sys.executable, "-c", code], stdin=slave, stdout=slave, stderr=slave,
                            env={**os.environ, "TERM": "xterm-256color", **(env_extra or {})})
    os.close(slave)
    seen = b""
    try:
        for marker, keys in script:
            deadline = time.monotonic() + 10
            while marker.encode() not in seen:
                assert time.monotonic() < deadline, seen[-800:]
                if select.select([master], [], [], 0.1)[0]:
                    seen += os.read(master, 4096)
            seen = b""
            os.write(master, keys)
        deadline = time.monotonic() + 10
        while proc.poll() is None and time.monotonic() < deadline:
            if select.select([master], [], [], 0.1)[0]:
                try:
                    seen += os.read(master, 4096)
                except OSError:
                    break
        try:
            while select.select([master], [], [], 0.1)[0]:
                data = os.read(master, 4096)
                if not data:
                    break
                seen += data
        except OSError:
            pass
        return proc.wait(timeout=5), plain(seen.decode("utf-8", "replace"))
    finally:
        if proc.poll() is None:
            proc.kill()
        os.close(master)


@needs_pty
def test_arrow_keys_answer_questions_in_a_terminal():
    code, out = run_in_pty([("Skip build folders", b"\x1b[C"), ("[No]", b"\r"),
                            ("Local edits", b"\x1b[B"), ("Replace", b"\r")])
    assert code == 0
    assert "RESULT False 1" in out


@needs_pty
def test_letter_shortcuts_and_unknown_sequences():
    # Shift+Right is ignored rather than read as Escape, then y answers at once.
    code, out = run_in_pty([("Skip build folders", b"\x1b[1;2C"), ("Skip build folders", b"y"),
                            ("Local edits", b"2\r")])
    assert "RESULT True 1" in out


@needs_pty
def test_escape_cancels_cleanly():
    code, out = run_in_pty([("Skip build folders", b"\x1b")])
    assert code == 0 and "CANCELLED" in out


def test_questions_fall_back_to_typed_prompts_without_termios(monkeypatch):
    import builtins

    monkeypatch.setitem(sys.modules, "termios", None)
    assert display.interactive() is False
    monkeypatch.setattr(builtins, "input", lambda prompt: "n")
    assert display.ask_yes_no("Skip build folders", True) is False
