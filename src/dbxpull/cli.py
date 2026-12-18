"""Command-line interface for dbxpull."""

import contextlib
import getpass
import logging
import os
import shutil
import signal
import stat
import sys
import warnings
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any

from . import __version__
from .config import Config, save_credentials

if TYPE_CHECKING:
    import dropbox

    from .models import FilterOptions


def select_folder_dialog() -> str | None:
    """Open a folder picker dialog. Returns path or None if cancelled."""
    try:
        import tkinter as tk
        from tkinter import filedialog

        root = tk.Tk()
        root.withdraw()  # Hide the main window
        root.attributes("-topmost", True)  # Bring dialog to front

        folder = filedialog.askdirectory(
            title="Select Backup Destination Folder",
            mustexist=False,
        )

        root.destroy()
        return folder if folder else None
    except ImportError:
        return None
    except Exception:
        return None


def prompt_for_destination() -> str | None:
    """Prompt user for destination - try GUI first, fall back to terminal."""
    from .display import Status, ask_text, print_note

    status = Status("destination")
    status.show("not set, opening a folder picker")
    folder = select_folder_dialog()
    if folder:
        status.done(folder)
        return folder
    status.done("not set")
    print_note("No folder picker is available here. Type the folder to download into.")
    try:
        path = ask_text("destination", lambda value: value)
        return str(path) if path else None
    except KeyboardInterrupt:
        return None


logger = logging.getLogger(__name__)


