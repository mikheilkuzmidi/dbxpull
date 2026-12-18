# dbxpull

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Download a Dropbox folder or a whole account to a local or external drive. dbxpull downloads in parallel, reads files back from disk and checks their Dropbox content hashes. Run it again to skip verified matches.

![Interactive dbxpull run: options answered with the arrow keys, four download lanes and the verification summary](docs/dbxpull.gif?v=9bfde99e)

This interactive run uses the Dropbox SDK against a local HTTP test server with 14 files. Two files in `node_modules` are skipped, `orders.csv` already matches and is not downloaded again, and the locally edited `sales.csv` is kept beside the verified download. All 12 selected files match their Dropbox content hashes.

## Installation

Use Python 3.10 or newer and Git. Choose one command to install the CLI from this repository.

**pipx**

```bash
pipx install git+https://github.com/mikheilkuzmidi/dbxpull.git
```

**uv**

```bash
uv tool install git+https://github.com/mikheilkuzmidi/dbxpull.git
```

Run `dbxpull --help` to check your installation. For an editable checkout, see [Development and tests](#development-and-tests).

### Terminal controls

Use `dbxpull --help` (`-h`) for usage and `dbxpull --version` (`-v`) for the bare version number. Both work without opening a session or scanning files. The interactive display inherits the terminal background, with cyan for focus, green for success and yellow for warnings. Set `NO_COLOR=1` to turn off colour.

## Setup

1. Create a scoped app in the [Dropbox App Console](https://www.dropbox.com/developers/apps). Choose **Full Dropbox** to read the entire account.
2. Enable `files.metadata.read`, `files.content.read` and `account_info.read` under **Permissions** and submit the changes.
3. Open a private working directory **outside the download destination**. Run the following command from there.

```bash
dbxpull auth
```

Enter your App Key and App Secret, open the authorization URL, allow access and paste the code. The App Secret and authorization code require a terminal that supports hidden input. The CLI does not display tokens.

Answer **yes** to save the OAuth settings in the current directory's `.env`. Pressing Enter declines and leaves the file unchanged. The save preserves unrelated settings, refuses links and uses a private temporary file with mode `0600` on POSIX. The file contains plaintext credentials. Keep it private and out of version control.

Run dbxpull from that same working directory. It reads `.env` there and writes `dbxpull.log` there. Explicit environment variables take precedence. OAuth refresh tokens renew expiring access tokens unless access is revoked. An existing `DROPBOX_ACCESS_TOKEN` still works when refresh credentials are absent, but can expire during a long run.

### Settings

Add these optional settings to your `.env` as needed. The interactive CLI offers a folder picker when no destination is set. The full list is in [.env.example](.env.example).

```ini
DROPBOX_BACKUP_DEST="/path/to/downloads"
DROPBOX_ROOT_PATH=""
DROPBOX_CONCURRENT_DOWNLOADS="6"
DROPBOX_MAX_GB_PER_RUN="0"
DROPBOX_TIMEOUT="300"
DROPBOX_MAX_RETRIES="5"
```

An empty root selects the whole account. The default is six workers, with a maximum of 20. The run limit uses decimal GB. Zero disables it. Use one setting per line, with comments on separate lines.

## Usage

Run `dbxpull` or `dbxpull pull` for interactive options. Answer with the arrow keys and Enter, or press `y` or `n`. Esc cancels before anything is downloaded. You can filter by directory, file extension or size. The CLI asks how to handle local differences before downloading.

For a configured destination, `-y` uses the default filters without prompts and prints a compact summary. The following commands preview the run and then download with the default conflict policy.

```bash
dbxpull pull -y --dry-run
dbxpull pull -y --conflict keep
```

A dry run lists Dropbox, verifies existing files and reports planned downloads and local differences. It does not transfer file contents, replace files or save conflict copies. It can create the destination directory and log.

### Local changes

A different size or hash may reflect a local edit, an update in Dropbox or damaged data. Choose a policy for the run.

| Option | When the local file differs |
| --- | --- |
| `--conflict keep` (default) | Save the existing bytes beside the original as `name.local-<unique suffix>`, then put the verified Dropbox file at the original path. Allow extra space for the copy. |
| `--conflict replace` | Deliberately replace the existing file after verification, without saving a copy. |

An identical file is always skipped after verification. The log records saved copy paths. If preservation fails, the original stays in place. dbxpull refuses symlinks in the destination tree. For a conflicting file, it hashes the local contents before transfer and checks them again before replacement. If the bytes change, dbxpull leaves the edited file in place and reports a failure, even with `--conflict replace`. Avoid concurrent writers to the destination. These checks do not lock the filesystem.

## Verification and resume

1. The entire paginated scan must succeed before any download starts. A repeated cursor or conflicting destination paths abort the scan. The selected metadata stays in memory. At most twice the worker count is submitted to the download pool at once.
2. Each transfer requests the scanned revision and checks the returned ID, revision, size and hash. It streams into a unique sibling `.dbxpull-*.part` file, flushes it to disk and reads it back before publication.
3. The [Dropbox content hash](https://www.dropbox.com/developers/reference/content-hash) uses SHA-256 on each 4 MiB block, then hashes the concatenated binary digests. Missing or invalid hashes fail verification. Each run reads existing files again, including files with the expected size.
4. Failed transfers and integrity checks are retried up to `DROPBOX_MAX_RETRIES` total attempts. Rate limits trigger backoff. Failed or interrupted transfers leave the previous file in place. Ctrl+C stops scheduling work. A pending request can take time to return.
5. Run again to resume. Completed files are checked and unfinished files restart. A force-kill or power loss may leave hidden partial files. Remove these only when no pull is running.

The summary counts verified files, downloads, skipped matches, local differences, copies saved, replacements and failures. A run limit defers whole files that no longer fit. It counts file sizes and excludes retry traffic. Increase the limit for a file larger than the budget.

Verification covers selected revisions and bytes checked during this run. dbxpull does not schedule runs, maintain a version history, preserve all filesystem metadata or delete local files removed from Dropbox.

| Exit code | Meaning |
| --- | --- |
| `0` | Successful run, successful preview or cancellation before downloading |
| `1` | Configuration, scan, download, preservation or verification failure |
| `2` | Files deferred by the run limit |
| `130` | Interrupted with Ctrl+C or a termination signal |

## Skipped Folders

Fifty three folder names are skipped by default, the full list being `DEFAULT_SKIP_DIRS` in `src/dbxpull/config.py`:

`node_modules`, `.npm`, `.yarn`, `.pnpm-store`, `bower_components`, `venv`, `.venv`, `env`, `__pycache__`, `site-packages`, `.git`, `.hg`, `.svn`, `build`, `_build`, `dist`, `out`, `target`, `.next`, `.nuxt`, `.svelte-kit`, `.angular`, `.expo`, `.turbo`, `.parcel-cache`, `.webpack`, `.gradle`, `.maven`, `cmake-build-debug`, `cmake-build-release`, `Pods`, `DerivedData`, `.idea`, `.vscode`, `.vs`, `.eclipse`, `.settings`, `.cache`, `.mypy_cache`, `.pytest_cache`, `.tox`, `.nox`, `.eggs`, `.build`, `.env`, `logs`, `.logs`, `temp`, `.temp`, `tmp`, `.tmp`, `vendor`, `.bower_components`.

Directory matching is case-insensitive. Only parent directory names are matched, so an ordinary file such as `/project/.env` or `/project/build` is included. Turn off dependency filtering at the prompt to include these directories too.

## Development and tests

```bash
git clone https://github.com/mikheilkuzmidi/dbxpull.git
cd dbxpull
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]" build twine
python -m pip check
python -m pytest --cov=dbxpull --cov-report=term-missing
python -m ruff check .
python -m mypy src/dbxpull
python -m build
python -m twine check --strict dist/*
```

Tests use dummy credentials and local fixtures. The end-to-end tests launch the CLI and use the real Dropbox SDK over loopback for OAuth renewal, pagination, rate limiting, interrupted transfers, retries, verified resume and conflict handling. Hash vectors cover empty files and 4 MiB boundaries. No Dropbox account or repository secrets are needed.

Run the separate load check on macOS or Linux from the editable checkout.

```bash
python scripts/load_check.py --files 700000 --page-size 1000 --workers 6
```

This generates SDK metadata one page at a time and runs the production scanner, filters, path checks, budget accounting and bounded scheduler in dry-run mode. It reports wall time for both stages, process peak RSS in MiB and the high-water mark for submitted work. The scan time includes metadata generation. No payloads are downloaded or hashed and no per-entry files are created. Use the smaller end-to-end tests for transfer and hash verification.

## CI and releases

[Tests](.github/workflows/tests.yml) runs on branch pushes and pull requests. It separates unit tests from CLI subprocess tests, with timeouts for both. The matrix covers Python 3.10 through 3.15 on Linux and 3.12 on macOS and Windows. Packaging runs after the matrix succeeds. It checks lint, types, a smaller load run, both distributions and installed entry points in clean environments.

For a future stable release, update the version in `pyproject.toml` and `src/dbxpull/__init__.py` together. Run all checks, review the intended commit and validate the proposed tag locally with `python scripts/check_release.py vX.Y.Z` on Python 3.11 or later, substituting the exact new version.

Only when ready to publish, create and push that new stable tag on the reviewed commit. The [release workflow](.github/workflows/release.yml) checks the tag, reuses the full test and package workflow, then attaches the checked wheel and source archive to a GitHub Release. Only the final job can write repository contents. It requires the tag to already exist. No PyPI upload is configured.

## License

[MIT](LICENSE)
