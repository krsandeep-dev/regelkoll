"""Fetch every document in corpus/manifest.yaml into corpus/raw/<id>.pdf.

Run from the repo root:  uv run python -m regelkoll.ingest.fetch

Each entry is "unchanged" (raw file matches the lock), taken from corpus/inbox/,
or downloaded if robots.txt allows it. Results go to corpus/manifest.lock.json.
"""

import hashlib
import json
import re
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx2
import yaml

MANIFEST = Path("corpus/manifest.yaml")
LOCK = Path("corpus/manifest.lock.json")
RAW = Path("corpus/raw")
INBOX = Path("corpus/inbox")

USER_AGENT = "regelkoll/0.1 (learning project)"
TIMEOUT_S = 60.0
MAX_BYTES = 200 * 1024 * 1024  # 200 MB
CHUNK_BYTES = 1024 * 1024
RETRY_WAITS_S = (2, 4, 8)  # 3 retries, so at most 4 attempts
MAX_RETRY_AFTER_S = 60
PAUSE_AFTER_DOWNLOAD_S = 2
PDF_MAGIC = b"%PDF-"

REQUIRED = ("id", "work", "brand", "product", "doc_type", "audience",
            "language", "revision", "doc_code", "url", "licence")
OPTIONAL = ("variant",)
# Used with fullmatch(), so the whole string must match. (re's "$" would also
# accept a trailing newline.) The id becomes a file name, so this blocks "../".
SLUG = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
DOC_TYPES = ("installation_manual", "user_manual", "service_instruction")
AUDIENCES = ("installer", "homeowner")
LANGUAGES = ("en", "sv", "multi")

LockEntry = dict[str, Any]


class ManifestError(Exception):
    """The manifest is invalid. Nothing is fetched."""


class FetchError(Exception):
    """One entry failed. The message is the reason."""


class RetryableError(FetchError):
    """A failure worth another attempt: timeout, dropped connection, 429 or 5xx."""

    def __init__(self, reason: str, retry_after_s: int | None = None) -> None:
        super().__init__(reason)
        self.retry_after_s = retry_after_s


# ---------------------------------------------------------------- manifest

def load_manifest(path: Path) -> list[dict[str, Any]]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as err:
        raise ManifestError(f"manifest: not valid YAML: {err}") from err
    if not isinstance(data, list):
        raise ManifestError("manifest: the top level must be a list of entries")
    seen_ids: set[str] = set()
    for position, entry in enumerate(data, start=1):
        validate_entry(entry, position, seen_ids)
    return data


def validate_entry(entry: Any, position: int, seen_ids: set[str]) -> None:
    if not isinstance(entry, dict):
        raise ManifestError(f"entry {position}: not a mapping")
    entry_id = entry.get("id")
    name = entry_id if isinstance(entry_id, str) else f"entry {position}"

    for field in REQUIRED:
        if field not in entry:
            raise ManifestError(f"{name}: {field}: missing")
    for field in entry:
        if field not in REQUIRED and field not in OPTIONAL:
            raise ManifestError(f"{name}: {field}: unknown field")

    if not isinstance(entry_id, str) or not SLUG.fullmatch(entry_id):
        raise ManifestError(f"{name}: id: must match ^[a-z0-9]+(-[a-z0-9]+)*$")
    if entry_id in seen_ids:
        raise ManifestError(f"{name}: id: duplicate")
    seen_ids.add(entry_id)
    for field in ("work", "brand"):
        if not isinstance(entry[field], str) or not SLUG.fullmatch(entry[field]):
            raise ManifestError(f"{name}: {field}: must match ^[a-z0-9]+(-[a-z0-9]+)*$")

    variant = entry.get("variant")
    if "variant" in entry and (not isinstance(variant, str) or not SLUG.fullmatch(variant)):
        raise ManifestError(f"{name}: variant: must match ^[a-z0-9]+(-[a-z0-9]+)*$")
    # Tuples, not sets: "in" on a tuple compares with ==, so a list value
    # gives a clean error instead of "unhashable type".
    if entry["doc_type"] not in DOC_TYPES:
        raise ManifestError(f"{name}: doc_type: must be one of {', '.join(DOC_TYPES)}")
    if entry["audience"] not in AUDIENCES:
        raise ManifestError(f"{name}: audience: must be one of {', '.join(AUDIENCES)}")
    if entry["language"] not in LANGUAGES:
        raise ManifestError(f"{name}: language: must be one of {', '.join(LANGUAGES)}")

    product = entry["product"]
    if not isinstance(product, list) or not product or not all(isinstance(p, str) for p in product):
        raise ManifestError(f"{name}: product: must be a non-empty list of strings")
    for field in ("revision", "doc_code"):
        if not isinstance(entry[field], str):
            raise ManifestError(f"{name}: {field}: must be a string (put it in quotes)")
    if not isinstance(entry["url"], str) or not entry["url"].startswith("https://"):
        raise ManifestError(f"{name}: url: must start with https://")


# ---------------------------------------------------------------- lock file

