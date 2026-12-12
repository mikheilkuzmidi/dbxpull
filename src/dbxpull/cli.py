"""Command-line interface for dbxpull."""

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
    from .display import Colors, print_info, print_warning

    print_info("No destination folder configured.")
    print()

    # Try GUI dialog first
    print_info("Opening folder picker...")
    folder = select_folder_dialog()

    if folder:
        return folder

    # Fall back to terminal input
    print_warning("Could not open folder picker. Please enter path manually.")
    try:
        path = input(f"  {Colors.CYAN}?{Colors.RESET} Enter backup destination path: ").strip()
        return path if path else None
    except (EOFError, KeyboardInterrupt):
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
    from .display import print_error, print_header, print_info, print_success, print_warning
    from .utils import human_size

    try:
        import dropbox
        from dropbox.exceptions import AuthError
    except ImportError:
        print_error("The 'dropbox' package is required.")
        print_info("Install it with: pip install dropbox")
        sys.exit(1)

    # Validate config
    errors = config.validate()
    if errors:
        for error in errors:
            print_error(error)
        sys.exit(1)

    dest = config.ensure_dest_exists()
    if not compact:
        print_header("Configuration")
        print_success(f"Destination: {dest}")
        # Show disk space
        try:
            usage = shutil.disk_usage(dest)
            print_info(f"Disk: {usage.free / 1e9:.1f} GB free / {usage.total / 1e9:.1f} GB total")
        except OSError:
            pass

        print()
        print_info(f"Threads: {config.max_concurrent_downloads}")
        print_info(f"Timeout: {config.download_timeout}s")
        print_info(f"Max retries: {config.max_retries}")

        # Connect to Dropbox
        print()
        print_info("Connecting to Dropbox...")

    try:
        # Use refresh token authentication if available (recommended - auto-refreshes)
        if config.has_refresh_token_auth():
            if not compact:
                print_info("Using refresh token authentication (auto-refresh enabled)")
            dbx = dropbox.Dropbox(
                app_key=config.app_key,
                app_secret=config.app_secret,
                oauth2_refresh_token=config.refresh_token,
                timeout=config.download_timeout,
                max_retries_on_error=0,
                max_retries_on_rate_limit=0,
            )
        else:
            # Fall back to legacy access token
            print_warning("Using legacy access token (may expire during long backups)")
            print_info("Run 'dbxpull auth' to set up auto-refreshing tokens")
            dbx = dropbox.Dropbox(
                oauth2_access_token=config.access_token,
                timeout=config.download_timeout,
                max_retries_on_error=0,
                max_retries_on_rate_limit=0,
            )

        account = dbx.users_get_current_account()
        if compact:
            return dbx
        print_success(f"Connected: {account.name.display_name} ({account.email})")

        # Show storage usage
        try:
            space = dbx.users_get_space_usage()
            if hasattr(space.allocation, "get_individual"):
                allocated = space.allocation.get_individual().allocated
                print_info(f"Storage: {human_size(space.used)} / {human_size(allocated)}")
        except Exception:
            pass

        return dbx

    except AuthError:
        print_error("Authentication failed.")
        if config.has_refresh_token_auth():
            print_info("Your refresh token may be invalid. Run 'dbxpull auth' to re-authenticate.")
        else:
            print_info(
                "Your access token has expired. Run 'dbxpull auth' to set up auto-refreshing tokens."
            )
        sys.exit(1)
    except Exception:
        print_error("Connection failed. Check your network and Dropbox credentials.")
        sys.exit(1)


