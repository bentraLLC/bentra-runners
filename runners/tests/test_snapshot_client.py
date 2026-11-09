import hashlib
import io
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

RUNNERS_DIR = Path(__file__).resolve().parents[1]
if str(RUNNERS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNNERS_DIR))

from snapshot_client import SnapshotClient, SnapshotError, extract  # noqa: E402

API = "https://bentra.example"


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
    (".bento/workflow/workflow.yml", b"steps: []\n", tarfile.REGTYPE, 0o644),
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

    def fetch(self, archive=GOOD, url="/api/v1/runner/runs/job-1/snapshot/archive/",
              sha=None, size=None):
        self.session.get.side_effect = [
            response(json={"url": url}),
            response(body=archive),
        ]
        self.client.fetch("job-1", sha or hashlib.sha256(archive).hexdigest(),
                          len(archive) if size is None else size, self.dest)

    def test_extracts_a_verified_snapshot_keeping_paths_and_exec_bits(self):
        self.fetch()

        self.assertEqual(Path(self.dest, ".bento/workflow/workflow.yml").read_text(), "steps: []\n")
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

    def test_runner_token_never_goes_to_another_host(self):
        sas_url = "https://store.blob.core.windows.net/snap.tar.gz?sig=x"
        with patch("snapshot_client.requests.get", return_value=response(body=GOOD)) as plain:
            self.session.get.side_effect = [response(json={"url": sas_url})]
            self.client.fetch("job-1", hashlib.sha256(GOOD).hexdigest(), len(GOOD), self.dest)

        plain.assert_called_once()
        self.assertEqual(plain.call_args.args[0], sas_url)
        self.assertEqual(self.session.get.call_count, 1)  # only the descriptor went with the token

    def test_refused_descriptor(self):
        self.session.get.side_effect = [response(status=404)]
        with self.assertRaisesRegex(SnapshotError, "HTTP 404"):
            self.client.fetch("job-1", "x", 1, self.dest)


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
