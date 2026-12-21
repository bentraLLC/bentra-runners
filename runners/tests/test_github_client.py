"""GitHubClient: dispatch retry policy, run polling errors, token refresh."""
import unittest
from unittest.mock import MagicMock

import requests
from urllib3.exceptions import NewConnectionError

import masking
from github_client import AmbiguousDispatch, GitHubClient, GitHubError, TokenProvider, TransientError


def _resp(status, json_body=None, headers=None):
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = json_body if json_body is not None else {}
    resp.text = str(json_body or "")
    resp.headers = headers or {}
    return resp


def _connection_refused():
    reason = NewConnectionError(None, "Connection refused")
    return requests.exceptions.ConnectionError(MagicMock(reason=reason))


class ClientTestCase(unittest.TestCase):
    def setUp(self):
        self.fetch = MagicMock(side_effect=["ghs_one", "ghs_two", "ghs_three"])
        self.session = MagicMock()
        self.sleeps = []
        self.client = GitHubClient(TokenProvider(self.fetch), session=self.session, sleep=self.sleeps.append)

    def tearDown(self):
        masking.clear_active()

    def dispatch(self):
        return self.client.dispatch("acme/platform", "deploy.yml", "main", {"environment": "prod"})


class DispatchTests(ClientTestCase):
    def test_returns_run_details(self):
        self.session.request.return_value = _resp(200, {"workflow_run_id": 42, "html_url": "https://github.com/x/42"})
        run = self.dispatch()
        self.assertEqual((run.run_id, run.html_url), (42, "https://github.com/x/42"))
        method, url = self.session.request.call_args.args
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/repos/acme/platform/actions/workflows/deploy.yml/dispatches"))
        body = self.session.request.call_args.kwargs["json"]
        self.assertEqual(body, {"ref": "main", "inputs": {"environment": "prod"}, "return_run_details": True})
        self.assertEqual(self.session.request.call_args.kwargs["headers"]["Authorization"], "Bearer ghs_one")
        self.assertIn("ghs_one", masking.active())

    def test_204_means_no_run_details(self):
        self.session.request.return_value = _resp(204)
        self.assertIsNone(self.dispatch().run_id)

    def test_read_timeout_is_ambiguous_and_not_retried(self):
        self.session.request.side_effect = requests.exceptions.ReadTimeout("read timed out")
        with self.assertRaises(AmbiguousDispatch):
            self.dispatch()
        self.assertEqual(self.session.request.call_count, 1)

    def test_server_error_is_ambiguous_and_not_retried(self):
        self.session.request.return_value = _resp(502)
        with self.assertRaises(AmbiguousDispatch):
            self.dispatch()
        self.assertEqual(self.session.request.call_count, 1)

    def test_connection_refused_is_retried(self):
        self.session.request.side_effect = [_connection_refused(), _resp(200, {"workflow_run_id": 7})]
        self.assertEqual(self.dispatch().run_id, 7)
        self.assertEqual(self.session.request.call_count, 2)

    def test_connect_timeout_gives_up_after_retries(self):
        self.session.request.side_effect = requests.exceptions.ConnectTimeout("connect timed out")
        with self.assertRaises(GitHubError):
            self.dispatch()
        self.assertEqual(self.session.request.call_count, 3)

    def test_rate_limit_waits_then_retries(self):
        self.session.request.side_effect = [
            _resp(429, {"message": "API rate limit exceeded"}, {"retry-after": "12"}),
            _resp(200, {"workflow_run_id": 9}),
        ]
        self.assertEqual(self.dispatch().run_id, 9)
        self.assertEqual(self.sleeps, [12.0])

    def test_401_refreshes_token_once(self):
        self.session.request.side_effect = [_resp(401, {"message": "Bad credentials"}), _resp(200, {"workflow_run_id": 3})]
        self.assertEqual(self.dispatch().run_id, 3)
        self.assertEqual(self.fetch.call_count, 2)

    def test_forbidden_explains_permission(self):
        self.session.request.return_value = _resp(403, {"message": "Resource not accessible by integration"})
        with self.assertRaisesRegex(GitHubError, "Actions: write"):
            self.dispatch()

    def test_errors_name_the_credentials_used(self):
        self.session.request.return_value = _resp(401, {"message": "Bad credentials"})
        token = GitHubClient(TokenProvider(lambda: "ghp_x"), session=self.session, auth="token")
        with self.assertRaisesRegex(GitHubError, "^GITHUB_TOKEN was rejected: expired or invalid$"):
            token.dispatch("acme/platform", "deploy.yml", "main", {})
        self.session.request.return_value = _resp(403, {"message": "Resource not accessible"})
        with self.assertRaisesRegex(GitHubError, "^GITHUB_TOKEN can't dispatch to acme/platform "
                                                 r"\(needs Actions: write on acme/platform\)"):
            token.dispatch("acme/platform", "deploy.yml", "main", {})
        app = GitHubClient(TokenProvider(lambda: "ghs_x"), session=self.session, auth="app")
        with self.assertRaisesRegex(GitHubError, "^The GitHub App installation can't dispatch"):
            app.dispatch("acme/platform", "deploy.yml", "main", {})

    def test_not_found(self):
        self.session.request.return_value = _resp(404, {"message": "Not Found"})
        with self.assertRaisesRegex(GitHubError, "wasn't found"):
            self.dispatch()

    def test_unexpected_input_shows_github_message(self):
        self.session.request.return_value = _resp(422, {"message": "Unexpected inputs provided: [\"region\"]"})
        with self.assertRaisesRegex(GitHubError, "Unexpected inputs"):
            self.dispatch()

    def test_server_without_run_details_retries_without_flag(self):
        self.session.request.side_effect = [
            _resp(422, {"message": "Invalid request. return_run_details is not a permitted key."}),
            _resp(204),
        ]
        self.assertIsNone(self.dispatch().run_id)
        self.assertNotIn("return_run_details", self.session.request.call_args.kwargs["json"])


