"""The exact OpenTofu or Terraform release a Stack pins, downloaded for this host, verified
and cached.

    OpenTofu   1.6.0 and later   github.com/opentofu/opentofu releases
    Terraform  up to 1.5.7       releases.hashicorp.com (its last open-source release)

Trust: the release's SHA256SUMS file must carry the publisher's signature (signature.py),
and the archive must have the sha256 that file lists. Only then is the binary unpacked,
into a directory of the job's own.

Cache: ``<cache>/engines/<engine>/<version>/`` holds SHA256SUMS and its signature, and
``<sha256>/archive`` the release archive. One flock per version. Nothing in the cache is
trusted as found: every use copies a file into the job's own directory and checks that copy
(signature or hash), so a step that writes to the cache, even while another job of the pool
reads it, can't swap that job's engine.

Air-gapped pools: RUNNER_IAC_MIRROR_OPENTOFU / RUNNER_IAC_MIRROR_TERRAFORM replace the
publisher's base URL; the mirror keeps the publisher's file names (docs/infrastructure-steps.md).
"""
import logging
import os
import platform
import re
import shutil
import stat
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests

from archive_cache import ARCHIVE_NAME, copy_hashed, locked, sha256_file, writable_dir
from http_retry import send_with_retry

from . import signature
from .errors import IacError

logger = logging.getLogger(__name__)

OPENTOFU = "opentofu"
TERRAFORM = "terraform"
DEFAULT_CACHE_DIR = os.environ.get("BENTRA_IAC_CACHE", "/workspace/iac")
MAX_ARCHIVE_BYTES = 300 * 1024 * 1024
MAX_BINARY_BYTES = 1024 * 1024 * 1024
MAX_SUMS_BYTES = 1024 * 1024
CONNECT_TIMEOUT, READ_TIMEOUT = 10, 120
SUMS_NAME = "SHA256SUMS"
SIGNATURE_NAME = "SHA256SUMS.sig"

_EXACT = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SYSTEMS = {"linux": "linux", "darwin": "darwin"}
_MACHINES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}


@dataclass(frozen=True)
class Source:
    label: str
    binary: str            # the executable's name, in the archive and on disk
    base_url: str
    version_path: str      # the release's folder under the base URL
    signature_suffix: str  # added to the SHA256SUMS file name
    mirror_env: str
    minimum: tuple
    maximum: tuple | None
    range_problem: str


SOURCES = {
    OPENTOFU: Source(
        "OpenTofu", "tofu", "https://github.com/opentofu/opentofu/releases/download",
        "v{version}", ".gpgsig", "RUNNER_IAC_MIRROR_OPENTOFU", (1, 6, 0), None,
        "OpenTofu starts at 1.6.0."),
    TERRAFORM: Source(
        "Terraform", "terraform", "https://releases.hashicorp.com/terraform",
        "{version}", ".sig", "RUNNER_IAC_MIRROR_TERRAFORM", (1, 0, 0), (1, 5, 7),
        "Terraform is supported from 1.0.0 up to 1.5.7 (later releases are not open "
        "source). Use OpenTofu for newer versions."),
}


@dataclass(frozen=True)
class Release:
    engine: str
    version: str
    archive_name: str
    archive_url: str
    sums_url: str
    signature_url: str


def version_problem(engine, version) -> str:
    """"" when this runner may run ``engine`` at ``version``, else why not."""
    source = SOURCES.get(engine)
    if source is None:
        return f"Unknown engine '{engine}': a Stack runs opentofu or terraform."
    match = _EXACT.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        return f"The {source.label} version must be an exact release such as 1.8.5."
    release = tuple(int(part) for part in match.groups())
    below = release < source.minimum
    above = source.maximum is not None and release > source.maximum
    return source.range_problem if below or above else ""


def host_platform(system: str | None = None, machine: str | None = None) -> tuple[str, str]:
    """(os, architecture) as the publishers name them."""
    system = (system or sys.platform).lower()
    machine = (machine or platform.machine()).lower()
    os_name = next((name for prefix, name in _SYSTEMS.items() if system.startswith(prefix)),
                   None)
    arch = _MACHINES.get(machine)
    if os_name is None or arch is None:
        raise IacError(f"No engine release for this runner's platform ({system}/{machine}).")
    return os_name, arch


def release_for(engine: str, version: str, os_name: str, arch: str,
                environ=os.environ) -> Release:
    source = SOURCES[engine]
    base = (environ.get(source.mirror_env) or source.base_url).rstrip("/")
    folder = f"{base}/{source.version_path.format(version=version)}"
    stem = f"{source.binary}_{version}"
    sums = f"{stem}_SHA256SUMS"
    archive = f"{stem}_{os_name}_{arch}.zip"
    return Release(engine, version, archive, f"{folder}/{archive}", f"{folder}/{sums}",
                   f"{folder}/{sums}{source.signature_suffix}")


def expected_sha256(sums_text: str, archive_name: str) -> str:
    """The archive's digest in a SHA256SUMS file (``<hex>  <file name>`` lines)."""
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == archive_name:
            digest = parts[0].lower()
            if _SHA256.fullmatch(digest):
                return digest
    raise IacError(f"The release's checksum file does not list {archive_name}.")


