"""Download a repository workflow's snapshot, check it, decrypt it and extract it into the
workspace.

Bentra publishes each version of a repository workflow as an encrypted .tar.gz snapshot
(AES-256-GCM, one key per version). The job payload carries the stored file's sha256 and size;
for the attempt this runner holds, Bentra hands out a short-lived download URL and the key.
Verified archives are cached encrypted (archive_cache.py), so a repeat of the same version
skips the download but still needs the key from Bentra.
"""
import base64
import binascii
import hashlib
import io
import os
import posixpath
import tarfile
from urllib.parse import urljoin, urlsplit

import requests
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from archive_cache import ArchiveCache, writable_dir
from http_retry import send_with_retry

NONCE_BYTES = 12
DEFAULT_CACHE_DIR = os.environ.get("BENTRA_SNAPSHOT_CACHE", "/workspace/snapshots")
# Empty means unset: a chart upgraded with --reuse-values from before 0.14 renders "".
DEFAULT_CACHE_BYTES = int(os.environ.get("BENTRA_SNAPSHOT_CACHE_BYTES") or 1 << 30)
# What one archive may unpack to. Bentra builds snapshots and module packages under its own
# caps; these stop a crafted or corrupted archive from filling the runner's disk.
MAX_EXTRACT_BYTES = int(os.environ.get("BENTRA_MAX_EXTRACT_BYTES") or 4 << 30)
MAX_EXTRACT_ENTRIES = int(os.environ.get("BENTRA_MAX_EXTRACT_ENTRIES") or 200_000)


class SnapshotError(RuntimeError):
    pass


def _server_reason(resp) -> str:
    """Bentra's own explanation, when it gave one (e.g. a version that predates encryption)."""
    try:
        error = resp.json().get("error")
    except (ValueError, AttributeError):
        return ""
    return f": {str(error)[:300]}" if error else ""


class SnapshotClient:
    def __init__(self, api_url: str, session: requests.Session, cache: ArchiveCache | None = None):
        self._api_url = api_url.rstrip("/")
        self._session = session
        self._cache = cache or ArchiveCache(None, 0)

    def fetch(self, job_id: str, sha256: str, size: int, dest_dir: str) -> bool:
        """Returns whether the archive came from the cache."""
        url, key, aad = self._descriptor(job_id)

        def download(path):
            with open(path, "wb") as out:
                self._download(url, out, size, sha256)

        sealed, cached = self._cache.read(sha256, download)
        extract(io.BytesIO(decrypt(key, sealed, aad)), dest_dir)
        return cached

    def _descriptor(self, job_id: str) -> tuple[str, bytes, str]:
        try:
            resp = send_with_retry(lambda: self._session.get(
                f"{self._api_url}/api/v1/runner/runs/{job_id}/snapshot/", timeout=15,
            ))
        except requests.RequestException as e:
            raise SnapshotError(f"Bentra could not be reached: {e.__class__.__name__}")
        if resp.status_code != 200:
            raise SnapshotError(
                f"Bentra refused the snapshot request (HTTP {resp.status_code})"
                + _server_reason(resp)
            )
        body = resp.json()
        url, key, aad = body.get("url"), body.get("key"), body.get("aad")
        if not isinstance(url, str) or not url:
            raise SnapshotError("Bentra returned no usable snapshot URL")
        # A path is on Bentra itself (download through Bentra); a full URL is the storage
        # service.
        url = urljoin(self._api_url + "/", url)
        if urlsplit(url).scheme not in ("https", "http"):
            raise SnapshotError("Bentra returned no usable snapshot URL")
        if not isinstance(key, str) or not isinstance(aad, str) or not aad:
            raise SnapshotError("Bentra returned no key for the snapshot")
        try:
            return url, base64.b64decode(key, validate=True), aad
        except (binascii.Error, ValueError):
            raise SnapshotError("Bentra returned no key for the snapshot")

    def _download(self, url: str, dest, size: int, sha256: str) -> None:
        # The runner token only ever goes to Bentra; any other host (a storage SAS URL) gets a
        # plain request.
        getter = self._session.get if self._same_origin(url) else requests.get
        digest, written = hashlib.sha256(), 0
        try:
            with send_with_retry(lambda: getter(url, stream=True, timeout=60)) as resp:
                if resp.status_code != 200:
                    raise SnapshotError(f"Snapshot download failed (HTTP {resp.status_code})")
                for chunk in resp.iter_content(chunk_size=1 << 16):
                    written += len(chunk)
                    if written > size:
                        raise SnapshotError("The snapshot is larger than Bentra said it would be")
                    digest.update(chunk)
                    dest.write(chunk)
        except requests.RequestException as e:
            raise SnapshotError(f"Snapshot download failed: {e.__class__.__name__}")
        if written != size or digest.hexdigest() != sha256:
            raise SnapshotError("The snapshot failed its checksum; nothing was extracted")

    def _same_origin(self, url: str) -> bool:
        ours, theirs = urlsplit(self._api_url), urlsplit(url)
        return (ours.scheme, ours.netloc) == (theirs.scheme, theirs.netloc)


def decrypt(key: bytes, sealed: bytes, aad: str) -> bytes:
    if len(sealed) <= NONCE_BYTES:
        raise SnapshotError("The snapshot is truncated")
    try:
        return AESGCM(key).decrypt(sealed[:NONCE_BYTES], sealed[NONCE_BYTES:], aad.encode())
    except (InvalidTag, ValueError):
        raise SnapshotError("The snapshot couldn't be decrypted; nothing was extracted")


def default_cache() -> ArchiveCache:
    return ArchiveCache(writable_dir(DEFAULT_CACHE_DIR, "Snapshot"), DEFAULT_CACHE_BYTES)


def extract(archive, dest_dir: str) -> None:
    """Extract regular files and folders only; any link, special file or path that could land
    outside ``dest_dir`` rejects the whole archive before anything is written."""
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            members, total = [], 0
            for member in tar:  # headers only, one at a time: stop at the first excess
                members.append(member)
                total += max(member.size, 0)
                if len(members) > MAX_EXTRACT_ENTRIES:
                    raise SnapshotError(
                        f"The archive holds more than {MAX_EXTRACT_ENTRIES} entries")
                if total > MAX_EXTRACT_BYTES:
                    raise SnapshotError(
                        f"The archive unpacks to more than {MAX_EXTRACT_BYTES} bytes")
            for member in members:
                if not (member.isreg() or member.isdir()):
                    raise SnapshotError(f"Snapshot entry {member.name!r} is not a regular file")
                if not _plain_relative(member.name):
                    raise SnapshotError(f"Snapshot entry {member.name!r} has an unsafe path")
            tar.extractall(dest_dir, members=members, filter="data")
    except (tarfile.TarError, OSError, EOFError) as e:
        raise SnapshotError(f"The snapshot could not be extracted: {e}")


def _plain_relative(name: str) -> bool:
    path = name.rstrip("/")
    return bool(path) and "\\" not in path and not path.startswith("/") and all(
        part not in ("", ".", "..") for part in path.split("/")
    ) and posixpath.normpath(path) == path
