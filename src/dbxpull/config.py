"""Configuration management for dbxpull."""

import contextlib
import math
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile

# Dependency/build folders to skip by default
DEFAULT_SKIP_DIRS: set[str] = {
    # JavaScript/Node
    "node_modules", ".npm", ".yarn", ".pnpm-store", ".bower_components",
    # Python
    "venv", ".venv", "env", ".env", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".tox", ".nox", "site-packages", ".eggs",
    # Build outputs
    "build", "dist", "out", "target", "_build", ".build",
    # Frontend frameworks
    ".next", ".nuxt", ".svelte-kit", ".turbo", ".parcel-cache",
    ".cache", ".webpack", ".angular", ".expo",
    # IDEs
    ".idea", ".vscode", ".vs", ".eclipse", ".settings",
    # Version control
    ".git", ".hg", ".svn",
    # Other package managers
    "vendor", "bower_components", ".gradle", ".maven", "Pods",
    "DerivedData", "cmake-build-debug", "cmake-build-release",
    # Temp/logs
    "logs", ".logs", "tmp", ".tmp", "temp", ".temp",
}


def _env_stat(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Use a regular, unlinked .env file")
    return info


def _read_env(path: Path, info: os.stat_result | None) -> str:
    if info is None:
        return ""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), encoding="utf-8", newline="") as source:
        if not os.path.samestat(info, os.fstat(source.fileno())):
            raise ValueError(".env changed while opening")
        return source.read()


def _load_env_file(path: Path) -> dict[str, str]:
    """Read only dbxpull settings without exporting secrets to child processes."""
    settings: dict[str, str] = {}
    for raw_line in _read_env(path, _env_stat(path)).splitlines():
        key, sep, value = raw_line.partition("=")
        key = key.strip()
        if not sep or not key.startswith("DROPBOX_"):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] in ("'", '"') and value[0] == value[-1]:
            value = value[1:-1]
        settings.setdefault(key, value)
    return settings


def save_credentials(path: Path, app_key: str, app_secret: str, refresh_token: str) -> None:
    """Replace only the OAuth settings, staging private bytes on the same volume."""
    values = {
        "DROPBOX_APP_KEY": app_key,
        "DROPBOX_APP_SECRET": app_secret,
        "DROPBOX_REFRESH_TOKEN": refresh_token,
    }
    if any(not re.fullmatch(r"[a-zA-Z0-9._~+/=-]+", value) for value in values.values()):
        raise ValueError("Invalid credential format")
    before = _env_stat(path)
    original = _read_env(path, before)
    newline = "\r\n" if "\r\n" in original else "\n"
    seen: set[str] = set()
    lines = []
    for line in original.splitlines(keepends=True):
        key, sep, _ = line.partition("=")
        key = key.strip()
        if sep and key in values:
            if key not in seen:
                lines.append(f'{key}="{values[key]}"{newline}')
                seen.add(key)
        else:
            lines.append(line)
    if lines and not lines[-1].endswith(("\r", "\n")):
        lines.append(newline)
    lines.extend(f'{key}="{value}"{newline}' for key, value in values.items() if key not in seen)

    temp_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=".dbxpull-env-", delete=False) as temp:
            temp_path = temp.name
            if os.name == "posix":
                os.fchmod(temp.fileno(), 0o600)
            temp.write("".join(lines).encode("utf-8"))
            temp.flush()
            os.fsync(temp.fileno())
        now = _env_stat(path)
        if ((now is None) != (before is None)
                or (now and before and (not os.path.samestat(now, before)
                    or now.st_mtime_ns != before.st_mtime_ns
                    or now.st_ctime_ns != before.st_ctime_ns))):
            raise ValueError(".env changed while saving")
        os.replace(temp_path, path)
    finally:
        if temp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temp_path)