def download(url: str, target: Path, max_bytes: int) -> None:
    """``url`` into ``target``. Its own plain session: a publisher or mirror never sees a
    Bentra credential. Messages name the file, never the URL (a mirror URL may hold one)."""
    name = url.rsplit("/", 1)[-1]
    try:
        response = send_with_retry(lambda: requests.get(
            url, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT)))
    except requests.RequestException as exc:
        raise IacError(f"Could not download {name}: {type(exc).__name__}.") from exc
    with response:
        if response.status_code != 200:
            raise IacError(f"Could not download {name}: HTTP {response.status_code}.")
        written = 0
        try:
            with open(target, "wb") as handle:
                for chunk in response.iter_content(1 << 16):
                    written += len(chunk)
                    if written > max_bytes:
                        raise IacError(f"{name} is larger than {max_bytes} bytes.")
                    handle.write(chunk)
        except requests.RequestException as exc:
            raise IacError(f"Could not download {name}: {type(exc).__name__}.") from exc


def default_cache_dir() -> str:
    """The configured cache when it is writable, else a per-process temporary directory."""
    found = writable_dir(DEFAULT_CACHE_DIR, "Engine")
    return found or tempfile.mkdtemp(prefix="bentra_iac_")


class EngineCache:
    """Resolves engines for jobs. ``fetch(url, target, max_bytes)`` downloads one file."""

    def __init__(self, root: str, fetch: Callable[[str, Path, int], None] = download):
        self._root = Path(root) / "engines"
        self._fetch = fetch

    def resolve(self, engine: str, version: str, destination: str,
                log: Callable[[str], None] = logger.info) -> str:
        """The path of a verified ``engine`` ``version`` executable, unpacked into
        ``destination`` (a directory only this job uses). Raises IacError."""
        problem = version_problem(engine, version)
        if problem:
            raise IacError(problem)
        source = SOURCES[engine]
        release = release_for(engine, version, *host_platform())
        folder = self._root / engine / version
        try:
            with locked(folder), tempfile.TemporaryDirectory(dir=destination) as private:
                digest = self._trusted_digest(release, folder, Path(private))
                archive = self._archive(release, folder, digest, Path(private), log)
                return unpack(archive, source.binary, destination)
        except OSError as exc:
            raise IacError(f"Could not prepare {source.label} {version}: {exc}") from exc

    def _trusted_digest(self, release: Release, folder: Path, private: Path) -> str:
        """The archive's sha256 from a SHA256SUMS file whose signature was just checked. The
        cached copy counts only with a valid signature; without gpg it is fetched again."""
        sums, sig = folder / SUMS_NAME, folder / SIGNATURE_NAME
        if signature.can_verify() and sums.is_file() and sig.is_file():
            try:
                return _checked_digest(release, sums, sig, private)
            except IacError:
                logger.warning("Cached %s checksums for %s did not verify; fetching again",
                               release.engine, release.version)
        self._replace(release.sums_url, sums, MAX_SUMS_BYTES)
        if signature.can_verify() or signature.signature_required():
            self._replace(release.signature_url, sig, MAX_SUMS_BYTES)
        return _checked_digest(release, sums, sig, private)

    def _archive(self, release: Release, folder: Path, digest: str, private: Path,
                 log) -> Path:
        """The job's own copy of the release archive, with the hash ``digest``."""
        label = f"{SOURCES[release.engine].label} {release.version}"
        cached, copy = folder / digest / ARCHIVE_NAME, private / ARCHIVE_NAME
        if cached.is_file() and copy_hashed(cached, copy) == digest:
            os.utime(cached)
            log(f"{label}: verified copy from the runner's cache")
            return copy
        cached.parent.mkdir(parents=True, exist_ok=True)
        self._replace(release.archive_url, cached, MAX_ARCHIVE_BYTES, digest)
        if copy_hashed(cached, copy) != digest:
            raise IacError(f"The cached release of {label} changed while it was read.")
        log(f"{label}: downloaded, checksum and signature verified"
            if signature.can_verify() else f"{label}: downloaded, checksum verified")
        return copy

    def _replace(self, url: str, target: Path, max_bytes: int, digest: str = "") -> None:
        """Download to a partial file, check it, then move it into place."""
        partial = target.with_name(target.name + ".partial")
        try:
            self._fetch(url, partial, max_bytes)
            if digest and sha256_file(partial) != digest:
                raise IacError(
                    f"{url.rsplit('/', 1)[-1]} does not match the release's checksum.")
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)


def _checked_digest(release: Release, sums: Path, sig: Path, private: Path) -> str:
    """The sha256 a signed SHA256SUMS lists, read from the copy whose signature was checked."""
    own_sums, own_sig = private / SUMS_NAME, private / SIGNATURE_NAME
    shutil.copyfile(sums, own_sums)
    if sig.is_file():
        shutil.copyfile(sig, own_sig)
    signature.verify_checksums_signature(release.engine, own_sums, own_sig)
    return expected_sha256(_read_text(own_sums), release.archive_name)


def unpack(archive: Path, binary: str, destination: str) -> str:
    """Extract only the engine executable from the release archive."""
    target = Path(destination) / binary
    try:
        with zipfile.ZipFile(archive) as bundle:
            info = bundle.getinfo(binary)
            if info.file_size > MAX_BINARY_BYTES:
                raise IacError(f"The {binary} executable in the release archive is too large.")
            with bundle.open(info) as source, open(target, "wb") as handle:
                for chunk in iter(lambda: source.read(1 << 20), b""):
                    handle.write(chunk)
    except (KeyError, zipfile.BadZipFile) as exc:
        raise IacError(f"The release archive does not hold a {binary} executable.") from exc
    os.chmod(target, stat.S_IRWXU)
    return str(target)


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")

