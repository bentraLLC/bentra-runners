"""Fetch, verify and prepare the module packages a job pins.

A package is identified by its sha256. The verified archive is cached by digest and
re-hashed every time it is used; it is extracted fresh for each job. A package's
dependencies are installed once per digest into its own directory (a virtualenv for
Python, node_modules for Node), never into the runner's interpreter.

Bentra is asked about every pinned package on every job, cached or not: that request is
what stops a revoked version.
"""
import fcntl
import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
import yaml

import capabilities
from http_retry import send_with_retry
from snapshot_client import SnapshotError, extract

logger = logging.getLogger(__name__)

MANIFEST_NAMES = ("module.yaml", "module.yml")
ARCHIVE_NAME = "package.tar.gz"
READY_MARKER = ".ready"
DEFAULT_CACHE_DIR = os.environ.get("BENTRA_MODULE_CACHE", "/workspace/modules")
PREPARE_TIMEOUT = int(os.environ.get("BENTRA_MODULE_PREPARE_TIMEOUT", 900))
SUPPORTED_API_VERSIONS = ("bentra/v1",)


class ModuleError(RuntimeError):
    """A pinned module can't be used; the message is shown in the run."""


@dataclass(frozen=True)
class PreparedModule:
    name: str
    version: str
    sha256: str
    package_dir: str
    manifest: dict
    command: tuple  # argv prefix: the entrypoint path is appended
    env: dict = field(default_factory=dict)

    def action(self, name: str) -> dict | None:
        return next((a for a in self.manifest.get("actions", []) if a.get("name") == name),
                    None)

    def entrypoint(self, action: dict) -> str:
        if self.manifest["runtime"]["language"] == "binary":
            return os.path.join(self.package_dir, "bin", capabilities.platform_name(),
                                action["entrypoint"])
        return os.path.join(self.package_dir, action["entrypoint"])


