"""The files a document describes, against what their servers send.

Opt-in (`--check-files`): it is the only check that goes on the network. One
HEAD request per file, nothing downloaded.

A file's `contentSize` is compared with the `Content-Length` of its `contentUrl`:
- the request asks for the file as it is (`Accept-Encoding: identity`), so a
  server that compresses on the fly doesn't, and the length is the file's own;
- a response with a `Content-Encoding` all the same is a file stored
  compressed: its length is the compressed one, so it isn't compared.

A size that differs and a file that isn't there (404, 410) are violations.

A file's `Last-Modified` is compared with the Dataset's `dateModified`: a file
changed after it isn't the one the document describes, or the document is out
of date. It is a warning: a file uploaded again unchanged is newer too. A
`dateModified` without a time covers its whole day, and one without a time
zone is read as UTC.

What couldn't be checked (other errors, no length, a size that isn't a number
of bytes) is reported once per host and reason, as information.
"""
from __future__ import annotations

import datetime as dt
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from typing import NamedTuple
from urllib.parse import urlsplit

import rdflib
import requests

from . import __version__
from . import shapes as S
from .nodepath import NodeIndex
from .report import Finding

_CONTENT_URL = rdflib.URIRef(S.expand("schema:contentUrl"))
_CONTENT_SIZE = rdflib.URIRef(S.expand("schema:contentSize"))
_DATE_MODIFIED = rdflib.URIRef(S.expand("schema:dateModified"))
_DATASET = rdflib.URIRef(S.expand("schema:Dataset"))
_HEADERS = {"Accept-Encoding": "identity", "User-Agent": f"fair2-validator/{__version__}"}
_MISSING = {404, 410}
_TIMEOUT = 30
_WORKERS = 8

# "34195", "34195 B", "25 MB", "1.5 GiB"
_SIZE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKMGT]i?B|B|bytes?)?\s*$")
_POWERS = {"k": 1, "K": 1, "M": 2, "G": 3, "T": 4}


def size_matches(declared: str, actual: int) -> bool | None:
    """Whether `actual` bytes is what `declared` says, or None when it isn't a size.

    A size in bytes must be exact. One with a unit is as precise as it is
    written ("25 MB" covers 24.5 to 25.5 MB), and kB, MB... are read as powers
    of 1000 or of 1024, both being common."""
    m = _SIZE.match(declared)
    if not m:
        return None
    number, unit = m.groups()
    if not unit or unit[0] in "Bb":
        return "." not in number and int(number) == actual
    decimals = len(number.split(".")[1]) if "." in number else 0
    bases = (1024,) if "i" in unit else (1000, 1024)
    return any(round(actual / base ** _POWERS[unit[0]], decimals) == float(number)
               for base in bases)


def modified_until(date_modified: str) -> dt.datetime | None:
    """The last moment `date_modified` covers, or None when it isn't a date.

    A date covers its whole day; a date and time without a time zone is UTC."""
    value = date_modified.strip()
    try:
        if "T" not in value and len(value) == 10:
            day = dt.date.fromisoformat(value)
            return dt.datetime.combine(day, dt.time.max, dt.timezone.utc)
        moment = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=dt.timezone.utc)


class _Answer(NamedTuple):
    """What the server says: the file's size and date, or why there is no size."""
    size: int | None = None
    modified: dt.datetime | None = None
    status: int | None = None   # an HTTP error
    reason: str = ""            # why the size is unknown


_local = threading.local()


def _session() -> requests.Session:
    if not hasattr(_local, "session"):
        _local.session = requests.Session()
        _local.session.headers.update(_HEADERS)
    return _local.session


def _last_modified(response: requests.Response) -> dt.datetime | None:
    try:
        return parsedate_to_datetime(response.headers["Last-Modified"])
    except (KeyError, TypeError, ValueError):
        return None


