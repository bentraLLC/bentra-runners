"""github_auth: which credentials a github_workflow_dispatch step uses, and App token minting."""
import base64
import json
import unittest
from unittest.mock import MagicMock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

import github_auth as ga
import masking

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption()).decode()
APP = {"GITHUB_APP_ID": "12345", "GITHUB_APP_INSTALLATION_ID": "678", "GITHUB_APP_PRIVATE_KEY": PEM}


def _b64decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _response(status, body=None):
    resp = MagicMock(status_code=status)
    resp.json.return_value = body or {}
    resp.text = json.dumps(body or {})
    return resp


class SelectTests(unittest.TestCase):
    def test_no_variables_means_the_connector(self):
        auth = ga.select({"OTHER": "x"})
        self.assertEqual(auth.kind, ga.CONNECTOR)
        self.assertEqual(auth.description, "GitHub auth: workflow's connector")

    def test_a_token_variable(self):
        auth = ga.select({"GITHUB_TOKEN": "ghp_abcdef"})
        self.assertEqual((auth.kind, auth.token), (ga.TOKEN, "ghp_abcdef"))
        self.assertEqual(auth.description, "GitHub auth: workflow variables (token)")
        self.assertEqual(auth.api_url, "https://api.github.com")

    def test_the_app_variables(self):
        auth = ga.select(APP)
        self.assertEqual((auth.kind, auth.app_id, auth.installation_id), (ga.APP, "12345", "678"))
        self.assertEqual(auth.description, "GitHub auth: workflow variables (GitHub App 12345)")

    def test_part_of_the_app_variables_names_what_is_missing(self):
        with self.assertRaises(ga.GitHubAuthError) as caught:
            ga.select({"GITHUB_APP_ID": "1"})
        self.assertIn("GITHUB_APP_INSTALLATION_ID", str(caught.exception))
        self.assertIn("GITHUB_APP_PRIVATE_KEY", str(caught.exception))
        self.assertNotIn("GITHUB_APP_ID,", str(caught.exception))

    def test_token_and_app_is_ambiguous(self):
        with self.assertRaises(ga.GitHubAuthError) as caught:
            ga.select({"GITHUB_TOKEN": "ghp_x", "GITHUB_APP_ID": "1"})
        self.assertEqual(str(caught.exception),
                         "ambiguous GitHub auth: set GITHUB_TOKEN or the GITHUB_APP_* variables, not both")

    def test_api_url_override_must_be_https_and_an_allowed_host(self):
        from unittest import mock

        with mock.patch.dict("os.environ", {"BENTRA_GITHUB_API_HOSTS": "ghe.acme"}):
            self.assertEqual(
                ga.select({"GITHUB_TOKEN": "t", "GITHUB_API_URL": "https://ghe.acme/api/v3/"}).api_url,
                "https://ghe.acme/api/v3")
            with self.assertRaises(ga.GitHubAuthError):
                ga.select({"GITHUB_TOKEN": "t", "GITHUB_API_URL": "http://ghe.acme/api/v3"})
        with mock.patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("BENTRA_GITHUB_API_HOSTS", None)
            with self.assertRaisesRegex(ga.GitHubAuthError, "BENTRA_GITHUB_API_HOSTS"):
                ga.select({"GITHUB_TOKEN": "t", "GITHUB_API_URL": "https://evil.example/api"})

    def test_bad_ids_are_refused(self):
        with self.assertRaises(ga.GitHubAuthError):
            ga.select({**APP, "GITHUB_APP_INSTALLATION_ID": "abc"})


class MaskTests(unittest.TestCase):
    def tearDown(self):
        masking.clear_active()

    def test_token_and_every_key_line_are_masked(self):
        ga.mask(ga.select({"GITHUB_TOKEN": "ghp_secret_token"}))
        ga.mask(ga.select(APP))
        active = masking.active()
        self.assertIn("ghp_secret_token", active)
        for line in PEM.splitlines():
            if len(line) >= masking.MIN_SECRET_LENGTH:
                self.assertIn(line, active)


    def test_variables_are_masked_from_setup_on(self):
        ga.mask_variables({"GITHUB_TOKEN": "ghp_not_marked_secret", "REGION": "eu-west-1"})
        self.assertIn("ghp_not_marked_secret", masking.active())
        self.assertNotIn("eu-west-1", masking.active())