def configure_filters(*, dry_run: bool = False) -> "FilterOptions":
    """Interactive filter configuration."""
    from .display import Colors, ask_choice, ask_yes_no, print_header, print_success, print_warning
    from .models import FilterOptions
    from .utils import human_size, parse_size

    filters = FilterOptions()

    print_header("Backup Options")
    print()

    # Dependency folders
    print(f"  {Colors.BOLD}Dependency Folders{Colors.RESET}")
    print(
        f"  {Colors.DIM}Includes: node_modules, venv, .next, dist, build, __pycache__, .git, etc.{Colors.RESET}"
    )
    print()

    filters.skip_dependencies = ask_yes_no("Skip dependency/build folders?", True)
    print_success(
        "Will skip dependency folders" if filters.skip_dependencies else "Will include all folders"
    )
    print()

    # Advanced filters
    if ask_yes_no("Configure advanced filters?", False):
        # Extension filters
        choice = ask_choice(
            "File type filter?",
            ["All file types", "Include only specific extensions", "Exclude specific extensions"],
            0,
        )

        if choice == 1:
            ext_input = input("\n  Enter extensions to include (e.g., jpg,png,pdf): ").strip()
            if ext_input:
                from .filters import parse_extensions

                filters.include_extensions = parse_extensions(ext_input)
                print_success(f"Including only: {', '.join(sorted(filters.include_extensions))}")
        elif choice == 2:
            ext_input = input("\n  Enter extensions to exclude (e.g., log,tmp,bak): ").strip()
            if ext_input:
                from .filters import parse_extensions

                filters.exclude_extensions = parse_extensions(ext_input)
                print_success(f"Excluding: {', '.join(sorted(filters.exclude_extensions))}")

        # Size filters
        print(f"\n  {Colors.BOLD}Size Filters{Colors.RESET} (e.g., 1KB, 10MB, 1GB, or 0 for none)")

        try:
            min_input = input("  Minimum file size: ").strip()
            if min_input and min_input != "0":
                filters.min_size_bytes = parse_size(min_input)
                print_success(f"Minimum size: {human_size(filters.min_size_bytes)}")
        except ValueError:
            print_warning("Invalid size, skipping")

        try:
            max_input = input("  Maximum file size: ").strip()
            if max_input and max_input != "0":
                filters.max_size_bytes = parse_size(max_input)
                print_success(f"Maximum size: {human_size(filters.max_size_bytes)}")
        except ValueError:
            print_warning("Invalid size, skipping")

    print()
    filters.dry_run = dry_run or ask_yes_no("Perform a dry run (no actual downloads)?", False)
    if filters.dry_run:
        print_warning("DRY RUN MODE ENABLED")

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
        Colors,
        ask_choice,
        ask_yes_no,
        print_banner,
        print_error,
        print_header,
        print_info,
        print_summary,
        print_warning,
    )
    from .downloader import run_backup
    from .models import DownloadStats, FilterOptions
    from .scanner import ScanError, scan_dropbox
    from .utils import human_size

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
        print_header("Configuration")
        print()
        print_error("No Dropbox authentication configured!")
        print()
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
            print_info(f"Log file: {log_file}")
            filters = configure_filters(dry_run=dry_run)
            if conflict is None:
                choice = ask_choice(
                    "If a local file differs from Dropbox:",
                    [
                        "Keep a local copy alongside the verified download",
                        "Replace the local file without saving a copy",
                    ],
                )
                config.conflict = "replace" if choice == 1 else "keep"
            # Show summary before starting
            print_header("Ready to Preview" if filters.dry_run else "Ready to Backup")
            print()
            print(f"    {Colors.BOLD}Source:{Colors.RESET}  Dropbox:{config.root_path or '/'}")
            print(f"    {Colors.BOLD}Dest:{Colors.RESET}    {config.dest_root}")
            print(f"    {Colors.BOLD}Threads:{Colors.RESET} {config.max_concurrent_downloads}")
            print(f"    {Colors.BOLD}Conflicts:{Colors.RESET} {config.conflict}")
            if config.max_gb_per_run > 0:
                print(
                    f"    {Colors.BOLD}Limit:{Colors.RESET}   {config.max_gb_per_run:.0f} GB per run"
                )
            print()

            if not ask_yes_no("Start preview?" if filters.dry_run else "Start backup?", True):
                print_info("Backup cancelled.")
                return 0

            # Scan Dropbox
            print_header("Scanning")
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
            verb = "Preview" if filters.dry_run else "Process"
            if not ask_yes_no(f"{verb} {len(files):,} files ({human_size(total_size)})?"):
                print_info("Backup cancelled.")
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

    print_header("Dropbox OAuth Setup")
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

    if not ask_yes_no(f"Save OAuth credentials to {path}?", default=False):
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
