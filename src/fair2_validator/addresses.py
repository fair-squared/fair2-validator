"""Addresses that only resolve inside a private network.

A published document must not point to them: nobody outside that network can
follow the link, and the name gives away the internal infrastructure. The check
reads the RDF graph, where every IRI is absolute whatever the document's context
and aliases, plus the string values that are URLs (`contentUrl`, `url` and the
like, which the context does not type as IRIs). Only network protocols are read
(http, https, ftp, ftps, sftp): a `file:` IRI has no host, and in `s3://bucket`
the part after `//` names a bucket, not a host.

A host is internal when it is:
- an IP address that is not global (private, loopback, link-local);
- `localhost`, a name without a dot, or a name reserved for private use that the
  Public Suffix List still lists (`home.arpa`, RFC 8375);
- a name whose suffix is not public (`.local`, `.internal`, `.corp`, ...),
  according to the Public Suffix List;
- a name under one of the internal domains the caller gives: a private part of
  a public domain, which only its owner knows about.
"""
from __future__ import annotations

import functools
import ipaddress
from typing import NamedTuple
from urllib.parse import urlsplit

import rdflib
from publicsuffixlist import PublicSuffixList

from .nodepath import NodeIndex
from .report import Finding

# Reserved for private use, though listed as public suffixes
_RESERVED = ("home.arpa",)
# Protocols whose host name is resolved on a network
_NETWORK_SCHEMES = frozenset({"http", "https", "ftp", "ftps", "sftp"})


@functools.cache
def _psl() -> PublicSuffixList:
    return PublicSuffixList()


@functools.cache
def is_internal_host(host: str) -> bool:
    """Whether `host` only resolves inside a private network."""
    host = host.rstrip(".").lower()
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    if host == "localhost" or "." not in host:
        return True
    if any(host == r or host.endswith("." + r) for r in _RESERVED):
        return True
    return _psl().publicsuffix(host, accept_unknown=False) is None


def _under(host: str, domains: tuple[str, ...]) -> bool:
    """Whether `host` is one of `domains` or a subdomain of one."""
    host = host.rstrip(".").lower()
    return any(host == d or host.endswith("." + d) for d in domains)


def _network_address(term) -> tuple[str, str] | None:
    """The term as a network address and its host, or None."""
    if not isinstance(term, (rdflib.URIRef, rdflib.Literal)):
        return None
    value = str(term)
    if "://" not in value:  # most literals: skip parsing them
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:  # e.g. an unclosed IPv6 bracket
        return None
    if parts.scheme.lower() not in _NETWORK_SCHEMES or not host:
        return None
    return value, host


def _local_name(iri: rdflib.term.Node) -> str:
    return str(iri).rsplit("/", 1)[-1].rsplit("#", 1)[-1]


class _Occurrence(NamedTuple):
    """An internal address, and where it is in the JSON ("" when it can't be located)."""
    address: str
    json_path: str


def _first(occurrence: _Occurrence) -> tuple:
    """Located ones first, then by JSON path and address."""
    return (occurrence.json_path == "", occurrence.json_path, occurrence.address)


def check_internal_addresses(data: rdflib.Graph, index: NodeIndex,
                             internal_domains: tuple[str, ...] = ()) -> list[Finding]:
    """One violation per internal host, with how often it appears and where first.

    `internal_domains` are domains to treat as internal too, with their subdomains."""
    internal_domains = tuple(d.strip(".").lower() for d in internal_domains)
    occurrences_by_host: dict[str, set[_Occurrence]] = {}
    # Each subject and object once
    for term in data.all_nodes():
        network_address = _network_address(term)
        if network_address is None:
            continue
        address, host = network_address
        if not (is_internal_host(host) or _under(host, internal_domains)):
            continue
        json_path = index.path_for(address) if isinstance(term, rdflib.URIRef) else ""
        if not json_path:
            # A URL written as a string: where its node gives it
            for s, p in data.subject_predicates(object=term):
                if isinstance(s, rdflib.URIRef):
                    json_path = index.path_for(str(s), _local_name(p))
                    break
        occurrences_by_host.setdefault(host, set()).add(_Occurrence(address, json_path))
    findings = []
    for host, occurrences in sorted(occurrences_by_host.items()):
        addresses = {o.address for o in occurrences}
        first = min(occurrences, key=_first)
        count = f"{len(addresses)} addresses" if len(addresses) > 1 else "an address"
        findings.append(Finding(
            "rule", "violation",
            f"{count} on {host}, a host only reachable inside a private network",
            locus=first.address, json_path=first.json_path, rule="public addresses",
            suggestion="use an @id relative to the document, or a public address "
                       "(e.g. the file's contentUrl)"))
    return findings
