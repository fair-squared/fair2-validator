"""Addresses that only resolve inside a private network are rejected."""
import json

import pytest

from fair2_validator.addresses import is_internal_host
from fair2_validator.spec import SpecNotFound, find_spec
from fair2_validator.validate import validate


@pytest.fixture(scope="session")
def spec():
    try:
        return find_spec()
    except SpecNotFound as e:
        pytest.skip(f"fair2-spec not available: {e}")


INTERNAL = "http://storage.data.svc.cluster.local/files/data.csv"


def test_internal_hosts():
    # "app" is also a top-level domain, but a name without a dot is never public
    for host in ("storage.data.svc.cluster.local", "files.internal",
                 "intranet.corp", "myapp.test", "printer.home.arpa", "localhost", "app",
                 "10.0.0.5", "192.168.1.1", "127.0.0.1", "::1"):
        assert is_internal_host(host), host


def test_public_hosts():
    for host in ("example.science", "doi.org", "data.gov.uk", "example.blogspot.com",
                 "DOI.ORG", "doi.org.", "8.8.8.8"):
        assert not is_internal_host(host), host


def test_golden_has_only_public_addresses(spec):
    rep = validate(spec.example_file, spec)
    assert rep.addresses_ok is True, rep.render()


def test_internal_addresses_are_reported(spec, tmp_path):
    """An internal @id and an internal ftp URL written as a string are both found,
    one finding per host, each pointing at its place in the JSON."""
    doc = json.loads(spec.example_file.read_text())
    doc["distribution"][0]["@id"] = INTERNAL
    doc["distribution"][1]["contentUrl"] = "FTP://files.internal/download"
    broken = tmp_path / "fair2.json"
    broken.write_text(json.dumps(doc))

    rep = validate(broken, spec)
    assert rep.addresses_ok is False
    assert not rep.ok
    findings = [f for f in rep.findings if f.rule == "public addresses"]
    assert len(findings) == 2 and all(f.severity == "violation" for f in findings)
    [cluster] = [f for f in findings if "svc.cluster.local" in f.message]
    assert cluster.message.startswith("an address on storage.data.svc.cluster.local")
    assert cluster.locus == INTERNAL
    assert cluster.json_path == "$.distribution[0]"
    [ftp] = [f for f in findings if "files.internal" in f.message]
    assert ftp.locus == "FTP://files.internal/download"
    assert ftp.json_path == "$.distribution[1].contentUrl"


def test_subschema_runs_do_not_check_addresses(spec):
    rep = validate(spec.example_file, spec, ["methodSection"])
    assert rep.addresses_ok is None


def test_addresses_without_a_network_host_are_ignored(spec, tmp_path):
    """A file: IRI has no host, and s3://bucket names a bucket, not a host."""
    doc = json.loads(spec.example_file.read_text())
    doc["distribution"][0]["contentUrl"] = "s3://my-bucket/data.csv"
    doc["distribution"][1]["contentUrl"] = "file:///data/local.csv"
    path = tmp_path / "fair2.json"
    path.write_text(json.dumps(doc))
    assert validate(path, spec).addresses_ok is True


def _with_addresses(spec, tmp_path, *addresses):
    """The spec's example, with the given contentUrls on its first distributions."""
    doc = json.loads(spec.example_file.read_text())
    for distribution, address in zip(doc["distribution"], addresses):
        distribution["contentUrl"] = address
    path = tmp_path / "fair2.json"
    path.write_text(json.dumps(doc))
    return path


def test_internal_domains_are_rejected_with_their_subdomains(spec, tmp_path):
    path = _with_addresses(spec, tmp_path, "https://api.dev.example.cloud/file.csv",
                           "https://example.cloud/file.csv", "https://example.org/file.csv")
    assert validate(path, spec).addresses_ok is True
    rep = validate(path, spec, internal_domains=("Example.Cloud.",))
    assert rep.addresses_ok is False
    hosts = sorted(f.message.split(" on ")[1].split(",")[0]
                   for f in rep.findings if f.rule == "public addresses")
    assert hosts == ["api.dev.example.cloud", "example.cloud"]


def test_a_domain_is_not_a_suffix_of_another_name(spec, tmp_path):
    """example.cloud doesn't cover notexample.cloud."""
    path = _with_addresses(spec, tmp_path, "https://notexample.cloud/file.csv")
    assert validate(path, spec, internal_domains=("example.cloud",)).addresses_ok is True


def test_internal_domain_option_takes_a_list(spec, tmp_path, capsys):
    from fair2_validator.cli import main
    path = _with_addresses(spec, tmp_path, "https://a.example.cloud/file.csv",
                           "https://b.example.dev/file.csv", "https://c.example.net/file.csv")
    main(["--no-croissant", "--internal-domain", "example.cloud,example.dev",
          "--internal-domain", "example.net", str(path)])
    out = capsys.readouterr().out
    assert "Addresses: FAILED" in out
    for host in ("a.example.cloud", "b.example.dev", "c.example.net"):
        assert f"an address on {host}," in out