class GetRunTests(ClientTestCase):
    def test_returns_run(self):
        self.session.request.return_value = _resp(200, {"status": "in_progress"})
        self.assertEqual(self.client.get_run("acme/platform", 42)["status"], "in_progress")

    def test_transient_errors(self):
        for label, outcome in {
            "5xx": _resp(503),
            "network": requests.exceptions.ReadTimeout("slow"),
            "rate limit": _resp(403, {"message": "x"}, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "not-a-number"}),
        }.items():
            with self.subTest(label):
                if isinstance(outcome, Exception):
                    self.session.request.side_effect = outcome
                else:
                    self.session.request.side_effect = None
                    self.session.request.return_value = outcome
                with self.assertRaises(TransientError):
                    self.client.get_run("acme/platform", 42)

    def test_not_found_is_definite(self):
        self.session.request.return_value = _resp(404, {"message": "Not Found"})
        with self.assertRaises(GitHubError):
            self.client.get_run("acme/platform", 42)


class CancelTests(ClientTestCase):
    def test_cancel(self):
        self.session.request.return_value = _resp(202)
        self.assertTrue(self.client.cancel("acme/platform", 42))
        self.assertTrue(self.session.request.call_args.args[1].endswith("/actions/runs/42/cancel"))

    def test_cancel_failure_is_swallowed(self):
        self.session.request.side_effect = requests.exceptions.ConnectionError("down")
        self.assertFalse(self.client.cancel("acme/platform", 42))


class TokenProviderTests(unittest.TestCase):
    def test_refreshes_after_max_age(self):
        now = [0.0]
        fetch = MagicMock(side_effect=["t1", "t2"])
        tokens = TokenProvider(fetch, clock=lambda: now[0])
        self.assertEqual(tokens.get(), "t1")
        now[0] = 1000
        self.assertEqual(tokens.get(), "t1")
        now[0] = 1801
        self.assertEqual(tokens.get(), "t2")
        masking.clear_active()
