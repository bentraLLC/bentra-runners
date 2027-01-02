"""Which GitHub credentials a ``github_workflow_dispatch`` step uses.

The run's variables (workflow variables and collections) choose:

    GITHUB_TOKEN                                    a token (PAT)
    GITHUB_APP_ID, GITHUB_APP_INSTALLATION_ID,
    GITHUB_APP_PRIVATE_KEY                          a GitHub App: the runner mints an
                                                    installation token for the one repository
    neither                                         the workflow's connector (Bentra mints it)

``GITHUB_API_URL`` points explicit credentials at GitHub Enterprise Server, but only at a host
the runner's operator allows in ``BENTRA_GITHUB_API_HOSTS`` (comma-separated; api.github.com
is always allowed): run variables must not be able to send a token or App JWT elsewhere.
Explicit credentials never fall back to the connector: a bad set fails the step.
"""
import base64
import json
import os
import time
from urllib.parse import urlsplit
from dataclasses import dataclass

import requests
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

import github_dispatch
import masking
from github_client import TokenProvider

TOKEN = "token"
APP = "app"
CONNECTOR = "connector"
TOKEN_VAR = "GITHUB_TOKEN"
APP_VARS = ("GITHUB_APP_ID", "GITHUB_APP_INSTALLATION_ID", "GITHUB_APP_PRIVATE_KEY")
API_URL_VAR = "GITHUB_API_URL"
DEFAULT_API_URL = "https://api.github.com"
AMBIGUOUS = "ambiguous GitHub auth: set GITHUB_TOKEN or the GITHUB_APP_* variables, not both"
JWT_BACKDATE_SECONDS = 60
JWT_LIFETIME_SECONDS = 540
REQUEST_TIMEOUT = 30
INSTALLATION_PERMISSIONS = {"actions": "write", "metadata": "read"}


class GitHubAuthError(RuntimeError):
    """The credentials can't be used; the message never contains a secret."""


@dataclass(frozen=True)
class GitHubAuth:
    kind: str
    token: str = ""
    app_id: str = ""
    installation_id: str = ""
    private_key: str = ""
    api_url: str = DEFAULT_API_URL

    @property
    def description(self) -> str:
        if self.kind == TOKEN:
            return "GitHub auth: workflow variables (token)"
        if self.kind == APP:
            return f"GitHub auth: workflow variables (GitHub App {self.app_id})"
        return "GitHub auth: workflow's connector"


def _value(variables: dict, name: str) -> str:
    value = (variables or {}).get(name)
    return value.strip() if isinstance(value, str) else ""


def _api_url(variables: dict) -> str:
    url = _value(variables, API_URL_VAR)
    if not url:
        return DEFAULT_API_URL
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise GitHubAuthError(f"{API_URL_VAR} must be an https:// URL")
    if parts.hostname.lower() not in allowed_api_hosts():
        raise GitHubAuthError(
            f"{API_URL_VAR} names a host this runner doesn't allow; its operator lists GitHub "
            "Enterprise hosts in BENTRA_GITHUB_API_HOSTS")
    return url.rstrip("/")


def allowed_api_hosts() -> set:
    extra = os.environ.get("BENTRA_GITHUB_API_HOSTS", "")
    return {"api.github.com"} | {h.strip().lower() for h in extra.split(",") if h.strip()}


def select(variables: dict) -> GitHubAuth:
    """The credentials the run's variables ask for. Raises GitHubAuthError for an
    incomplete or ambiguous set."""
    token = _value(variables, TOKEN_VAR)
    app = {name: _value(variables, name) for name in APP_VARS}
    if token and any(app.values()):
        raise GitHubAuthError(AMBIGUOUS)
    if token:
        return GitHubAuth(TOKEN, token=token, api_url=_api_url(variables))
    if not any(app.values()):
        return GitHubAuth(CONNECTOR)
    missing = [name for name, value in app.items() if not value]
    if missing:
        raise GitHubAuthError(f"GitHub App auth needs {', '.join(missing)} as well")
    app_id, installation_id, private_key = (app[name] for name in APP_VARS)
    if not installation_id.isdigit():
        raise GitHubAuthError("GITHUB_APP_INSTALLATION_ID must be a number")
    return GitHubAuth(APP, app_id=app_id, installation_id=installation_id,
                      private_key=private_key, api_url=_api_url(variables))


