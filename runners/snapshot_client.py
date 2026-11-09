"""Download a repository workflow's snapshot, check it, and extract it into the workspace.

Bentra publishes each version of a repository workflow as a .tar.gz snapshot. The job
payload carries the snapshot's sha256 and size; Bentra hands out a short-lived download URL
for the attempt this runner holds. The archive is verified before anything is extracted.
"""
import hashlib
import posixpath
import tarfile
import tempfile
from urllib.parse import urljoin, urlsplit

import requests

from http_retry import send_with_retry


class SnapshotError(RuntimeError):
    pass


class SnapshotClient:
    def __init__(self, api_url: str, session: requests.Session):
        self._api_url = api_url.rstrip("/")
        self._session = session

    def fetch(self, job_id: str, sha256: str, size: int, dest_dir: str) -> None:
        url = self._download_url(job_id)
        with tempfile.TemporaryFile() as archive:
            self._download(url, archive, size, sha256)
            archive.seek(0)
            extract(archive, dest_dir)

    def _download_url(self, job_id: str) -> str:
        try:
            resp = send_with_retry(lambda: self._session.get(
                f"{self._api_url}/api/v1/runner/runs/{job_id}/snapshot/", timeout=15,
            ))
        except requests.RequestException as e:
            raise SnapshotError(f"Bentra could not be reached: {e.__class__.__name__}")
        if resp.status_code != 200:
            raise SnapshotError(f"Bentra refused the snapshot request (HTTP {resp.status_code})")
        url = resp.json().get("url")
        if not isinstance(url, str) or not url:
            raise SnapshotError("Bentra returned no usable snapshot URL")
        # A path is on Bentra itself (filesystem store); a full URL is the storage service.
        url = urljoin(self._api_url + "/", url)
        if urlsplit(url).scheme not in ("https", "http"):
            raise SnapshotError("Bentra returned no usable snapshot URL")
        return url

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


def extract(archive, dest_dir: str) -> None:
    """Extract regular files and folders only; any link, special file or path that could land
    outside ``dest_dir`` rejects the whole archive before anything is written."""
    try:
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            members = tar.getmembers()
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