class _BackupLog(logging.FileHandler):
    def _open(self) -> Any:
        def open_log(name: str, flags: int) -> int:
            if Path(name).is_symlink():
                raise OSError("Unsafe log file")
            flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(name, flags, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                os.close(fd)
                raise OSError("Unsafe log file")
            return fd

        return open(self.baseFilename, "a", encoding="utf-8", opener=open_log)


def setup_logging(log_file: Path) -> None:
    """Keep SDK and HTTP diagnostics out of the backup log."""
    app_logger = logging.getLogger("dbxpull")
    app_logger.propagate = False
    for handler in app_logger.handlers[:]:
        app_logger.removeHandler(handler)
        handler.close()

    file_handler = _BackupLog(log_file)
    file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    file_handler.setLevel(logging.DEBUG)

    app_logger.setLevel(logging.DEBUG)
    app_logger.addHandler(file_handler)


def validate_and_connect(config: Config, *, compact: bool = False) -> "dropbox.Dropbox":
    """Validate config and connect to Dropbox. Returns Dropbox client."""
    from .display import Status, print_error, print_fact, print_info, print_warning, size, tilde

    try:
        import dropbox
        from dropbox.exceptions import AuthError
    except ImportError:
        print_error("The 'dropbox' package is required.")
        print_info("Install it with: pip install dropbox")
        sys.exit(1)

    errors = config.validate()
    if errors:
        for error in errors:
            print_error(error)
        sys.exit(1)

    dest = config.ensure_dest_exists()
    if not compact:
        free = ""
        with contextlib.suppress(OSError):
            free = f"   {size(shutil.disk_usage(dest).free)} free"
        print_fact("source", f"Dropbox {config.root_path or '/'}")
        print_fact("destination", f"{tilde(dest)}{free}")
        limit = f"{config.max_gb_per_run:g} GB per run" if config.max_gb_per_run > 0 else "no run limit"
        print_fact("workers", f"{config.max_concurrent_downloads} · timeout {config.download_timeout} s · "
                              f"{config.max_retries} retries · {limit}")

    status = None if compact else Status("account")
    if status:
        status.show("connecting to Dropbox")
    try:
        if config.has_refresh_token_auth():
            dbx = dropbox.Dropbox(
                app_key=config.app_key,
                app_secret=config.app_secret,
                oauth2_refresh_token=config.refresh_token,
                timeout=config.download_timeout,
                max_retries_on_error=0,
                max_retries_on_rate_limit=0,
            )
        else:
            if status:
                status.done("legacy access token")
                status = Status("account")
            print_warning("Using a legacy access token, which can expire during long runs.")
            print_info("Run 'dbxpull auth' to set up auto-refreshing tokens.")
            dbx = dropbox.Dropbox(
                oauth2_access_token=config.access_token,
                timeout=config.download_timeout,
                max_retries_on_error=0,
                max_retries_on_rate_limit=0,
            )

        account = dbx.users_get_current_account()
        if compact or status is None:
            return dbx
        status.done(f"{account.name.display_name} · {account.email}")
        try:
            space = dbx.users_get_space_usage()
            if hasattr(space.allocation, "get_individual"):
                allocated = space.allocation.get_individual().allocated
                print_fact("storage", f"{size(space.used)} of {size(allocated)} used")
        except Exception:
            pass
        return dbx

    except AuthError:
        if status:
            status.done("not connected")
        print_error("Authentication failed.")
        if config.has_refresh_token_auth():
            print_info("Your refresh token may be invalid. Run 'dbxpull auth' to re-authenticate.")
        else:
            print_info(
                "Your access token has expired. Run 'dbxpull auth' to set up auto-refreshing tokens."
            )
        sys.exit(1)
    except Exception:
        if status:
            status.done("not connected")
        print_error("Connection failed. Check your network and Dropbox credentials.")
        sys.exit(1)


def configure_filters(*, dry_run: bool = False) -> "FilterOptions":
    """Interactive filter configuration."""
    from .display import ask_choice, ask_text, ask_yes_no, print_header, print_note
    from .filters import parse_extensions
    from .models import FilterOptions
    from .utils import parse_size

    filters = FilterOptions()

    print_header("Options")
    print_note("Build folders are node_modules, venv, .next, dist, build, __pycache__, .git and similar.")
    filters.skip_dependencies = ask_yes_no("Skip build folders", True)

    if ask_yes_no("Advanced filters", False):
        choice = ask_choice(
            "File types",
            ["All file types", "Only these extensions", "Everything except these extensions"],
            0,
        )
        if choice == 1:
            filters.include_extensions = ask_text("Only extensions", parse_extensions,
                                                  example="jpg,png,pdf") or set()
        elif choice == 2:
            filters.exclude_extensions = ask_text("Skip extensions", parse_extensions,
                                                  example="log,tmp,bak") or set()
        filters.min_size_bytes = ask_text("Minimum size", parse_size, example="10MB, blank for none") or 0
        filters.max_size_bytes = ask_text("Maximum size", parse_size, example="2GB, blank for none") or 0

    filters.dry_run = dry_run or ask_yes_no(
        "Dry run", False, note="Yes only lists and verifies, nothing is downloaded")
    return filters


def main(
    config: Config | None = None,
    *,
    yes: bool = False,
    dry_run: bool = False,
    conflict: str | None = None,
) -> int:
    """
    Main entry point for the CLI.

    Args:
        config: Optional pre-configured Config. If None, loads from environment.

    Returns:
        Exit code (0 for success, non-zero for errors)
    """
    from .display import (
        Cancelled,
        ask_choice,
        ask_yes_no,
        print_banner,
        print_error,
        print_fact,
        print_header,
        print_info,
        print_summary,
        print_warning,
        size,
        tilde,
    )
    from .downloader import run_backup
    from .models import DownloadStats, FilterOptions
    from .scanner import ScanError, scan_dropbox
    if config is None:
        try:
            config = Config.from_env()
        except (OSError, ValueError):
            print_error("Invalid settings. Check .env and environment variables.")
            return 1

    if conflict:
        config.conflict = conflict
    if not yes:
        print_banner()
    elif not config.dest_root:
        print_error("Set DROPBOX_BACKUP_DEST before using --yes.")
        return 1

    # Check if destination is missing and prompt for it
    if not config.dest_root:
        dest = prompt_for_destination()
        if dest:
            config.dest_root = dest
        else:
            print_error("No destination folder selected. Exiting.")
            return 1

    # Check if authentication is configured
    if not config.has_refresh_token_auth() and not config.has_legacy_token_auth():
        print_error("No Dropbox authentication is configured.")
        print_info("Run 'dbxpull auth' to set up authentication.")
        print()
        return 1

    # Set up signal handling
    stop_event = Event()
    interrupted = False

    def signal_handler(sig: int, frame: Any) -> None:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            stop_event.set()

    # Never call print inside a signal handler: the main thread may be writing.
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    dbx = validate_and_connect(config, compact=yes)
    try:
        # Set up logging
        log_file = Path.cwd() / "dbxpull.log"
        setup_logging(log_file)
        logger.info("=" * 50)
        logger.info("Backup started")
        if yes:
            filters = FilterOptions(dry_run=dry_run)
        else:
            print_fact("log", tilde(log_file))
            try:
                filters = configure_filters(dry_run=dry_run)
                if conflict is None:
                    choice = ask_choice(
                        "Local edits",
                        [
                            "Keep a copy beside the verified download",
                            "Replace the local file without saving a copy",
                        ],
                    )
                    config.conflict = "replace" if choice == 1 else "keep"
                start = ask_yes_no("Start dry run" if filters.dry_run else "Start backup", True)
            except Cancelled:
                print()
                print_info("Cancelled. Nothing was downloaded.")
                return 130
            if not start:
                print()
                print_info("Backup cancelled. Nothing was downloaded.")
                return 0

            print_header("Scan")
        try:
            files, deps, other = scan_dropbox(
                dbx,
                config.root_path,
                filters,
                config,
                stop_event,
                compact=yes,
            )
        except InterruptedError:
            print_warning("Scan interrupted. Run again to continue.")
            return 130
        except ScanError as error:
            logger.error("Scan failed: %s", error)
            print_error(str(error))
            return 1

        if interrupted:
            return 130

        if not files:
            print_warning("No files to download.")
            return 0

        if not yes:
            total_size = sum(f.size for f in files)
            verb = "Check" if filters.dry_run else "Download"
            try:
                go = ask_yes_no(f"{verb} {len(files):,} files", True, note=f"{size(total_size)} in total")
            except Cancelled:
                print()
                print_info("Cancelled. Nothing was downloaded.")
                return 130
            if not go:
                print()
                print_info("Backup cancelled. Nothing was downloaded.")
                return 0

        stats = DownloadStats()
        run_backup(dbx, files, filters, stats, stop_event, config, compact=yes)
        stats.files_skipped_dependency = deps
        stats.files_skipped_filter = other
        print_summary(
            stats, interrupted, dry_run=filters.dry_run, compact=yes, conflict=config.conflict
        )

        # Log completion
        logger.info(
            "Backup completed: %d downloaded, %d skipped, %d failed",
            stats.files_downloaded,
            stats.files_skipped_exists,
            stats.files_failed,
        )

        if interrupted:
            return 130
        if stats.files_failed > 0:
            return 1
        return 2 if stats.files_deferred > 0 else 0
    finally:
        dbx.close()


def _hidden_input(prompt: str) -> str:
    # getpass can otherwise fall back to visible stdin when no terminal is available.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt).strip()


def run_auth() -> int:
    """Obtain an offline token without displaying credentials or SDK errors."""
    from .display import ask_yes_no, print_error, print_header, print_info, print_success

    print_header("Dropbox sign-in")
    print_info("App settings: https://www.dropbox.com/developers/apps")
    path = Path.cwd() / ".env"
    try:
        from dropbox import DropboxOAuth2FlowNoRedirect

        config = Config.from_env()
        key = config.app_key
        if not key or not ask_yes_no("Use the configured App Key?"):
            key = input("  App Key: ").strip()
        secret = config.app_secret
        if not secret or not ask_yes_no("Use the configured App Secret?"):
            secret = _hidden_input("  App Secret (hidden): ")
        if not key or not secret:
            print_error("Both App Key and App Secret are required.")
            return 1

        flow = DropboxOAuth2FlowNoRedirect(key, secret, token_access_type="offline")
        print_info("Open this URL, allow access and copy the authorization code:")
        print(f"  {flow.start()}")
        code = _hidden_input("  Authorization code (hidden): ")
        if not code:
            print_error("Authorization code is required.")
            return 1
        token = flow.finish(code).refresh_token
        if not token:
            print_error("No refresh token received. Check offline access for this app.")
            return 1
    except (EOFError, KeyboardInterrupt):
        print_info("Setup cancelled. No credentials saved.")
        return 130
    except getpass.GetPassWarning:
        print_error("Hidden input unavailable. Run dbxpull auth in a private terminal.")
        return 1
    except (OSError, ValueError):
        # SDK errors can contain credentials. Never include their text.
        print_error("Setup failed. Check .env, the app settings and the authorization code.")
        return 1
    except Exception:
        print_error("OAuth failed. Check your connection and try again with a new code.")
        return 1

    try:
        save = ask_yes_no(f"Save OAuth credentials to {path}?", default=False)
    except KeyboardInterrupt:
        save = False
    if not save:
        print_info("No credentials saved. Run dbxpull auth again to save a new token.")
        return 0
    try:
        save_credentials(path, key, secret, token)
    except (OSError, ValueError, KeyboardInterrupt):
        print_error("Could not save credentials. Check .env and directory permissions.")
        return 1
    print_success("OAuth credentials saved. Run dbxpull from this directory.")
    return 0


def cli_main() -> int:
    """CLI entry point with argument parsing."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="dbxpull",
        description="Pull a whole Dropbox account down to a local or external drive, in parallel",
    )
    parser.add_argument("-v", "--version", action="version", version=__version__,
                        help="Print the installed version and exit")
    subparsers = parser.add_subparsers(dest="command", help="Commands")

    # Auth command
    subparsers.add_parser(
        "auth",
        help="Set up OAuth authentication with auto-refreshing tokens",
    )

    # Pulling is the default (no subcommand needed)
    pull = subparsers.add_parser(
        "pull",
        help="Pull your Dropbox down (default if no command is given)",
    )

    pull.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Use default filters without prompts and print a short summary",
    )
    pull.add_argument(
        "--conflict",
        choices=("keep", "replace"),
        help="Keep a local copy (default) or replace it after verification",
    )
    pull.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify existing files and plan downloads without transferring data",
    )
    args = parser.parse_args()
    if args.command == "auth":
        return run_auth()
    try:
        if args.command == "pull":
            return main(yes=args.yes, dry_run=args.dry_run, conflict=args.conflict)
        return main()
    except OSError:
        from .display import print_error

        print_error("Cannot access local files. Check destination and log permissions.")
        return 1


if __name__ == "__main__":
    sys.exit(cli_main())