class MintTests(unittest.TestCase):
    def setUp(self):
        self.post = MagicMock(return_value=_response(201, {"token": "ghs_minted"}))
        self.auth = ga.select(APP)

    def tearDown(self):
        masking.clear_active()

    def mint(self):
        return ga.mint_installation_token(self.auth, "acme/platform", post=self.post, clock=lambda: 1_000_000)

    def test_mints_a_repository_scoped_token_with_a_signed_jwt(self):
        self.assertEqual(self.mint(), "ghs_minted")
        self.assertIn("ghs_minted", masking.active())
        url = self.post.call_args.args[0]
        self.assertEqual(url, "https://api.github.com/app/installations/678/access_tokens")
        self.assertEqual(self.post.call_args.kwargs["json"], {
            "repositories": ["platform"], "permissions": {"actions": "write", "metadata": "read"}})
        jwt = self.post.call_args.kwargs["headers"]["Authorization"].removeprefix("Bearer ")
        header, payload, signature = jwt.split(".")
        self.assertEqual(json.loads(_b64decode(header)), {"alg": "RS256", "typ": "JWT"})
        self.assertEqual(json.loads(_b64decode(payload)), {"iat": 999_940, "exp": 1_000_540, "iss": "12345"})
        KEY.public_key().verify(_b64decode(signature), f"{header}.{payload}".encode(),
                                padding.PKCS1v15(), hashes.SHA256())

    def test_escaped_newlines_in_the_key_are_accepted(self):
        self.auth = ga.select({**APP, "GITHUB_APP_PRIVATE_KEY": PEM.replace("\n", "\\n")})
        self.assertEqual(self.mint(), "ghs_minted")

    def test_github_refusals(self):
        cases = {
            422: "the GitHub App installation can't grant Actions: write on acme/platform",
            404: "GitHub App installation 678 not found or can't access acme/platform",
            401: "GitHub App credentials were rejected (check GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY)",
        }
        for status, message in cases.items():
            with self.subTest(status=status):
                self.post.return_value = _response(status, {"message": "nope"})
                with self.assertRaises(ga.GitHubAuthError) as caught:
                    self.mint()
                self.assertEqual(str(caught.exception), message)

    def test_a_bad_key_never_echoes_it(self):
        self.auth = ga.select({**APP, "GITHUB_APP_PRIVATE_KEY": "not-a-key-at-all"})
        with self.assertRaises(ga.GitHubAuthError) as caught:
            self.mint()
        self.assertNotIn("not-a-key", str(caught.exception))
        self.post.assert_not_called()

    def test_a_non_rsa_key_is_refused(self):
        ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode()
        self.auth = ga.select({**APP, "GITHUB_APP_PRIVATE_KEY": ec_pem})
        with self.assertRaises(ga.GitHubAuthError):
            self.mint()


class TokenProviderTests(unittest.TestCase):
    def tearDown(self):
        masking.clear_active()

    def test_each_kind_uses_only_its_own_source(self):
        connector = MagicMock(return_value="ghs_connector")
        self.assertEqual(ga.token_provider(ga.select({}), "acme/x", connector).get(), "ghs_connector")
        connector.reset_mock()
        self.assertEqual(ga.token_provider(ga.select({"GITHUB_TOKEN": "ghp_t"}), "acme/x", connector).get(),
                         "ghp_t")
        connector.assert_not_called()


class SetupProblemTests(unittest.TestCase):
    STEPS = [{"run": "echo"}, {"name": "Deploy", "github_workflow_dispatch": {"repo": "a/b"}}]

    def test_no_dispatch_steps_need_nothing(self):
        self.assertEqual(ga.setup_problem([{"run": "echo"}], {}, has_connector=False), "")

    def test_connector_or_variables_satisfy_it(self):
        self.assertEqual(ga.setup_problem(self.STEPS, {}, has_connector=True), "")
        self.assertEqual(ga.setup_problem(self.STEPS, {"GITHUB_TOKEN": "t"}, has_connector=False), "")
        self.assertEqual(ga.setup_problem(self.STEPS, APP, has_connector=False), "")

    def test_neither_is_a_clear_error(self):
        problem = ga.setup_problem(self.STEPS, {}, has_connector=False)
        self.assertIn("Step 'Deploy'", problem)
        self.assertIn("GitHub connector", problem)
        self.assertIn("GITHUB_TOKEN", problem)

    def test_bad_variables_are_reported_even_with_a_connector(self):
        self.assertIn("ambiguous", ga.setup_problem(
            self.STEPS, {"GITHUB_TOKEN": "t", "GITHUB_APP_ID": "1"}, has_connector=True))
