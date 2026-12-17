from hashlib import sha256
import json

import pytest
import requests

from src.address_list_rsc import release_guard as guard
from src.common.http import DataValidationError, fetch_cidrs


def script(name, addresses, version=4, *, header_family=True):
    context = "/ip" if version == 4 else "/ipv6"
    context += " firewall address-list"
    family = f" ipv{version}" if header_family else ""
    return (
        f'/log info "Loading {name}{family} address list"\n'
        f"{context} remove [{context} find list={name}]\n"
        f"{context}\n"
        + "".join(f":do {{ add address={addr} list={name} }} on-error={{}}\n"
                  for addr in addresses)
    )


@pytest.fixture
def outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "EXPECTED", {"sample.rsc": {"my_list": 4}})
    before, after = tmp_path / "last-good", tmp_path / "candidate"
    before.mkdir()
    after.mkdir()
    (before / "sample.rsc").write_text(script("my_list", ["192.0.2.0/24"]))
    return before, after


def test_merge_overlap_and_duplicates_not_counted_as_changes(outputs):
    before, after = outputs
    (after / "sample.rsc").write_text(script("my_list", [
        "192.0.2.0/25", "192.0.2.128/25", "192.0.2.128/26", "192.0.2.0/25"
    ]))
    report = guard.compare(before, after)
    assert report["problems"] == []
    assert report["lists"] == [dict(file="sample.rsc", name="my_list", before_rows=1,
                                  after_rows=4, before_coverage=256, after_coverage=256,
                                  lost=0, added=0)]


@pytest.mark.parametrize(("addresses", "message"), [
    ([], "missing or empty"),
    (["300.0.0.1/32"], "malformed IPv4"),
    (["192.0.2.1/24"], "malformed IPv4"),
    (["2001:db8::/32"], "malformed IPv4"),
    (["192.0.2.128-192.0.2.0"], "malformed IPv4"),
    (["192.0.2.0/25", "192.0.2.0/25"], "lost over"),
    (["192.0.3.0/24"], "lost over"),  # unchanged counts and total coverage
    (["192.0.2.0/23"], "added over"),
])
def test_reject_bad_candidate_and_preserve_baseline(outputs, addresses, message):
    before, after = outputs
    initial = (before / "sample.rsc").read_bytes()
    (after / "sample.rsc").write_text(script("my_list", addresses))
    assert any(message in text for text in guard.compare(before, after)["problems"])
    assert (before / "sample.rsc").read_bytes() == initial


def test_reject_missing_file_and_unexpected_publishable_file(outputs):
    before, after = outputs
    (after / "unexpected.rsc").touch()
    problems = guard.compare(before, after)["problems"]
    assert any("candidate sample.rsc:" in text for text in problems)
    assert "candidate: unexpected files: unexpected.rsc" in problems


def test_reject_nested_command_as_comment(outputs):
    before, after = outputs
    (after / "sample.rsc").write_text(
        script("my_list", ["192.0.2.0/24"]).replace(
            "list=my_list }", 'list=my_list comment="$unexpected" }'
        )
    )
    assert any("unexpected address-list command" in text
               for text in guard.compare(before, after)["problems"])


def test_ipv6_128bit_coverage_and_legacy_cloudflare_header(tmp_path):
    file = tmp_path / "cloudflare.rsc"
    file.write_text(script("cloudflare_ipv6", ["2001:db8::/32", "2001:db8::/64"], 6,
                           header_family=False))
    stats = guard.inspect_file(file, {"cloudflare_ipv6": 6})["cloudflare_ipv6"]
    assert stats.coverage == 2 ** 96
    assert stats.rows == 2


def response(url, status, body, headers=()):
    res = requests.Response()
    res.url = url
    res.status_code = status
    res._content = body
    res._content_consumed = True
    res.headers.update(headers)
    return res


@pytest.mark.parametrize(("status", "body", "headers"), [
    (503, b"192.0.2.0/24", ()),
    (206, b"192.0.2.0/24", ()),
    (200, b"192.0.2.0/24", (("Content-Range", "bytes 0-11/100"),)),
    (200, b"192.0.2.0/24", (("Content-Length", "100"),)),
    (200, b"  \r\n", ()),
    (200, b"192.0.2.0/24\n<!doctype html>", ()),
    (200, b"192.0.2.0/24\n2001:db8::/32", ()),
    (200, b"192.0.2.0/24\n\xff", ()),
])
def test_http_rejects_partial_empty_or_malformed_response(monkeypatch, status, body, headers):
    monkeypatch.setattr(
        requests.Session, "get",
        lambda _, url, **kwargs: response(url, status, body, headers),
    )
    with pytest.raises(DataValidationError):
        fetch_cidrs(requests.Session(), "https://example.test/prefixes", 4)


