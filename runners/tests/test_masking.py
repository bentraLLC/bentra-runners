import io
import json
import logging
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from log_publisher import LogPublisher
import masking
from masking import mask, mask_steps, mask_values
from secrets_client import SecretsClient


class MaskingTests(unittest.TestCase):
    def test_values_skip_short_ones_and_split_multiline(self):
        values = mask_values(["on", "line-one\nline-two"])
        self.assertEqual(values[0], "line-one\nline-two")  # longest first
        self.assertEqual(set(values), {"line-one\nline-two", "line-one", "line-two"})

    def test_mask_text_and_steps(self):
        values = mask_values(["sk-live-123"])
        self.assertEqual(mask("token sk-live-123 ok", values), "token *** ok")
        steps = mask_steps([{"name": "a", "stdout": "sk-live-123", "exit_code": 0}], values)
        self.assertEqual(steps, [{"name": "a", "stdout": "***", "exit_code": 0}])

    def test_secrets_client_records_only_secret_values(self):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"ok": True, "variables": [
            {"key": "api_key", "value": "sk-live-123", "is_secret": True},
            {"key": "region", "value": "us-east-1", "is_secret": False},
        ]}
        client = SecretsClient("https://bentra.test", MagicMock(get=MagicMock(return_value=resp)))
        env = client.fetch_run_secrets("job-1")
        self.assertEqual(env, {"API_KEY": "sk-live-123", "REGION": "us-east-1"})
        self.assertEqual(client.secret_values, ("sk-live-123",))

    def test_log_publisher_masks_lines(self):
        with patch("log_publisher.RunnerSession.post") as post, \
                patch("log_publisher.threading.Thread"):
            post.return_value = MagicMock(status_code=200)
            publisher = LogPublisher("https://bentra.test", "job-1", headers={})
            masking.set_active(["sk-live-123"])
            try:
                publisher.publish_line("Deploy", "stdout", "using sk-live-123")
            finally:
                masking.clear_active()
            item = publisher._queue.get_nowait()
        self.assertEqual(item["line"]["content"], "using ***")


class VectorTests(unittest.TestCase):
    """Shared with Bentra, which keeps the same file: both must mask the same way."""

    def test_vectors(self):
        vectors = json.loads(Path(__file__).with_name("masking_vectors.json").read_text())
        for vector in vectors:
            with self.subTest(vector["name"]):
                values = mask_values(vector["secrets"])
                apply = masking.mask_value if vector["kind"] == "json" else mask
                result = apply(vector["input"], values)
                self.assertEqual(json.dumps(result), json.dumps(vector["expected"]))


class StructureTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(masking.clear_active)

    def test_a_list_or_map_counts_like_its_json(self):
        self.assertIn("hunter2-secret", mask_values([{"password": "hunter2-secret"}]))

    def test_adding_a_value_does_not_look_inside_the_pieces_again(self):
        masking.set_active([json.dumps({"inner": json.dumps({"a": "nested-value"})})])
        before = masking.active()
        masking.add_active([])
        self.assertEqual(masking.active(), before)

    def test_whole_leaves_out_what_a_structure_holds(self):
        masking.set_active(['{"region":"westeurope"}'])
        self.assertIn("westeurope", masking.active())
        self.assertEqual(masking.whole(), ('{"region":"westeurope"}',))

    def test_large_and_odd_secrets_take_little_time(self):
        for secret in ('["' + 'a" ' * 90000, '[' * 250000, '["' + "\\" * 250000,
                       '[' + " " * 250000 + '"x', "[" + '"",' * 80000,
                       "[" + "9" * 250000 + "]"):
            started = time.monotonic()
            mask_values([secret])
            self.assertLess(time.monotonic() - started, 2, secret[:20])


class ConsoleMaskingTests(unittest.TestCase):
    """The runner's own log output (pod logs) never shows the active job's secrets."""

    def setUp(self):
        self.stream = io.StringIO()
        self.handler = logging.StreamHandler(self.stream)
        self.handler.addFilter(masking.MaskingFilter())
        self.handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
        self.log = logging.getLogger("worker-test.child")
        self.log.addHandler(self.handler)
        self.log.propagate = False
        self.log.setLevel(logging.INFO)
        masking.set_active(["sk-live-123"])
        self.addCleanup(masking.clear_active)
        self.addCleanup(self.log.removeHandler, self.handler)

    def test_step_lines_args_and_tracebacks_are_masked(self):
        self.log.info("[Deploy] token is sk-live-123")
        self.log.warning("[Deploy] %s failed", "sk-live-123")
        try:
            raise RuntimeError("bad token sk-live-123")
        except RuntimeError:
            self.log.exception("step crashed")
        output = self.stream.getvalue()
        self.assertNotIn("sk-live-123", output)
        self.assertIn("token is ***", output)
        self.assertIn("RuntimeError: bad token ***", output)

    def test_structured_audit_fields_are_masked_before_json(self):
        from worker import StructuredLogger

        audit = StructuredLogger("worker-test.child")
        audit.audit("step_exception", error='quote " and sk-live-123')
        self.assertNotIn("sk-live-123", self.stream.getvalue())

    def test_nothing_is_masked_between_jobs(self):
        masking.clear_active()
        self.log.info("sk-live-123 is just text now")
        self.assertIn("sk-live-123", self.stream.getvalue())