class ModuleManager:
    def __init__(self, api_url: str, session: requests.Session, cache_dir: str | None = None):
        self._api_url = api_url.rstrip("/")
        self._session = session
        self._cache = Path(cache_dir or DEFAULT_CACHE_DIR)

    def prepare(self, job_id: str, lock: dict, dest_dir: str, log=logger.info) -> PreparedModule:
        """Make one pinned package ready to run under ``dest_dir``. Raises ModuleError."""
        label = f"{lock.get('name')} {lock.get('version')}"
        try:
            archive = self._archive(job_id, lock, log)
            package_dir = os.path.join(dest_dir, lock["sha256"][:16])
            os.makedirs(package_dir, exist_ok=True)
            with open(archive, "rb") as handle:
                extract(handle, package_dir)
        except SnapshotError as exc:
            raise ModuleError(f"Module {label}: {exc}") from exc
        except OSError as exc:
            raise ModuleError(f"Module {label} could not be stored: {exc}") from exc
        manifest = _read_manifest(package_dir, label)
        command, env = self._runtime(lock, manifest, package_dir, label, log)
        return PreparedModule(lock["name"], lock["version"], lock["sha256"], package_dir,
                              manifest, tuple(command), env)

    def connection(self, job_id: str, name: str, module_name: str) -> dict:
        """{"fields", "secret_fields"} for a connection a step names. Raises ModuleError."""
        url = f"{self._api_url}/api/v1/runner/runs/{job_id}/connections/{name}/"
        body = self._get_json(url, f"connection '{name}'", params={"module": module_name})
        if not isinstance(body.get("fields"), dict):
            raise ModuleError(f"Bentra returned no values for connection '{name}'.")
        return body

    # -- package ---------------------------------------------------------------------

    def _archive(self, job_id: str, lock: dict, log) -> Path:
        sha256, size = lock["sha256"], int(lock["size"])
        info = self._get_json(
            f"{self._api_url}/api/v1/runner/runs/{job_id}/modules/{lock['id']}/",
            f"module {lock.get('name')} {lock.get('version')}",
        )
        if info.get("sha256") != sha256:
            raise ModuleError(
                f"Module {lock.get('name')} {lock.get('version')}: Bentra's digest doesn't "
                "match the one this job pinned."
            )
        folder = self._cache / sha256
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / ARCHIVE_NAME
        with _locked(folder):
            if target.exists() and _sha256(target) == sha256:
                log(f"Module {lock['name']} {lock['version']}: using the cached package "
                    f"(sha256 {sha256[:12]})")
                return target
            target.unlink(missing_ok=True)
            # A changed package means its prepared dependencies can't be trusted either.
            shutil.rmtree(folder / "env", ignore_errors=True)
            (folder / READY_MARKER).unlink(missing_ok=True)
            self._download(self._absolute(info.get("url")), target, size, sha256)
            log(f"Module {lock['name']} {lock['version']}: downloaded and verified "
                f"(sha256 {sha256[:12]})")
        return target

    def _download(self, url: str, target: Path, size: int, sha256: str) -> None:
        getter = self._session.get if self._same_origin(url) else requests.get
        digest, written = hashlib.sha256(), 0
        partial = target.with_suffix(".partial")
        try:
            with send_with_retry(lambda: getter(url, stream=True, timeout=60)) as resp:
                if resp.status_code != 200:
                    raise ModuleError(f"Module download failed (HTTP {resp.status_code}).")
                with open(partial, "wb") as out:
                    for chunk in resp.iter_content(chunk_size=1 << 16):
                        written += len(chunk)
                        if written > size:
                            raise ModuleError("The module package is larger than Bentra said.")
                        digest.update(chunk)
                        out.write(chunk)
            if written != size or digest.hexdigest() != sha256:
                raise ModuleError("The module package failed its checksum; nothing was run.")
            os.replace(partial, target)
        except requests.RequestException as exc:
            raise ModuleError(f"Module download failed: {exc.__class__.__name__}") from exc
        finally:
            partial.unlink(missing_ok=True)

    def _get_json(self, url: str, what: str, params=None) -> dict:
        try:
            resp = send_with_retry(lambda: self._session.get(url, params=params, timeout=15))
        except requests.RequestException as exc:
            raise ModuleError(f"Bentra could not be reached for {what}: "
                              f"{exc.__class__.__name__}") from exc
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code != 200 or not isinstance(body, dict):
            reason = body.get("error") if isinstance(body, dict) else None
            raise ModuleError(reason or f"Bentra refused {what} (HTTP {resp.status_code}).")
        return body

    def _absolute(self, url) -> str:
        if not isinstance(url, str) or not url:
            raise ModuleError("Bentra returned no usable module URL.")
        url = urljoin(self._api_url + "/", url)
        if urlsplit(url).scheme not in ("https", "http"):
            raise ModuleError("Bentra returned no usable module URL.")
        return url

    def _same_origin(self, url: str) -> bool:
        ours, theirs = urlsplit(self._api_url), urlsplit(url)
        return (ours.scheme, ours.netloc) == (theirs.scheme, theirs.netloc)

    # -- runtime ---------------------------------------------------------------------

    def _runtime(self, lock, manifest, package_dir, label, log) -> tuple[list, dict]:
        """(argv prefix, extra environment) to run this package's entrypoints."""
        runtime = manifest["runtime"]
        language = runtime["language"]
        if language == "binary":
            return _binary_runtime(runtime, label)
        executable = capabilities.executable_for(language, runtime.get("version", ""))
        if executable is None:
            wanted = f"{language} {runtime.get('version', '')}".strip()
            raise ModuleError(
                f"Module {label} needs {wanted}. This runner has {capabilities.describe()}."
            )
        dependency_file = (manifest.get("dependencies") or {}).get("file")
        if not dependency_file:
            return [executable], {}
        env_dir = self._cache / lock["sha256"] / "env"
        with _locked(env_dir.parent):
            marker = env_dir.parent / READY_MARKER
            if not marker.exists():
                shutil.rmtree(env_dir, ignore_errors=True)
                log(f"Module {label}: installing dependencies from {dependency_file}")
                installer = _install_python if language == "python" else _install_node
                installer(executable, env_dir, os.path.join(package_dir, dependency_file),
                          label, log)
                marker.write_text(executable)
        if language == "python":
            return [str(env_dir / "bin" / "python")], {}
        return [executable], {"NODE_PATH": str(env_dir / "node_modules")}


