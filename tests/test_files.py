"""The files' declared sizes and dates are compared with what their servers send."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import datetime as dt

from fair2_validator.files import fetch, modified_until, size_matches
from fair2_validator.spec import SpecNotFound, find_spec
from fair2_validator.validate import validate

BODY = b"x" * 1000
BEFORE = "Tue, 01 Dec 2026 10:00:00 GMT"  # before the document's dateModified
AFTER = "Thu, 03 Dec 2026 09:30:00 GMT"


class _Server(BaseHTTPRequestHandler):
    """A server answering HEAD requests, one way per path."""

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        path = self.path.split("?")[0]
        if path == "/missing.csv":
            self.send_response(404)
            self.send_header("Content-Length", "0")
        elif path == "/moved.csv":
            self.send_response(301)
            self.send_header("Location", "/file.csv")
            self.send_header("Content-Length", "0")
        elif path == "/no-head.csv":
            self.send_response(405)
            self.send_header("Content-Length", "0")
        elif path == "/no-length.csv":
            self.send_response(200)  # a stream, its length unknown
        elif path == "/compressed.csv":
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", "120")
        elif path == "/encoding.csv":
            # what the client asked for, as the length: 1000 only without compression
            self.send_response(200)
            identity = self.headers.get("Accept-Encoding") == "identity"
            self.send_header("Content-Length", str(len(BODY) if identity else 120))
        else:
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
        self.send_header("Last-Modified", AFTER if path == "/late.csv" else BEFORE)
        self.end_headers()


@pytest.fixture(scope="module")
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Server)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


@pytest.fixture(scope="session")
def spec():
    try:
        return find_spec()
    except SpecNotFound as e:
        pytest.skip(f"fair2-spec not available: {e}")


def test_sizes_in_bytes_are_exact():
    assert size_matches("1000", 1000)
    assert size_matches(" 1000 B", 1000)
    assert size_matches("1000 bytes", 1000)
    assert not size_matches("1001", 1000)
    assert not size_matches("1000.0", 1000)


def test_sizes_with_a_unit_are_as_precise_as_written():
    assert size_matches("25 MB", 25_400_000)
    assert size_matches("25 MB", 25 * 1024 ** 2)  # MB written for MiB
    assert not size_matches("25 MB", 27_000_000)  # 27 MB, 25.7 MiB
    assert size_matches("1.5 kB", 1_500)
    assert not size_matches("1.5 kB", 1_600)
    assert size_matches("2 GiB", 2 * 1024 ** 3)
    assert not size_matches("1.5 GiB", 1_500_000_000)  # 1.4 GiB: GiB is only binary


def test_what_is_not_a_size():
    assert size_matches("about 25 MB", 1000) is None
    assert size_matches("", 1000) is None


def test_how_the_size_is_read(server):
    assert fetch(f"{server}/file.csv").size == 1000
    assert fetch(f"{server}/moved.csv").size == 1000
    assert fetch(f"{server}/no-head.csv").status == 405
    assert fetch(f"{server}/no-length.csv").reason == "no size given"
    assert fetch(f"{server}/encoding.csv").size == 1000    # asked uncompressed
    assert fetch(f"{server}/missing.csv").status == 404
    compressed = fetch(f"{server}/compressed.csv")
    assert compressed.size is None and compressed.reason == "it is served compressed"


def _with_files(spec, tmp_path, *files):
    """The spec's example, its first distributions given these (contentUrl, contentSize)."""
    doc = json.loads(spec.example_file.read_text())
    doc["dateModified"] = "2026-12-02"
    doc["dateUpdated"] = "2025-11-19"  # the same property: the latest counts
    doc["distribution"] = [dict(d, contentUrl=url, contentSize=size)
                           for d, (url, size) in zip(doc["distribution"], files)]
    path = tmp_path / "fair2.json"
    path.write_text(json.dumps(doc))
    return path