def mask(auth: GitHubAuth) -> None:
    """Mask the token and every line of the private key (mask_values splits lines)."""
    masking.add_active([value for value in (auth.token, auth.private_key) if value])


def mask_variables(variables: dict) -> None:
    """Mask GITHUB_TOKEN and the App key from setup on, secret variables or not."""
    masking.add_active([value for value in (_value(variables, TOKEN_VAR), _value(variables, APP_VARS[2]))
                        if value])


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _private_key(pem: str) -> rsa.RSAPrivateKey:
    if "\\n" in pem and "\n" not in pem:
        pem = pem.replace("\\n", "\n")  # a key pasted into a one-line variable
    try:
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    except (ValueError, TypeError, UnsupportedAlgorithm):
        raise GitHubAuthError("GITHUB_APP_PRIVATE_KEY is not a PEM private key without a passphrase") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GitHubAuthError("GITHUB_APP_PRIVATE_KEY must be the GitHub App's RSA private key")
    return key


def app_jwt(auth: GitHubAuth, now: float) -> str:
    """RS256 JWT GitHub accepts from the App for about ten minutes."""
    key = _private_key(auth.private_key)
    issued = int(now)
    header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64(json.dumps({"iat": issued - JWT_BACKDATE_SECONDS,
                               "exp": issued + JWT_LIFETIME_SECONDS,
                               "iss": auth.app_id}, separators=(",", ":")).encode())
    signature = key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64(signature)}"


def _mint_error(status: int, auth: GitHubAuth, repo: str) -> GitHubAuthError:
    if status == 422:
        return GitHubAuthError(f"the GitHub App installation can't grant Actions: write on {repo}")
    if status == 404:
        return GitHubAuthError(f"GitHub App installation {auth.installation_id} not found or can't access {repo}")
    if status == 401:
        return GitHubAuthError(
            "GitHub App credentials were rejected (check GITHUB_APP_ID and GITHUB_APP_PRIVATE_KEY)")
    return GitHubAuthError(f"GitHub couldn't create an installation token (HTTP {status})")


def mint_installation_token(auth: GitHubAuth, repo: str, post=requests.post, clock=time.time) -> str:
    """An installation token limited to ``repo`` with Actions: write. Sent with a session of
    its own: Bentra's job credentials never go to GitHub."""
    jwt = app_jwt(auth, clock())
    try:
        resp = post(
            f"{auth.api_url}/app/installations/{auth.installation_id}/access_tokens",
            json={"repositories": [repo.split("/", 1)[1]], "permissions": dict(INSTALLATION_PERMISSIONS)},
            headers={"Authorization": f"Bearer {jwt}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise GitHubAuthError(f"Can't reach GitHub to create an installation token: {exc}") from None
    if resp.status_code != 201:
        raise _mint_error(resp.status_code, auth, repo)
    try:
        token = (resp.json() or {}).get("token")
    except ValueError:
        token = None
    if not isinstance(token, str) or not token:
        raise GitHubAuthError("GitHub's installation token response had no token")
    masking.add_active([token])
    return token


def token_provider(auth: GitHubAuth, repo: str, connector_fetch) -> TokenProvider:
    """Tokens for the step from the selected source only."""
    if auth.kind == TOKEN:
        return TokenProvider(lambda: auth.token)
    if auth.kind == APP:
        return TokenProvider(lambda: mint_installation_token(auth, repo))
    return TokenProvider(connector_fetch)


def setup_problem(steps, variables: dict, has_connector: bool) -> str:
    """"" when every dispatch step has credentials, else the problem (checked once the run's
    variables are known, before any step runs)."""
    dispatch_steps = [step for step in steps if github_dispatch.is_dispatch_step(step)]
    if not dispatch_steps:
        return ""
    try:
        auth = select(variables)
    except GitHubAuthError as exc:
        return str(exc)
    if auth.kind == CONNECTOR and not has_connector:
        name = dispatch_steps[0].get("name") or "Unnamed step"
        return (f"Step '{name}': `{github_dispatch.STEP_KEY}` needs a workflow with a GitHub connector, "
                f"or a {TOKEN_VAR} or GITHUB_APP_* variables")
    return ""