def _binary_runtime(runtime: dict, label: str) -> tuple[list, dict]:
    here = capabilities.platform_name()
    if here not in runtime.get("platforms", []):
        built = ", ".join(runtime.get("platforms", []))
        raise ModuleError(f"Module {label} is built for {built}. This runner is {here}.")
    return [], {}


def _install_python(executable, env_dir: Path, requirements: str, label, log) -> None:
    _run([executable, "-m", "venv", str(env_dir)], label, log)
    _run([str(env_dir / "bin" / "python"), "-m", "pip", "install", "--no-input",
          "--disable-pip-version-check", "-r", requirements], label, log)


def _install_node(executable, env_dir: Path, package_json: str, label, log) -> None:
    npm = shutil.which("npm")
    if npm is None:
        raise ModuleError(f"Module {label} needs npm to install its dependencies.")
    env_dir.mkdir(parents=True, exist_ok=True)
    source = Path(package_json).parent
    for name in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
        if (source / name).exists():
            shutil.copy(source / name, env_dir / name)
    _run([npm, "ci", "--omit=dev", "--no-audit", "--no-fund"], label, log, cwd=str(env_dir))


def _run(command, label, log, cwd=None) -> None:
    """An install command, its output going to the job log. Raises ModuleError."""
    try:
        process = subprocess.Popen(
            command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise ModuleError(f"Module {label}: could not start {command[0]}: {exc}") from exc
    try:
        output, _ = process.communicate(timeout=PREPARE_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        kill_group(process)
        raise ModuleError(
            f"Module {label}: installing dependencies took longer than {PREPARE_TIMEOUT}s."
        ) from exc
    for line in (output or "").splitlines()[-200:]:
        log(line)
    if process.returncode != 0:
        raise ModuleError(
            f"Module {label}: installing dependencies failed (exit {process.returncode})."
        )


def kill_group(process, grace: float = 10.0) -> None:
    """Stop a process started with start_new_session and everything it spawned."""
    import signal

    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(process.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            continue


def _read_manifest(package_dir: str, label: str) -> dict:
    for name in MANIFEST_NAMES:
        path = os.path.join(package_dir, name)
        if os.path.exists(path):
            with open(path, encoding="utf-8") as handle:
                manifest = yaml.safe_load(handle)
            break
    else:
        raise ModuleError(f"Module {label} has no module.yaml.")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("runtime"), dict):
        raise ModuleError(f"Module {label} has an unreadable module.yaml.")
    if manifest.get("apiVersion") not in SUPPORTED_API_VERSIONS:
        raise ModuleError(
            f"Module {label} uses manifest {manifest.get('apiVersion')}, which this runner "
            "doesn't support. Upgrade the runner."
        )
    return manifest


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


@contextmanager
def _locked(folder: Path):
    """One runner at a time per package (several runners may share the cache volume)."""
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / ".lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def default_cache_dir() -> str:
    """The configured cache when it is writable, else a per-process temporary directory."""
    try:
        Path(DEFAULT_CACHE_DIR).mkdir(parents=True, exist_ok=True)
        if os.access(DEFAULT_CACHE_DIR, os.W_OK):
            return DEFAULT_CACHE_DIR
    except OSError:
        pass
    fallback = tempfile.mkdtemp(prefix="bentra_modules_")
    logger.warning("Module cache %s isn't writable; using %s", DEFAULT_CACHE_DIR, fallback)
    return fallback
