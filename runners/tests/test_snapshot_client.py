import base64
import hashlib
import io
import os
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

from archive_cache import ArchiveCache  # noqa: E402
from snapshot_client import SnapshotClient, SnapshotError, extract  # noqa: E402

API = "https://bentra.example"
AAD = "org/wf/version.tar.gz"
KEY = bytes(range(32))


def seal(archive, key=KEY, aad=AAD):
    """What Bentra stores: nonce || AES-256-GCM(archive), as snapshots/crypto.py writes it."""
    nonce = os.urandom(12)
    return nonce + AESGCM(key).encrypt(nonce, archive, aad.encode())


def descriptor(url="/api/v1/runner/runs/job-1/snapshot/archive/", key=KEY, aad=AAD):
    return response(json={"url": url, "key": base64.b64encode(key).decode(), "aad": aad})


def make_archive(entries):
    """entries: (name, bytes|None, tar type, mode)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, kind, mode in entries:
            info = tarfile.TarInfo(name)
            info.type, info.mode = kind, mode
            if kind == tarfile.SYMTYPE:
                info.linkname = "/etc/passwd"
            if data is not None:
                info.size = len(data)
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return buf.getvalue()


GOOD = make_archive([
    ("inventory/workflow.yml", b"steps: []\n", tarfile.REGTYPE, 0o644),
    ("scripts/run.sh", b"echo hi\n", tarfile.REGTYPE, 0o755),
])


def response(status=200, body=b"", json=None):
    resp = MagicMock(status_code=status)
    resp.json.return_value = json or {}
    resp.iter_content.return_value = [body[i:i + 7] for i in range(0, len(body), 7)]
    resp.__enter__.return_value = resp
    return resp


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.client = SnapshotClient(API, self.session)
        self.dest = tempfile.mkdtemp()
        self.sealed = seal(GOOD)

    def fetch(self, sealed=None, sha=None, size=None, desc=None):
        sealed = self.sealed if sealed is None else sealed
        self.session.get.side_effect = [desc or descriptor(), response(body=sealed)]
        return self.client.fetch("job-1", sha or hashlib.sha256(sealed).hexdigest(),
                                 len(sealed) if size is None else size, self.dest)

    def test_extracts_a_verified_snapshot_keeping_paths_and_exec_bits(self):
        self.assertFalse(self.fetch())

        self.assertEqual(Path(self.dest, "inventory/workflow.yml").read_text(), "steps: []\n")
        self.assertTrue(os.access(Path(self.dest, "scripts/run.sh"), os.X_OK))
        self.assertEqual(self.session.get.call_args_list[0].args[0],
                         f"{API}/api/v1/runner/runs/job-1/snapshot/")
        # The archive path is joined to Bentra's URL and fetched with the runner session.
        self.assertEqual(self.session.get.call_args_list[1].args[0],
                         f"{API}/api/v1/runner/runs/job-1/snapshot/archive/")

    def test_checksum_mismatch_extracts_nothing(self):
        with self.assertRaisesRegex(SnapshotError, "checksum"):
            self.fetch(sha="0" * 64)
        self.assertEqual(os.listdir(self.dest), [])

    def test_more_bytes_than_announced_is_refused(self):
        with self.assertRaisesRegex(SnapshotError, "larger"):
            self.fetch(size=10)

    def test_wrong_key_or_aad_extracts_nothing(self):
        for desc in (descriptor(key=bytes(32)), descriptor(aad="org/wf/other.tar.gz")):
            with self.subTest(), self.assertRaisesRegex(SnapshotError, "decrypted"):
                self.fetch(desc=desc)
            self.assertEqual(os.listdir(self.dest), [])

    def test_a_descriptor_without_a_key_is_refused(self):
        self.session.get.side_effect = [response(json={"url": "/x/"})]
        with self.assertRaisesRegex(SnapshotError, "no key"):
            self.client.fetch("job-1", "x", 1, self.dest)

    def test_runner_token_never_goes_to_another_host(self):
        sas_url = "https://store.blob.core.windows.net/snap.tar.gz?sig=x"
        with patch("snapshot_client.requests.get",
                   return_value=response(body=self.sealed)) as plain:
            self.session.get.side_effect = [descriptor(url=sas_url)]
            self.client.fetch("job-1", hashlib.sha256(self.sealed).hexdigest(),
                              len(self.sealed), self.dest)

        plain.assert_called_once()
        self.assertEqual(plain.call_args.args[0], sas_url)
        self.assertEqual(self.session.get.call_count, 1)  # only the descriptor went with the token

    def test_refused_descriptor(self):
        self.session.get.side_effect = [response(status=404)]
        with self.assertRaisesRegex(SnapshotError, "HTTP 404"):
            self.client.fetch("job-1", "x", 1, self.dest)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.session = MagicMock()
        self.client = SnapshotClient(API, self.session, ArchiveCache(str(self.root), 1 << 20))
        self.sealed = seal(GOOD)
        self.sha = hashlib.sha256(self.sealed).hexdigest()

    def fetch(self, sealed=None):
        sealed = sealed or self.sealed
        self.session.get.side_effect = [descriptor(), response(body=sealed)]
        dest = tempfile.mkdtemp()
        cached = self.client.fetch("job-1", hashlib.sha256(sealed).hexdigest(), len(sealed), dest)
        self.assertTrue(Path(dest, "scripts/run.sh").exists())
        return cached

    def test_a_repeat_skips_the_download_but_still_asks_for_the_key(self):
        self.assertFalse(self.fetch())
        self.assertTrue(self.fetch())
        self.assertEqual(self.session.get.call_count, 3)  # descriptor, archive, descriptor
        # Cached as stored: encrypted.
        self.assertEqual((self.root / self.sha / "archive").read_bytes(), self.sealed)

    def test_a_corrupt_cached_copy_is_downloaded_again(self):
        self.fetch()
        (self.root / self.sha / "archive").write_bytes(b"corrupt")
        self.assertFalse(self.fetch())

    def test_least_recently_used_archives_are_evicted(self):
        cache = ArchiveCache(str(self.root), 2500)
        for name, age in (("old", 300), ("mid", 200), ("new", 100)):
            path = self.root / name / "archive"
            path.parent.mkdir()
            path.write_bytes(b"x" * 1000)
            os.utime(path, (time.time() - age, time.time() - age))
        cache.evict(keep="new")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["mid", "new"])

    def test_no_cache_directory_still_works(self):
        client = SnapshotClient(API, self.session, ArchiveCache(None, 0))
        self.session.get.side_effect = [descriptor(), response(body=self.sealed)]
        self.assertFalse(client.fetch("job-1", self.sha, len(self.sealed), tempfile.mkdtemp()))


class ExtractTests(unittest.TestCase):
    def test_malformed_archive_is_a_snapshot_error(self):
        with self.assertRaisesRegex(SnapshotError, "could not be extracted"):
            extract(io.BytesIO(b"not a tarball"), tempfile.mkdtemp())

    def extract(self, entries):
        dest = tempfile.mkdtemp()
        extract(io.BytesIO(make_archive(entries)), dest)
        return dest

    def test_refuses_links_and_special_files(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE):
            with self.subTest(kind=kind), self.assertRaisesRegex(SnapshotError, "regular file"):
                self.extract([("link", None, kind, 0o644)])

    def test_refuses_unsafe_paths_before_writing_anything(self):
        for name in ("../escape", "/etc/cron.d/x", "a/../../b", "./a"):
            with self.subTest(name=name):
                dest = tempfile.mkdtemp()
                archive = make_archive([("ok.txt", b"x", tarfile.REGTYPE, 0o644),
                                        (name, b"x", tarfile.REGTYPE, 0o644)])
                with self.assertRaisesRegex(SnapshotError, "unsafe path"):
                    extract(io.BytesIO(archive), dest)
                self.assertEqual(os.listdir(dest), [])


if __name__ == "__main__":
    unittest.main()


def test_empty_cache_size_means_the_default(monkeypatch):
    import importlib

    import snapshot_client

    monkeypatch.setenv("BENTRA_SNAPSHOT_CACHE_BYTES", "")
    try:
        assert importlib.reload(snapshot_client).DEFAULT_CACHE_BYTES == 1 << 30
    finally:
        monkeypatch.delenv("BENTRA_SNAPSHOT_CACHE_BYTES")
        importlib.reload(snapshot_client)


def test_a_refusal_carries_bentras_reason():
    from unittest.mock import MagicMock

    import pytest

    from snapshot_client import SnapshotClient, SnapshotError

    resp = MagicMock(status_code=409)
    resp.json.return_value = {"ok": False, "error": "This version predates snapshot encryption."}
    client = SnapshotClient("https://bentra.test", MagicMock(get=MagicMock(return_value=resp)))
    with pytest.raises(SnapshotError, match="HTTP 409.*predates snapshot encryption"):
        client._descriptor("job-1")
