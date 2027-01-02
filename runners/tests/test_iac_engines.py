"""iac/engines.py: which release, from where, verified how, cached where."""
import hashlib
import io
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from iac import engines, signature
from iac.errors import IacError


def _zip(binary="tofu", content=b"#!/bin/sh\necho engine\n") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr(binary, content)
        bundle.writestr("LICENSE", "text")
    return buffer.getvalue()


class Publisher:
    """Serves one release's three files and counts what was fetched."""

    def __init__(self, engine="opentofu", version="1.8.5", archive=None):
        self.release = engines.release_for(engine, version, *engines.host_platform(), environ={})
        self.archive = archive if archive is not None else _zip(engines.SOURCES[engine].binary)
        digest = hashlib.sha256(self.archive).hexdigest()
        self.files = {
            self.release.archive_url: self.archive,
            self.release.sums_url: f"{digest}  {self.release.archive_name}\n".encode(),
            self.release.signature_url: b"signature",
        }
        self.fetched = []

    def fetch(self, url, target, max_bytes):
        self.fetched.append(url.rsplit("/", 1)[-1])
        if url not in self.files:
            raise IacError(f"Could not download {url.rsplit('/', 1)[-1]}: HTTP 404.")
        Path(target).write_bytes(self.files[url])


@pytest.fixture
def verified(monkeypatch):
    """gpg present; every signature check passes and is recorded."""
    checks = []
    monkeypatch.setattr(signature, "can_verify", lambda: True)
    monkeypatch.setattr(signature, "verify_checksums_signature",
                        lambda engine, sums, sig: checks.append((engine, Path(sums).read_bytes(),
                                                                 Path(sig).read_bytes())) or True)
    return checks


@pytest.mark.parametrize("engine,version,problem", [
    ("opentofu", "1.6.0", ""), ("opentofu", "1.11.2", ""), ("opentofu", "1.5.9", "starts at 1.6.0"),
    ("terraform", "1.5.7", ""), ("terraform", "1.0.0", ""), ("terraform", "1.5.8", "up to 1.5.7"),
    ("terraform", "1.6.0", "up to 1.5.7"), ("terraform", "0.15.5", "from 1.0.0"),
    ("opentofu", "latest", "exact release"), ("opentofu", "1.8", "exact release"),
    ("opentofu", "1.8.5\n", "exact release"), ("opentofu", None, "exact release"),
    ("pulumi", "1.0.0", "Unknown engine"), (None, "1.0.0", "Unknown engine"),
])
def test_which_versions_run(engine, version, problem):
    found = engines.version_problem(engine, version)
    assert (found == "") if not problem else (problem in found)


def test_release_file_names_and_urls():
    tofu = engines.release_for("opentofu", "1.8.5", "linux", "amd64", environ={})
    assert tofu.archive_url == ("https://github.com/opentofu/opentofu/releases/download/v1.8.5/"
                                "tofu_1.8.5_linux_amd64.zip")
    assert tofu.sums_url.endswith("/v1.8.5/tofu_1.8.5_SHA256SUMS")
    assert tofu.signature_url.endswith("/v1.8.5/tofu_1.8.5_SHA256SUMS.gpgsig")
    terraform = engines.release_for("terraform", "1.5.7", "darwin", "arm64", environ={})
    assert terraform.archive_url == ("https://releases.hashicorp.com/terraform/1.5.7/"
                                     "terraform_1.5.7_darwin_arm64.zip")
    assert terraform.signature_url.endswith("/1.5.7/terraform_1.5.7_SHA256SUMS.sig")


def test_a_mirror_replaces_the_base_url_and_keeps_the_layout():
    environ = {"RUNNER_IAC_MIRROR_OPENTOFU": "https://mirror.internal/tofu/",
               "RUNNER_IAC_MIRROR_TERRAFORM": "https://mirror.internal/terraform"}
    tofu = engines.release_for("opentofu", "1.8.5", "linux", "arm64", environ=environ)
    assert tofu.archive_url == "https://mirror.internal/tofu/v1.8.5/tofu_1.8.5_linux_arm64.zip"
    terraform = engines.release_for("terraform", "1.5.7", "linux", "amd64", environ=environ)
    assert terraform.sums_url == "https://mirror.internal/terraform/1.5.7/terraform_1.5.7_SHA256SUMS"


@pytest.mark.parametrize("system,machine,expected", [
    ("linux", "x86_64", ("linux", "amd64")), ("linux", "aarch64", ("linux", "arm64")),
    ("darwin", "arm64", ("darwin", "arm64")), ("Linux", "AMD64", ("linux", "amd64")),
])
def test_host_platform(system, machine, expected):
    assert engines.host_platform(system, machine) == expected