def test_successful_source_records_exact_checksum_and_no_secret_query(tmp_path, monkeypatch):
    path = tmp_path / "sources.jsonl"
    body = b"192.0.2.0/24\r\n"
    monkeypatch.setenv("ROUTEROS_SOURCE_MANIFEST", str(path))
    monkeypatch.setattr(
        requests.Session, "get",
        lambda _, url, **kwargs: response(url, 200, body),
    )
    assert fetch_cidrs(requests.Session(), "https://example.test/prefixes?private=1", 4) == ["192.0.2.0/24"]
    assert json.loads(path.read_text()) == dict(
        source="example.test/prefixes", sha256=sha256(body).hexdigest(), size=len(body)
    )


def test_summary_includes_baseline_and_does_not_claim_publish(monkeypatch, outputs):
    before, after = outputs
    (after / "sample.rsc").write_text(script("my_list", []))
    monkeypatch.setenv("GITHUB_REPOSITORY", "test/repo")
    sha = "f" * 40
    body = guard.summary(guard.compare(before, after), sha, "success", "failure", "skipped", [])
    assert f"https://github.com/test/repo/tree/{sha}/output" in body
    assert "本次没有发布产物" in body
    assert "my_list" in body


def test_full_build_with_snapshot_fixtures(monkeypatch, tmp_path):
    """Generate the whole candidate from pinned upstream-like responses."""
    from ipaddress import IPv4Address
    from pathlib import Path
    import re

    from src.address_list_rsc import build_all, china, cloudflare, isp, ispv6, regions

    baseline = Path(__file__).resolve().parents[1] / "output"
    candidate = tmp_path / "candidate"
    qqwry = tmp_path / "qqwry.dat"
    manifest = tmp_path / "sources.jsonl"
    monkeypatch.setenv("ROUTEROS_QQWRY_PATH", str(qqwry))
    monkeypatch.setenv("ROUTEROS_SOURCE_MANIFEST", str(manifest))
    for module in (china, cloudflare, isp, ispv6, regions):
        setting = module.get_setting
        monkeypatch.setattr(module, "get_setting", lambda group, key, default=None, setting=setting:
                            str(candidate) if (group, key) == ("paths", "output_dir")
                            else setting(group, key, default))

    urls = {}
    for path, module in (("isp.rsc", isp), ("ispv6.rsc", ispv6), ("china.rsc", china),
                         ("cloudflare.rsc", cloudflare)):
        captured = {}
        for address, name in re.findall(r"add address=(\S+) list=(\w+)", (baseline / path).read_text()):
            captured.setdefault(name, []).append(address)
        for name, url in module.RULE_DICT.items():
            urls[url] = ("\n".join(captured[name]) + "\n").encode()

    pools = {}
    for name, slug, _ in regions.PROVINCES:
        records = []
        for address, comment in re.findall(
            r'add address=(\S+) list=\w+ comment="([^"]+)"',
            (baseline / "regions" / f"region_{slug}.rsc").read_text(),
        ):
            first, _, last = address.partition("-")
            city, carrier = comment.removeprefix(name + " ").rsplit(" ", 1)
            records.append([int(IPv4Address(first)), int(IPv4Address(last or first)), city, carrier])
        pools[name] = records
    monkeypatch.setattr(regions, "parse_all_provincial_records", lambda _: pools)

    def fake_get(_, url, **kw):
        if kw.get("stream"):
            blob = b"synthetic fixture " * (70 * 1024)
            res = response("https://release-assets.githubusercontent.com/asset?secret=dontlog", 200, blob)
            hop = response(url, 302, b"", [
                ("Location", "https://github.com/metowolf/qqwry.dat/releases/download/20261209/qqwry.dat")
            ])
            res.history = [hop]
            return res
        return response(url, 200, urls[url])

    monkeypatch.setattr(requests.Session, "get", fake_get)
    build_all.main()
    report = guard.compare(baseline, candidate)
    assert report["problems"] == []
    assert len(report["lists"]) == 53
    assert all(row["lost"] == row["added"] == 0 for row in report["lists"])
    sources = [json.loads(line) for line in manifest.read_text().splitlines()]
    assert len(sources) == 19
    assert sources[-1]["version"] == "20261209"
    assert "secret" not in manifest.read_text()

    # A non-core source fails: the full builder exits nonzero and cannot publish.
    urls = dict(urls, **{ispv6.RULE_DICT["othernet_ipv6"]: b""})
    with pytest.raises(SystemExit) as error:
        build_all.main()
    assert error.value.code == 1
    assert (baseline / "ispv6.rsc").is_file()
