"""The signature of a release's SHA256SUMS file, checked with gpg against the publisher keys
kept next to this file (keys/opentofu.asc, keys/hashicorp.asc).

Each check runs in its own empty keyring holding only that publisher's key, and the signing
key's primary fingerprint must be the one pinned here: a key added to the file by mistake
can't sign for another publisher.

The runner image has gpg. Where it is missing (a laptop), the check is skipped with a
warning unless RUNNER_IAC_REQUIRE_SIGNATURE=true, which the image sets.
"""
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .errors import IacError

logger = logging.getLogger(__name__)

KEYS_DIR = Path(__file__).resolve().parent / "keys"
GPG_TIMEOUT_SECONDS = 60
REQUIRE_ENV = "RUNNER_IAC_REQUIRE_SIGNATURE"


@dataclass(frozen=True)
class Publisher:
    name: str
    key_file: str
    fingerprint: str  # of the primary key


PUBLISHERS = {
    "opentofu": Publisher("OpenTofu", "opentofu.asc",
                          "E3E6E43D84CB852EADB0051D0C0AF313E5FD9F80"),
    "terraform": Publisher("HashiCorp", "hashicorp.asc",
                           "C874011F0AB405110D02105534365D9472D7468F"),
}


def signature_required() -> bool:
    return os.environ.get(REQUIRE_ENV, "").strip().lower() in ("1", "true", "yes")


def gpg_binary() -> str | None:
    return shutil.which("gpg")


def can_verify() -> bool:
    return gpg_binary() is not None


def verify_checksums_signature(engine: str, sums_path, signature_path) -> bool:
    """True when ``signature_path`` is the publisher's signature of ``sums_path``. False
    when no gpg is installed and signatures are not required (a warning is logged). Raises
    IacError when the signature is wrong, or can't be checked and is required."""
    publisher = PUBLISHERS[engine]
    gpg = gpg_binary()
    if gpg is None:
        if signature_required():
            raise IacError(
                f"The {publisher.name} release signature can't be checked: gpg is not "
                f"installed on this runner and {REQUIRE_ENV} is on.")
        logger.warning(
            "gpg is not installed: the %s release signature was not checked (checksums "
            "only). Set %s=true to refuse this.", publisher.name, REQUIRE_ENV)
        return False
    status = _gpg_status(gpg, publisher, sums_path, signature_path)
    if not _signed_by(status, publisher.fingerprint):
        raise IacError(
            f"The {publisher.name} release checksum file is not signed by the "
            f"{publisher.name} key this runner trusts.")
    return True


def _gpg_status(gpg: str, publisher: Publisher, sums_path, signature_path) -> str:
    """gpg's machine-readable status lines for the verification, "" when gpg failed."""
    with tempfile.TemporaryDirectory(prefix="iac_gpg_") as home:
        os.chmod(home, 0o700)
        base = [gpg, "--batch", "--no-tty", "--no-autostart", "--homedir", home]
        env = {"PATH": os.environ.get("PATH", ""), "GNUPGHOME": home, "LC_ALL": "C"}
        try:
            subprocess.run([*base, "--quiet", "--import", str(KEYS_DIR / publisher.key_file)],
                           env=env, capture_output=True, timeout=GPG_TIMEOUT_SECONDS,
                           check=True)
            done = subprocess.run(
                [*base, "--status-fd", "1", "--verify", str(signature_path), str(sums_path)],
                env=env, capture_output=True, timeout=GPG_TIMEOUT_SECONDS, text=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise IacError(
                f"The {publisher.name} release signature could not be checked: gpg failed "
                f"({type(exc).__name__}).") from exc
    return done.stdout if done.returncode == 0 else ""


def _signed_by(status: str, fingerprint: str) -> bool:
    """A good signature whose key belongs to the pinned primary key. VALIDSIG's last field
    is the primary key's fingerprint; a revoked or expired key gives no GOODSIG."""
    good = False
    primary = ""
    for line in status.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[0] != "[GNUPG:]":
            continue
        if fields[1] == "GOODSIG":
            good = True
        elif fields[1] in ("BADSIG", "ERRSIG", "REVKEYSIG", "EXPKEYSIG", "EXPSIG"):
            return False
        elif fields[1] == "VALIDSIG":
            primary = fields[-1]
    return good and primary.upper() == fingerprint