def load_lock(path: Path) -> dict[str, LockEntry]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def write_lock(path: Path, lock: dict[str, LockEntry]) -> None:
    # Write a temporary file, then rename it over the old lock. A crash
    # mid-write leaves the old lock intact instead of half a file.
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(lock, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def make_lock_entry(sha256: str, size: int, source: str, final_url: str | None) -> LockEntry:
    entry: LockEntry = {
        "sha256": sha256,
        "bytes": size,
        "source": source,
        "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if final_url is not None:
        entry["final_url"] = final_url
    return entry


# ---------------------------------------------------------------- file checks

def sha256_file(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def check_pdf(path: Path) -> None:
    size = path.stat().st_size
    if size > MAX_BYTES:
        raise FetchError(f"{path} is {size} bytes, over the {MAX_BYTES} byte limit")
    with path.open("rb") as f:
        if f.read(len(PDF_MAGIC)) != PDF_MAGIC:
            raise FetchError(f"{path} is not a PDF (does not start with %PDF-)")


def take_from_inbox(src: Path, dest: Path) -> tuple[str, int]:
    """Check, hash and move src to dest. Returns (sha256, bytes)."""
    check_pdf(src)  # on failure the file stays in the inbox
    sha256 = sha256_file(src)
    size = src.stat().st_size
    src.replace(dest)
    return sha256, size


# ---------------------------------------------------------------- robots.txt

# Cache value: a parser, or the reason robots.txt could not be read.
RobotsCache = dict[str, RobotFileParser | str]


def robots_allows(client: httpx2.Client, url: str, cache: RobotsCache) -> bool:
    """True if allowed, False on a real Disallow. Raises if robots.txt is unreadable."""
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}"
    if origin not in cache:
        cache[origin] = fetch_robots(client, origin)
    parser = cache[origin]
    if isinstance(parser, str):
        raise FetchError(f"robots.txt unreadable ({parser}); try again later")
    return parser.can_fetch(USER_AGENT, url)


def fetch_robots(client: httpx2.Client, origin: str) -> RobotFileParser | str:
    """Returns a parser, or the reason robots.txt could not be read."""
    try:
        response = client.get(f"{origin}/robots.txt")
    except (httpx2.HTTPError, httpx2.InvalidURL) as err:
        return f"{type(err).__name__}: {err}"  # timeout or connection error
    parser = RobotFileParser()
    if response.status_code == 404:
        parser.parse([])  # no robots.txt: everything is allowed
    elif response.status_code == 200:
        parser.parse(response.text.splitlines())
    else:
        return f"HTTP {response.status_code}"  # 401, 403, 5xx and anything else
    return parser


# ---------------------------------------------------------------- download

def download_to(client: httpx2.Client, url: str, dest: Path) -> tuple[str, int, str]:
    """Download url to dest via dest.part. Returns (sha256, bytes, final_url)."""
    part = dest.with_name(dest.name + ".part")
    try:
        sha256, size, final_url = download_with_retries(client, url, part)
        check_pdf(part)
        part.replace(dest)
        return sha256, size, final_url
    finally:
        # After a success the .part is already gone. After any failure,
        # including Ctrl-C, this removes it.
        part.unlink(missing_ok=True)


def download_with_retries(client: httpx2.Client, url: str, part: Path) -> tuple[str, int, str]:
    for wait_s in RETRY_WAITS_S:
        try:
            return download_once(client, url, part)
        except RetryableError as err:
            time.sleep(retry_delay(err, wait_s))
    return download_once(client, url, part)  # last attempt: any error goes to the caller


def retry_delay(err: RetryableError, default_s: int) -> int:
    if err.retry_after_s is None:
        return default_s
    if err.retry_after_s > MAX_RETRY_AFTER_S:
        raise FetchError(f"server asked to wait {err.retry_after_s} s; run again later")
    return err.retry_after_s


def download_once(client: httpx2.Client, url: str, part: Path) -> tuple[str, int, str]:
    try:
        with client.stream("GET", url) as response:
            check_status(response)
            check_content_length(response)
            final_url = str(response.url)  # the URL after redirects
            if not final_url.startswith("https://"):
                raise FetchError(f"redirected to a non-https URL: {final_url}")
            sha256, size = stream_to_file(response, part)
    except (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError) as err:
        raise RetryableError(f"{type(err).__name__}: {err}") from err
    except (httpx2.HTTPError, httpx2.InvalidURL) as err:  # e.g. TooManyRedirects
        raise FetchError(f"{type(err).__name__}: {err}") from err
    return sha256, size, final_url


def check_status(response: httpx2.Response) -> None:
    status = response.status_code
    if status == 429 or status >= 500:
        retry_after_s = parse_whole_number(response.headers.get("Retry-After"))
        raise RetryableError(f"HTTP {status}", retry_after_s)
    if not 200 <= status < 300:
        raise FetchError(f"HTTP {status}")


def check_content_length(response: httpx2.Response) -> None:
    size = parse_whole_number(response.headers.get("Content-Length"))
    if size is not None and size > MAX_BYTES:
        raise FetchError(f"Content-Length {size} is over the {MAX_BYTES} byte limit")


def parse_whole_number(value: str | None) -> int | None:
    """'120' -> 120. None, '' or anything else (such as an HTTP date) -> None."""
    if value is not None and re.fullmatch(r"[0-9]+", value.strip()):
        return int(value)
    return None


def stream_to_file(response: httpx2.Response, part: Path) -> tuple[str, int]:
    """Write the body to part, hashing and counting as it arrives."""
    digest = hashlib.sha256()
    size = 0
    with part.open("wb") as f:  # "wb" empties the file left by an earlier attempt
        for chunk in response.iter_bytes(CHUNK_BYTES):
            size += len(chunk)
            if size > MAX_BYTES:
                raise FetchError(f"download passed the {MAX_BYTES} byte limit")
            digest.update(chunk)
            f.write(chunk)
    return digest.hexdigest(), size


# ---------------------------------------------------------------- one entry

def process_entry(entry: dict[str, Any], client: httpx2.Client, robots: RobotsCache,
                  old: LockEntry | None, warnings: list[str]) -> tuple[str, LockEntry]:
    """Returns (outcome, lock entry). Raises FetchError if the entry failed."""
    entry_id, url = entry["id"], entry["url"]
    dest = RAW / f"{entry_id}.pdf"

    if old is not None and dest.exists() and sha256_file(dest) == old["sha256"]:
        return "unchanged", old

    inbox_file = INBOX / f"{entry_id}.pdf"
    if inbox_file.exists():
        sha256, size = take_from_inbox(inbox_file, dest)
        return "inbox", make_lock_entry(sha256, size, "inbox", None)

    if not robots_allows(client, url, robots):
        raise FetchError(f"blocked by robots.txt: save by hand to {inbox_file}")
    try:
        sha256, size, final_url = download_to(client, url, dest)
    finally:
        time.sleep(PAUSE_AFTER_DOWNLOAD_S)  # also after a failed download

    first_host, final_host = urlsplit(url).hostname, urlsplit(final_url).hostname
    if first_host != final_host:
        warnings.append(f"{entry_id}: redirected from {first_host} to {final_host}; "
                        f"robots.txt was checked for {first_host} only")
    return "downloaded", make_lock_entry(sha256, size, "url", final_url)


# ---------------------------------------------------------------- orphans

def find_orphans(ids: list[str]) -> list[Path]:
    expected = {f"{entry_id}.pdf" for entry_id in ids}
    raw_orphans = [p for p in visible_files(RAW) if p.name not in expected]
    return raw_orphans + visible_files(INBOX)


def visible_files(folder: Path) -> list[Path]:
    """Everything in folder except dotfiles such as .DS_Store."""
    if not folder.is_dir():
        return []
    return sorted(p for p in folder.iterdir() if not p.name.startswith("."))


# ---------------------------------------------------------------- main

def main() -> int:
    if not MANIFEST.exists():
        print(f"{MANIFEST} not found: run from the repo root", file=sys.stderr)
        return 1
    try:
        entries = load_manifest(MANIFEST)
    except ManifestError as err:
        print(f"manifest error: {err}", file=sys.stderr)
        return 1

    ids = [entry["id"] for entry in entries]
    old_lock = load_lock(LOCK)
    # Start from the old entries of ids still in the manifest. Unchanged and
    # failed ids keep them; ids that were removed from the manifest drop out.
    new_lock = {entry_id: old_lock[entry_id] for entry_id in ids if entry_id in old_lock}
    counts = {"downloaded": 0, "inbox": 0, "unchanged": 0, "failed": 0}
    failures: list[str] = []
    warnings: list[str] = []
    robots: RobotsCache = {}
    RAW.mkdir(exist_ok=True)

    headers = {"User-Agent": USER_AGENT}
    try:
        with httpx2.Client(timeout=TIMEOUT_S, follow_redirects=True, headers=headers) as client:
            for entry in entries:
                entry_id = entry["id"]
                old = old_lock.get(entry_id)
                try:
                    outcome, record = process_entry(entry, client, robots, old, warnings)
                except (FetchError, OSError) as err:
                    counts["failed"] += 1
                    failures.append(f"{entry_id}: {err}")
                    continue
                counts[outcome] += 1
                new_lock[entry_id] = record
                if old is not None and record["sha256"] != old["sha256"]:
                    warnings.append(f"{entry_id}: sha256 differs from the lock; the source changed")
    finally:
        write_lock(LOCK, new_lock)  # also after Ctrl-C, so finished files stay recorded

    orphans = find_orphans(ids)
    for warning in warnings:
        print(f"warning: {warning}")
    for orphan in orphans:
        print(f"orphan: {orphan}")
    for failure in failures:
        print(f"failed: {failure}")
    print(f"entries={len(entries)} downloaded={counts['downloaded']} inbox={counts['inbox']} "
          f"unchanged={counts['unchanged']} failed={counts['failed']} orphans={len(orphans)}")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