@dataclass
class Config:
    """Application configuration."""

    # Dropbox OAuth settings (recommended - auto-refreshes tokens)
    app_key: str = field(default="", repr=False)
    app_secret: str = field(default="", repr=False)
    refresh_token: str = field(default="", repr=False)

    # Legacy access token (deprecated - expires after 4 hours)
    access_token: str = field(default="", repr=False)

    # Dropbox path settings
    root_path: str = ""

    # Local settings
    dest_root: str = ""

    # Limits
    max_gb_per_run: float = 0.0  # 0 = unlimited

    # Performance tuning
    max_concurrent_downloads: int = 6
    min_download_delay: float = 0.05
    download_timeout: int = 300
    chunk_size: int = 1024 * 1024  # 1MB

    # Retry settings
    backoff_base: float = 1.0
    backoff_max: float = 60.0
    backoff_factor: float = 2.0
    max_retries: int = 5

    # Rate limiting
    rate_limit_window: float = 60.0
    rate_limit_threshold: int = 3

    # Directories to skip
    skip_dir_names: set[str] = field(default_factory=lambda: DEFAULT_SKIP_DIRS.copy())

    conflict: str = "keep"

    @classmethod
    def from_env(cls) -> "Config":
        """Create config from environment variables."""
        # Lazily load variables from a local .env file, if present.
        # Explicitly-set environment variables take precedence.
        settings = _load_env_file(Path.cwd() / ".env")
        settings.update((key, value) for key, value in os.environ.items() if key.startswith("DROPBOX_"))

        return cls(
            # OAuth credentials (recommended)
            app_key=settings.get("DROPBOX_APP_KEY", ""),
            app_secret=settings.get("DROPBOX_APP_SECRET", ""),
            refresh_token=settings.get("DROPBOX_REFRESH_TOKEN", ""),
            # Legacy access token
            access_token=settings.get("DROPBOX_ACCESS_TOKEN", ""),
            # Other settings
            root_path=settings.get("DROPBOX_ROOT_PATH", ""),
            dest_root=settings.get("DROPBOX_BACKUP_DEST", ""),
            max_gb_per_run=float(settings.get("DROPBOX_MAX_GB_PER_RUN", "0")),
            max_concurrent_downloads=int(settings.get("DROPBOX_CONCURRENT_DOWNLOADS", "6")),
            download_timeout=int(settings.get("DROPBOX_TIMEOUT", "300")),
            max_retries=int(settings.get("DROPBOX_MAX_RETRIES", "5")),
        )

    def has_refresh_token_auth(self) -> bool:
        """Check if refresh token authentication is configured."""
        return bool(self.app_key and self.app_secret and self.refresh_token)

    def has_legacy_token_auth(self) -> bool:
        """Check if legacy access token authentication is configured."""
        return bool(self.access_token and "PASTE" not in self.access_token)

    def validate(self) -> list[str]:
        """Validate configuration. Returns list of errors."""
        errors = []

        # Check for valid authentication method
        has_refresh = self.has_refresh_token_auth()
        has_legacy = self.has_legacy_token_auth()

        if not has_refresh and not has_legacy:
            if self.refresh_token and not (self.app_key and self.app_secret):
                errors.append("DROPBOX_APP_KEY and DROPBOX_APP_SECRET are required when using refresh token")
            elif self.app_key and self.app_secret and not self.refresh_token:
                errors.append("DROPBOX_REFRESH_TOKEN is required. Run 'dbxpull auth' to obtain one.")
            elif not self.access_token:
                errors.append("No Dropbox authentication configured. Run 'dbxpull auth' to set up.")
            elif "PASTE" in self.access_token:
                errors.append("DROPBOX_ACCESS_TOKEN contains placeholder text")

        if self.conflict not in ("keep", "replace"):
            errors.append("Choose keep or replace for local conflicts")

        if not self.dest_root:
            errors.append("Destination directory is required")
        else:
            dest = Path(self.dest_root)
            if dest.is_symlink():
                errors.append("Destination must not be a symlink")
            elif dest.exists() and not dest.is_dir():
                errors.append(f"Destination exists but is not a directory: {dest}")

        if self.max_concurrent_downloads < 1:
            errors.append("max_concurrent_downloads must be at least 1")
        elif self.max_concurrent_downloads > 20:
            errors.append("max_concurrent_downloads should not exceed 20")

        if self.download_timeout < 30:
            errors.append("download_timeout should be at least 30 seconds")

        if self.max_retries < 1:
            errors.append("max_retries must be at least 1")
        if self.chunk_size < 1:
            errors.append("chunk_size must be at least 1")
        if self.max_gb_per_run < 0 or not math.isfinite(self.max_gb_per_run * 1e9):
            errors.append("max_gb_per_run must be finite and nonnegative")

        return errors

    def ensure_dest_exists(self) -> Path:
        """Ensure destination directory exists. Returns Path."""
        dest = Path(self.dest_root)
        dest.mkdir(parents=True, exist_ok=True)
        return dest
