#!/usr/local/bin/python3 -I
"""bentra: call Bentra from a workflow's script step, as the workflow's own identity.

  bentra identity                     who this workflow is and what it may do
  bentra run                          the run this step is part of
  bentra api METHOD PATH [--data D]   call the runtime API and print its JSON answer

PATH is under the runtime API, such as /stacks/. D is JSON, @file or - (standard input).
Exit status: 0 done, 1 refused or failed, 2 wrong usage.
"""
import argparse
import json
import os
import ssl
import sys
import urllib.error
import urllib.request

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
TIMEOUT = 60
NO_CREDENTIAL = ("This step has no Bentra credential. Bentra's runtime API is switched off, the "
                 "workflow's identity is disabled, or this isn't a workflow's script step.")


class CommandError(Exception):
    """Safe to show."""


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """The credential goes to Bentra only, wherever an answer points."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def _context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    bundle = os.environ.get("REQUESTS_CA_BUNDLE")  # what the runner itself trusts
    if bundle and os.path.isfile(bundle):
        context.load_verify_locations(bundle)
    if os.environ.get("BENTRA_RUNTIME_INSECURE") == "true":  # the runner's BENTRA_TLS_VERIFY=false
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _credential() -> str:
    """Read at every call: the runner replaces it while the step runs."""
    path = os.environ.get("BENTRA_CREDENTIAL_FILE")
    if not path or not os.environ.get("BENTRA_RUNTIME_URL"):
        raise CommandError(NO_CREDENTIAL)
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        raise CommandError(NO_CREDENTIAL) from None


def _url(path: str) -> str:
    if "://" in path or path.startswith("//") or ".." in path.split("?")[0].split("/"):
        raise CommandError("PATH is under Bentra's runtime API, such as /stacks/.")
    return f"{os.environ['BENTRA_RUNTIME_URL'].rstrip('/')}/{path.lstrip('/')}"


def _message(status: int, body: bytes) -> str:
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return f"Bentra answered HTTP {status}."
    text = data.get("error") or data.get("detail") or f"Bentra answered HTTP {status}."
    return f"{text} ({data['code']})" if data.get("code") else str(text)


def call(method: str, path: str, data: bytes | None = None) -> bytes:
    """The answer's body. ``CommandError`` for anything but success."""
    credential = _credential()
    headers = {"Authorization": f"Bearer {credential}", "Accept": "application/json",
               "User-Agent": "bentra-cli"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(_url(path), data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(
        _NoRedirects, urllib.request.HTTPSHandler(context=_context()))
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        raise CommandError(_message(error.code, error.read())) from None
    except (urllib.error.URLError, OSError) as error:
        raise CommandError(f"Couldn't reach Bentra: {getattr(error, 'reason', error)}") from None


def _body(value: str | None) -> bytes | None:
    if value is None:
        return None
    try:
        if value == "-":
            text = sys.stdin.read()
        elif value.startswith("@"):
            with open(value[1:], encoding="utf-8") as handle:
                text = handle.read()
        else:
            text = value
        json.loads(text)
    except OSError as error:
        raise CommandError(f"Couldn't read {value[1:]}: {error.strerror}") from None
    except ValueError as error:
        raise CommandError(f"--data is not valid JSON: {error}") from None
    return text.encode()


def _print(body: bytes) -> None:
    if not body:
        return
    try:
        print(json.dumps(json.loads(body), indent=2))
    except ValueError:  # a state file, say
        sys.stdout.buffer.write(body)


def _arguments(argv: list) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="bentra", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    commands.add_parser("identity", help="who this workflow is and what it may do")
    commands.add_parser("run", help="the run this step is part of")
    api = commands.add_parser("api", help="call the runtime API")
    api.add_argument("method", type=str.upper, choices=METHODS)
    api.add_argument("path")
    api.add_argument("--data", help="JSON, @file or - for standard input")
    return parser.parse_args(argv)


def main(argv: list | None = None) -> int:
    arguments = _arguments(sys.argv[1:] if argv is None else argv)
    try:
        if arguments.command == "api":
            answer = call(arguments.method, arguments.path, _body(arguments.data))
        else:
            answer = call("GET", f"/{arguments.command}/")
        _print(answer)
    except CommandError as error:
        print(f"bentra: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
