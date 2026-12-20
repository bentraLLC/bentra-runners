"""iac/signature.py: the checksum file's signature, with gpg stood in for."""
import subprocess
from types import SimpleNamespace

import pytest

from iac import signature
from iac.errors import IacError

TOFU = signature.PUBLISHERS["opentofu"].fingerprint
GOOD = (f"[GNUPG:] NEWSIG\n[GNUPG:] GOODSIG 0C0AF313E5FD9F80 OpenTofu\n"
        f"[GNUPG:] VALIDSIG {TOFU} 2024-11-04 1730752359 0 4 0 1 10 00 {TOFU}\n")


def test_pinned_keys_are_in_the_package():
    for publisher in signature.PUBLISHERS.values():
        text = (signature.KEYS_DIR / publisher.key_file).read_text()
        assert text.startswith("-----BEGIN PGP PUBLIC KEY BLOCK-----")
        assert len(publisher.fingerprint) == 40


@pytest.mark.parametrize("status,expected", [
    (GOOD, True),
    # a subkey signs, the primary key is the pinned one
    (f"[GNUPG:] GOODSIG X Y\n[GNUPG:] VALIDSIG {'A' * 40} 2024 1 0 4 0 1 10 00 {TOFU}\n", True),
    (f"[GNUPG:] GOODSIG X Y\n[GNUPG:] VALIDSIG {'A' * 40} 2024 1 0 4 0 1 10 00 {'A' * 40}\n", False),
    (f"[GNUPG:] BADSIG X Y\n[GNUPG:] VALIDSIG {TOFU} x {TOFU}\n", False),
    (GOOD + "[GNUPG:] REVKEYSIG X Y\n", False),
    (f"[GNUPG:] EXPKEYSIG X Y\n[GNUPG:] VALIDSIG {TOFU} x {TOFU}\n", False),
    (f"[GNUPG:] VALIDSIG {TOFU} x {TOFU}\n", False),
    ("[GNUPG:] ERRSIG X 1 10 00 1 9\n[GNUPG:] NO_PUBKEY X\n", False),
    ("", False),
])
def test_only_a_good_signature_from_the_pinned_key_counts(status, expected):
    assert signature._signed_by(status, TOFU) is expected


def test_without_gpg_the_check_is_skipped_with_a_warning(monkeypatch, caplog, tmp_path):
    monkeypatch.setattr(signature, "gpg_binary", lambda: None)
    monkeypatch.delenv(signature.REQUIRE_ENV, raising=False)
    assert signature.verify_checksums_signature("opentofu", tmp_path / "s", tmp_path / "g") is False
    assert "was not checked" in caplog.text


@pytest.mark.parametrize("value", ["true", "1", "YES"])
def test_without_gpg_it_fails_closed_when_required(monkeypatch, tmp_path, value):
    monkeypatch.setattr(signature, "gpg_binary", lambda: None)
    monkeypatch.setenv(signature.REQUIRE_ENV, value)
    with pytest.raises(IacError, match="gpg is not installed"):
        signature.verify_checksums_signature("terraform", tmp_path / "s", tmp_path / "g")


def _fake_gpg(monkeypatch, verify_stdout="", verify_code=0, import_error=None):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if "--import" in argv:
            if import_error:
                raise import_error
            return SimpleNamespace(returncode=0, stdout=b"")
        return SimpleNamespace(returncode=verify_code, stdout=verify_stdout)

    monkeypatch.setattr(signature, "gpg_binary", lambda: "/usr/bin/gpg")
    monkeypatch.setattr(signature.subprocess, "run", run)
    return calls


def test_gpg_runs_in_an_empty_keyring_with_only_the_publishers_key(monkeypatch, tmp_path):
    calls = _fake_gpg(monkeypatch, GOOD)
    assert signature.verify_checksums_signature("opentofu", tmp_path / "sums", tmp_path / "sig")
    (imported, _), (verified, options) = calls
    assert imported[-1].endswith("keys/opentofu.asc")
    assert verified[-2:] == [str(tmp_path / "sig"), str(tmp_path / "sums")]
    home = verified[verified.index("--homedir") + 1]
    assert home == imported[imported.index("--homedir") + 1] and "iac_gpg_" in home
    assert options["env"]["GNUPGHOME"] == home and "HOME" not in options["env"]


def test_a_signature_by_another_key_is_refused(monkeypatch, tmp_path):
    other = "B" * 40
    _fake_gpg(monkeypatch, f"[GNUPG:] GOODSIG X Y\n[GNUPG:] VALIDSIG {other} x {other}\n")
    with pytest.raises(IacError, match="not signed by the OpenTofu key"):
        signature.verify_checksums_signature("opentofu", tmp_path / "s", tmp_path / "g")


def test_a_failed_verification_is_refused_whatever_gpg_printed(monkeypatch, tmp_path):
    _fake_gpg(monkeypatch, GOOD, verify_code=1)
    with pytest.raises(IacError, match="not signed"):
        signature.verify_checksums_signature("opentofu", tmp_path / "s", tmp_path / "g")


def test_gpg_that_cannot_run_fails_the_check(monkeypatch, tmp_path):
    _fake_gpg(monkeypatch, import_error=subprocess.TimeoutExpired("gpg", 60))
    with pytest.raises(IacError, match="could not be checked"):
        signature.verify_checksums_signature("terraform", tmp_path / "s", tmp_path / "g")