def fetch(url: str) -> _Answer:
    """What the server says of the file at `url`, from a HEAD request."""
    try:
        with _session().head(url, allow_redirects=True, timeout=_TIMEOUT) as response:
            if not response.ok:
                return _Answer(status=response.status_code)
            modified = _last_modified(response)
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                return _Answer(modified=modified, reason="it is served compressed")
            length = response.headers.get("Content-Length", "")
            if not length.isdigit():
                return _Answer(modified=modified, reason="no size given")
            return _Answer(int(length), modified)
    except requests.RequestException as e:
        return _Answer(reason=f"the request failed ({type(e).__name__})")


class _File(NamedTuple):
    url: str
    declared: str
    json_path: str   # of its contentSize
    node_path: str   # of the file itself


def _files(data: rdflib.Graph, index: NodeIndex) -> list[_File]:
    """The files with a size and a web address."""
    files = []
    for node, url in data.subject_objects(_CONTENT_URL):
        declared = data.value(node, _CONTENT_SIZE)
        if declared is None or urlsplit(str(url)).scheme.lower() not in ("http", "https"):
            continue
        located = isinstance(node, rdflib.URIRef)
        files.append(_File(str(url), str(declared),
                           index.path_for(str(node), "contentSize") if located else "",
                           index.path_for(str(node)) if located else ""))
    return sorted(files)


def _date_modified(data: rdflib.Graph) -> tuple[str | None, dt.datetime | None]:
    """The Dataset's dateModified and the last moment it covers. With several (an
    alias such as `dateUpdated` gives a second one), the latest."""
    dataset = data.value(predicate=rdflib.RDF.type, object=_DATASET)
    values = sorted(str(v) for v in data.objects(dataset, _DATE_MODIFIED)) if dataset else []
    dates = [(modified_until(v), v) for v in values]
    dates = [d for d in dates if d[0] is not None]
    if dates:
        until, value = max(dates)
        return value, until
    return (values[0] if values else None), None


def check_files(data: rdflib.Graph, index: NodeIndex) -> list[Finding]:
    files = _files(data, index)
    urls = sorted({f.url for f in files})
    with ThreadPoolExecutor(_WORKERS) as pool:
        answers = dict(zip(urls, pool.map(fetch, urls)))
    date_modified, until = _date_modified(data)

    findings = []
    unchecked: dict[tuple[str, str], list[_File]] = {}

    def not_checked(file: _File, reason: str) -> None:
        unchecked.setdefault((urlsplit(file.url).hostname or "", reason), []).append(file)

    for file in files:
        answer = answers[file.url]
        if answer.status in _MISSING:
            findings.append(Finding(
                "rule", "violation", f"the file isn't there: its server answers {answer.status}",
                locus=file.url, json_path=file.json_path, rule="file sizes",
                suggestion="publish the file at its contentUrl, or correct the address"))
            continue
        if until and answer.modified and answer.modified > until:
            findings.append(Finding(
                "rule", "warning",
                f"the file was modified on {answer.modified:%Y-%m-%d %H:%M} UTC, after the "
                f"document's dateModified ({date_modified})",
                locus=file.url, json_path=file.node_path, rule="file dates",
                suggestion="check that the file is still the one described, then update "
                           "dateModified (and contentSize, sha256)"))
        if answer.size is None:
            not_checked(file, answer.reason or f"its server answers {answer.status}")
            continue
        matches = size_matches(file.declared, answer.size)
        if matches is None:
            not_checked(file, "its contentSize isn't a size")
        elif not matches:
            findings.append(Finding(
                "rule", "violation",
                f"contentSize is {file.declared}, the file is {answer.size} bytes",
                locus=file.url, json_path=file.json_path, rule="file sizes",
                suggestion=f"set contentSize to {answer.size}, or publish the right file"))
    for (host, reason), group in sorted(unchecked.items()):
        first = group[0]
        count = f"{len(group)} files" if len(group) > 1 else "a file"
        findings.append(Finding(
            "rule", "info", f"size not checked for {count} on {host}: {reason}",
            locus=first.url, json_path=first.json_path, rule="file sizes"))
    if files and date_modified and until is None:
        findings.append(Finding(
            "rule", "info", f"file dates not checked: dateModified ({date_modified}) isn't a date",
            rule="file dates"))
    return findings
