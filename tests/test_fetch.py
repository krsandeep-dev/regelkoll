from pathlib import Path

import httpx2
import pytest

from regelkoll.ingest import fetch

VALID = {"id": "nibe-x-ihb-sv-1", "work": "nibe-x-ihb", "brand": "nibe", "product": ["X"],
         "doc_type": "installation_manual", "audience": "installer", "language": "sv",
         "revision": "1", "doc_code": "IHB SV 1", "url": "https://example.com/x.pdf",
         "licence": "test"}


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point RAW and INBOX at empty folders in tmp_path."""
    monkeypatch.setattr(fetch, "RAW", tmp_path / "raw")
    monkeypatch.setattr(fetch, "INBOX", tmp_path / "inbox")
    (tmp_path / "raw").mkdir()
    (tmp_path / "inbox").mkdir()
    return tmp_path


def mock_client(status: int, text: str = "") -> tuple[httpx2.Client, list[str]]:
    """A client that answers every request with status and text, and never uses the network."""
    requested: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requested.append(request.url.path)
        return httpx2.Response(status, text=text)

    return httpx2.Client(transport=httpx2.MockTransport(handler)), requested


# An id that could escape corpus/raw/ ("../etc") is rejected by validation.
def test_bad_id_pattern():
    with pytest.raises(fetch.ManifestError, match="id"):
        fetch.validate_entry({**VALID, "id": "../etc"}, 1, set())


# The same id appearing twice in the manifest is rejected.
def test_duplicate_id():
    seen: set[str] = set()
    fetch.validate_entry(VALID, 1, seen)
    with pytest.raises(fetch.ManifestError, match="duplicate"):
        fetch.validate_entry(VALID, 2, seen)


# An inbox file that isn't a PDF (here an HTML error page) is rejected and stays in the inbox.
def test_non_pdf_rejected(tmp_path: Path):
    page = tmp_path / "x.pdf"
    page.write_bytes(b"<html>error</html>")
    with pytest.raises(fetch.FetchError, match="not a PDF"):
        fetch.take_from_inbox(page, tmp_path / "out.pdf")
    assert page.exists()  # left in the inbox


# First run moves the file from the inbox; second run sees the hash matches the lock and skips it.
def test_unchanged_skipped_on_second_run(corpus: Path):
    (corpus / "inbox" / f"{VALID['id']}.pdf").write_bytes(b"%PDF-1.7 test")
    outcome, record = fetch.process_entry(VALID, None, {}, None, [])  # no network on this path
    assert outcome == "inbox"
    outcome, _ = fetch.process_entry(VALID, None, {}, record, [])
    assert outcome == "unchanged"


# A robots.txt that disallows everything blocks the download; only robots.txt is requested.
def test_robots_disallow_blocks(corpus: Path):
    client, requested = mock_client(200, "User-agent: *\nDisallow: /")
    with client, pytest.raises(fetch.FetchError, match="blocked by robots.txt"):
        fetch.process_entry(VALID, client, {}, None, [])
    assert requested == ["/robots.txt"]  # the PDF itself was never requested


# A 503 on robots.txt counts as "unreadable", not as a Disallow, and the PDF is never requested.
def test_robots_503_is_unreadable(corpus: Path):
    client, requested = mock_client(503)
    with client, pytest.raises(fetch.FetchError, match=r"robots.txt unreadable \(HTTP 503\)"):
        fetch.process_entry(VALID, client, {}, None, [])
    assert requested == ["/robots.txt"]