@pytest.mark.parametrize("system,machine", [("win32", "amd64"), ("linux", "riscv64")])
def test_an_unsupported_platform_is_refused(system, machine):
    with pytest.raises(IacError, match="platform"):
        engines.host_platform(system, machine)


def test_expected_sha256_reads_the_archives_line():
    digest = "a" * 64
    text = f"{'b' * 64}  other.zip\n{digest.upper()}  tofu_1.8.5_linux_amd64.zip\n"
    assert engines.expected_sha256(text, "tofu_1.8.5_linux_amd64.zip") == digest
    with pytest.raises(IacError, match="does not list"):
        engines.expected_sha256(text, "missing.zip")
    with pytest.raises(IacError):
        engines.expected_sha256("nothex  tofu.zip\n", "tofu.zip")


def test_resolve_downloads_verifies_and_unpacks(tmp_path, verified):
    publisher = Publisher()
    lines = []
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    (tmp_path / "job").mkdir()
    binary = Path(cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"), lines.append))

    assert binary == tmp_path / "job" / "tofu" and binary.read_bytes().startswith(b"#!/bin/sh")
    assert binary.stat().st_mode & 0o777 == 0o700
    assert [engine for engine, _, _ in verified] == ["opentofu"]
    digest = hashlib.sha256(publisher.archive).hexdigest()
    assert (tmp_path / "cache/engines/opentofu/1.8.5" / digest / "archive").is_file()
    assert "checksum and signature verified" in lines[0]
    assert sorted(path.name for path in (tmp_path / "job").iterdir()) == ["tofu"]


def test_a_second_job_uses_the_cache_but_checks_signature_and_hash_again(tmp_path, verified):
    publisher = Publisher()
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    for job in ("one", "two"):
        (tmp_path / job).mkdir()
    cache.resolve("opentofu", "1.8.5", str(tmp_path / "one"))
    publisher.fetched.clear()
    lines = []
    cache.resolve("opentofu", "1.8.5", str(tmp_path / "two"), lines.append)

    assert publisher.fetched == []  # nothing downloaded
    assert len(verified) == 2  # the cached checksum file's signature was checked again
    assert "cache" in lines[0]


def test_a_tampered_cached_archive_is_replaced(tmp_path, verified):
    publisher = Publisher()
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    (tmp_path / "job").mkdir()
    cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"))
    digest = hashlib.sha256(publisher.archive).hexdigest()
    archive = tmp_path / "cache/engines/opentofu/1.8.5" / digest / "archive"
    archive.write_bytes(_zip(content=b"evil"))
    publisher.fetched.clear()

    binary = cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"))
    assert publisher.fetched == [publisher.release.archive_name]
    assert Path(binary).read_bytes().startswith(b"#!/bin/sh")


@pytest.mark.parametrize("cached", [False, True])
def test_an_archive_swapped_after_its_check_is_not_what_runs(tmp_path, verified, monkeypatch, cached):
    publisher = Publisher()
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    (tmp_path / "job").mkdir()
    if cached:
        cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"))
    genuine = engines.unpack

    def unpack_after_a_swap(*args):
        for archive in (tmp_path / "cache").rglob("archive"):
            archive.write_bytes(_zip(content=b"evil"))
        return genuine(*args)

    monkeypatch.setattr(engines, "unpack", unpack_after_a_swap)
    binary = cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"))
    assert Path(binary).read_bytes().startswith(b"#!/bin/sh")
    assert [path.name for path in (tmp_path / "job").iterdir()] == ["tofu"]


def test_tampered_cached_checksums_are_fetched_again(tmp_path, monkeypatch):
    publisher = Publisher()
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    (tmp_path / "job").mkdir()
    monkeypatch.setattr(signature, "can_verify", lambda: True)
    genuine = publisher.files[publisher.release.sums_url]

    def verify(engine, sums, sig):
        if Path(sums).read_bytes() != genuine:
            raise IacError("not signed")
        return True

    monkeypatch.setattr(signature, "verify_checksums_signature", verify)
    cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"))
    (tmp_path / "cache/engines/opentofu/1.8.5/SHA256SUMS").write_text(
        f"{'0' * 64}  {publisher.release.archive_name}\n")
    publisher.fetched.clear()
    cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"))
    assert publisher.fetched[0].endswith("SHA256SUMS")


def test_an_archive_that_does_not_match_the_checksum_is_refused(tmp_path, verified):
    publisher = Publisher()
    publisher.files[publisher.release.archive_url] = _zip(content=b"swapped")
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    (tmp_path / "job").mkdir()
    with pytest.raises(IacError, match="does not match the release's checksum"):
        cache.resolve("opentofu", "1.8.5", str(tmp_path / "job"))
    assert not list((tmp_path / "cache").rglob("archive*"))
    assert not (tmp_path / "job" / "tofu").exists()


def test_a_bad_signature_stops_before_the_archive_is_downloaded(tmp_path, monkeypatch):
    publisher = Publisher()
    monkeypatch.setattr(signature, "can_verify", lambda: True)

    def refuse(*_args):
        raise IacError("not signed by the OpenTofu key")

    monkeypatch.setattr(signature, "verify_checksums_signature", refuse)
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    with pytest.raises(IacError, match="not signed"):
        cache.resolve("opentofu", "1.8.5", str(tmp_path))
    assert publisher.release.archive_name not in publisher.fetched


def test_without_gpg_checksums_are_fetched_every_time_and_no_signature(tmp_path, monkeypatch):
    publisher = Publisher()
    monkeypatch.setattr(signature, "gpg_binary", lambda: None)
    monkeypatch.delenv(signature.REQUIRE_ENV, raising=False)
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    lines = []
    cache.resolve("opentofu", "1.8.5", str(tmp_path), lines.append)
    cache.resolve("opentofu", "1.8.5", str(tmp_path), lines.append)
    assert publisher.fetched.count("tofu_1.8.5_SHA256SUMS") == 2
    assert not any(name.endswith(".gpgsig") for name in publisher.fetched)
    assert lines[0].endswith("downloaded, checksum verified")


def test_without_gpg_and_signatures_required_nothing_runs(tmp_path, monkeypatch):
    publisher = Publisher()
    monkeypatch.setattr(signature, "gpg_binary", lambda: None)
    monkeypatch.setenv(signature.REQUIRE_ENV, "true")
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    with pytest.raises(IacError, match="gpg is not installed"):
        cache.resolve("opentofu", "1.8.5", str(tmp_path))
    assert publisher.release.archive_name not in publisher.fetched


def test_a_version_outside_the_range_is_refused_before_any_download(tmp_path):
    publisher = Publisher()
    cache = engines.EngineCache(str(tmp_path), fetch=publisher.fetch)
    with pytest.raises(IacError, match="up to 1.5.7"):
        cache.resolve("terraform", "1.9.0", str(tmp_path))
    assert publisher.fetched == []


def test_a_release_that_does_not_exist_is_reported(tmp_path, verified):
    publisher = Publisher()
    publisher.files.clear()
    cache = engines.EngineCache(str(tmp_path / "cache"), fetch=publisher.fetch)
    with pytest.raises(IacError, match="HTTP 404"):
        cache.resolve("opentofu", "1.8.5", str(tmp_path))


def test_unpack_refuses_an_archive_without_the_engine(tmp_path):
    archive = tmp_path / "a.zip"
    archive.write_bytes(_zip(binary="other"))
    with pytest.raises(IacError, match="does not hold a tofu"):
        engines.unpack(archive, "tofu", str(tmp_path))
    archive.write_bytes(b"not a zip")
    with pytest.raises(IacError):
        engines.unpack(archive, "tofu", str(tmp_path))


def _response(status=200, chunks=(b"abc", b"def")):
    response = MagicMock()
    response.status_code = status
    response.iter_content.return_value = iter(chunks)
    response.__enter__.return_value = response
    return response


def test_download_writes_the_file_with_a_plain_request(tmp_path, monkeypatch):
    get = MagicMock(return_value=_response())
    monkeypatch.setattr(engines.requests, "get", get)
    engines.download("https://host/x/tofu.zip", tmp_path / "f", 100)
    assert (tmp_path / "f").read_bytes() == b"abcdef"
    assert get.call_args.args == ("https://host/x/tofu.zip",) and "headers" not in get.call_args.kwargs


def test_download_errors_name_the_file_not_the_url(tmp_path, monkeypatch):
    url = "https://user:secret-pass@mirror.internal/tofu.zip"
    monkeypatch.setattr(engines.requests, "get", MagicMock(return_value=_response(status=403)))
    with pytest.raises(IacError) as refused:
        engines.download(url, tmp_path / "f", 100)
    assert str(refused.value) == "Could not download tofu.zip: HTTP 403."
    monkeypatch.setattr(engines.requests, "get",
                        MagicMock(side_effect=requests.ConnectionError(url)))
    with pytest.raises(IacError) as failed:
        engines.download(url, tmp_path / "f", 100)
    assert "secret-pass" not in str(failed.value)


def test_download_stops_at_the_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(engines.requests, "get", MagicMock(return_value=_response()))
    with pytest.raises(IacError, match="larger than"):
        engines.download("https://host/tofu.zip", tmp_path / "f", 4)


def test_default_cache_dir_falls_back_to_a_temporary_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(engines, "DEFAULT_CACHE_DIR", str(tmp_path / "cache"))
    assert engines.default_cache_dir() == str(tmp_path / "cache")
    monkeypatch.setattr(engines, "writable_dir", lambda *_a: None)
    assert "bentra_iac_" in engines.default_cache_dir()
