#!/usr/bin/env python3
"""GitHub API round-trip smoke test for a Bentra runner.

Creates a throwaway repo, writes a file to it, verifies both, then deletes
the repo — proving a runner's GitHub token and network path work end-to-end
using the same auth pattern Bento's GitHubService uses in production
(Authorization: token <PAT>, base https://api.github.com).

Reads GITHUB_TOKEN (required) and GITHUB_OWNER (optional) from the
environment, matching how Bento flattens workflow variables/form fields into
uppercase env vars.
"""
import base64
import os
import secrets
import sys
import time
from datetime import datetime, timezone

import requests

API_BASE = "https://api.github.com"
TIMEOUT_SECONDS = 15


def build_session(token: str) -> requests.Session:
    session = requests.Session()
    session.headers.update(
        {
            "Authorization": f"token {token}",
            "Accept": "application/vnd.github.v3+json",
        }
    )
    return session


def get_authenticated_login(session: requests.Session) -> str:
    response = session.get(f"{API_BASE}/user", timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()["login"]


def create_repo(session: requests.Session, owner: str, login: str, name: str) -> dict:
    payload = {"name": name, "private": True, "auto_init": False}
    if owner and owner != login:
        url = f"{API_BASE}/orgs/{owner}/repos"
        response = session.post(url, json=payload, timeout=TIMEOUT_SECONDS)
        if response.status_code == 201:
            return response.json()
        print(
            f"  org create failed ({response.status_code}: {response.text[:200]}), "
            "falling back to /user/repos"
        )
    response = session.post(f"{API_BASE}/user/repos", json=payload, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def write_marker_file(session: requests.Session, owner: str, repo: str) -> None:
    content = f"Bentra runner smoke test — {datetime.now(timezone.utc).isoformat()}\n"
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    payload = {"message": "Bentra runner smoke test", "content": encoded}
    url = f"{API_BASE}/repos/{owner}/{repo}/contents/BENTRA_SMOKE_TEST.md"
    response = session.put(url, json=payload, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()


def verify_repo_and_file(session: requests.Session, owner: str, repo: str) -> None:
    repo_response = session.get(f"{API_BASE}/repos/{owner}/{repo}", timeout=TIMEOUT_SECONDS)
    repo_response.raise_for_status()
    file_response = session.get(
        f"{API_BASE}/repos/{owner}/{repo}/contents/BENTRA_SMOKE_TEST.md",
        timeout=TIMEOUT_SECONDS,
    )
    file_response.raise_for_status()


def delete_repo(session: requests.Session, owner: str, repo: str) -> None:
    response = session.delete(f"{API_BASE}/repos/{owner}/{repo}", timeout=TIMEOUT_SECONDS)
    if response.status_code not in (204, 404):
        print(
            f"  warning: cleanup delete returned {response.status_code}: {response.text[:200]}",
            file=sys.stderr,
        )


def main() -> int:
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        print(
            "GITHUB_TOKEN is not set — attach a Variable Collection with a "
            "`github_token` secret to this workflow before running it.",
            file=sys.stderr,
        )
        return 1

    owner_override = os.environ.get("GITHUB_OWNER", "").strip()
    session = build_session(token)

    print("Resolving authenticated GitHub account...")
    login = get_authenticated_login(session)
    owner = owner_override or login
    print(f"  authenticated as: {login} (creating under: {owner})")

    suffix = f"{int(time.time())}-{secrets.token_hex(3)}"
    repo_name = f"bentra-runner-test-{suffix}"

    created_owner = None
    created_repo = None
    try:
        print(f"Creating repo {owner}/{repo_name}...")
        repo_data = create_repo(session, owner, login, repo_name)
        created_owner = repo_data["owner"]["login"]
        created_repo = repo_data["name"]
        print(f"  created: {repo_data['html_url']}")

        print("Writing marker file...")
        write_marker_file(session, created_owner, created_repo)
        print("  wrote BENTRA_SMOKE_TEST.md")

        print("Verifying repo and file...")
        verify_repo_and_file(session, created_owner, created_repo)
        print("  verified")

        print("GitHub API round-trip succeeded.")
        return 0
    except requests.HTTPError as exc:
        print(f"GitHub API round-trip failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if created_owner and created_repo:
            print(f"Cleaning up {created_owner}/{created_repo}...")
            delete_repo(session, created_owner, created_repo)
            print("  deleted")


if __name__ == "__main__":
    sys.exit(main())