def test_files_are_checked_only_when_asked(spec, server, tmp_path):
    path = _with_files(spec, tmp_path, (f"{server}/file.csv", "5"))
    assert validate(path, spec).files_ok is None


def test_size_findings(spec, server, tmp_path):
    path = _with_files(spec, tmp_path,
                       (f"{server}/file.csv", "1000"),
                       (f"{server}/file.csv?copy", "999"),
                       (f"{server}/missing.csv", "1000"),
                       (f"{server}/compressed.csv", "1000"),
                       (f"{server}/compressed.csv?copy", "1000"),
                       (f"{server}/file.csv?unit", "a lot"))
    rep = validate(path, spec, files=True)
    assert rep.files_ok is False and not rep.ok
    findings = {(f.severity, f.message, f.json_path)
                for f in rep.findings if f.rule == "file sizes"}
    assert findings == {
        ("violation", "contentSize is 999, the file is 1000 bytes", "$.distribution[1].contentSize"),
        ("violation", "the file isn't there: its server answers 404", "$.distribution[2].contentSize"),
        ("info", "size not checked for 2 files on 127.0.0.1: it is served compressed",
         "$.distribution[3].contentSize"),
        ("info", "size not checked for a file on 127.0.0.1: its contentSize isn't a size",
         "$.distribution[5].contentSize"),
    }


def test_sizes_that_match(spec, server, tmp_path):
    path = _with_files(spec, tmp_path, (f"{server}/file.csv", "1000"),
                       (f"{server}/file.csv?unit", "1 kB"))
    rep = validate(path, spec, files=True)
    assert rep.files_ok is True
    assert not [f for f in rep.findings if f.rule == "file sizes"]


def test_cli_option(spec, server, tmp_path, capsys):
    from fair2_validator.cli import main
    path = _with_files(spec, tmp_path, (f"{server}/file.csv", "999"))
    main(["--no-croissant", "--check-files", str(path)])
    out = capsys.readouterr().out
    assert "Files:   FAILED" in out
    assert "contentSize is 999, the file is 1000 bytes" in out


def test_how_the_date_is_read(server):
    assert fetch(f"{server}/file.csv").modified == dt.datetime(2026, 12, 1, 10, tzinfo=dt.timezone.utc)


def test_date_modified_covers_its_day():
    utc = dt.timezone.utc
    assert modified_until("2026-12-02") == dt.datetime(2026, 12, 2, 23, 59, 59, 999999, tzinfo=utc)
    assert modified_until("2026-12-02T10:00:00Z") == dt.datetime(2026, 12, 2, 10, tzinfo=utc)
    assert modified_until("2026-12-02T10:00:00") == dt.datetime(2026, 12, 2, 10, tzinfo=utc)
    assert modified_until("2026-12-02T10:00:00+02:00") == dt.datetime(2026, 12, 2, 8, tzinfo=utc)
    assert modified_until("December 2026") is None


def test_files_modified_after_the_document(spec, server, tmp_path):
    """A warning, the document still valid: a file uploaded again unchanged is newer too."""
    path = _with_files(spec, tmp_path, (f"{server}/file.csv", "1000"),
                       (f"{server}/late.csv", "1000"))
    rep = validate(path, spec, files=True)
    assert rep.files_ok is True
    [late] = [f for f in rep.findings if f.rule == "file dates"]
    assert late.severity == "warning"
    assert late.message == ("the file was modified on 2026-12-03 09:30 UTC, after the "
                            "document's dateModified (2026-12-02)")
    assert late.json_path == "$.distribution[1]"


def test_a_file_modified_the_same_day_is_not_reported(spec, server, tmp_path):
    path = _with_files(spec, tmp_path, (f"{server}/late.csv", "1000"))
    doc = json.loads(path.read_text())
    doc["dateModified"] = "2026-12-03"
    path.write_text(json.dumps(doc))
    rep = validate(path, spec, files=True)
    assert not [f for f in rep.findings if f.rule == "file dates"]
