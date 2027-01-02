"""Fetch, verify and prepare the module packages a job pins.

A package is identified by its sha256. The verified archive is cached by digest and
re-hashed every time it is used; it is extracted fresh for each job. What a package
declares (its Python version, dependencies, setup script) is built into an environment of
its own (module_env.py), never into the runner's interpreter, and reused while its
fingerprint matches.

Bentra is asked about every pinned package on every job, cached or not: that request is
what stops a revoked version.
"""
import hashlib
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
import yaml

import capabilities
import module_env
import sealing
from archive_cache import locked, sha256_file
from http_retry import send_with_retry
from snapshot_client import SnapshotError, extract

logger = logging.getLogger(__name__)

MANIFEST_NAMES = ("module.yaml", "module.yml")
ARCHIVE_NAME = "package.tar.gz"
DEFAULT_CACHE_DIR = os.environ.get("BENTRA_MODULE_CACHE", "/workspace/modules")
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
    path: tuple = ()  # directories put in front of the action's PATH

    def action(self, name: str) -> dict | None:
        return next((a for a in self.manifest.get("actions", []) if a.get("name") == name),
                    None)

    def entrypoint(self, action: dict) -> str:
        """The action's file, which must be inside the package: a manifest can't point the
        runner at some other file on its disk."""
        if self.manifest["runtime"]["language"] == "binary":
            path = os.path.join(self.package_dir, "bin", capabilities.platform_name(),
                                str(action["entrypoint"]))
        else:
            path = os.path.join(self.package_dir, str(action["entrypoint"]))
        root = os.path.realpath(self.package_dir)
        if os.path.commonpath([root, os.path.realpath(path)]) != root:
            # An OSError: run_action reports it as an action that could not be started.
            raise PermissionError(
                f"entrypoint {action['entrypoint']!r} is outside the module's package")
        return path


class ModuleManager:
    def __init__(self, api_url: str, session: requests.Session, cache_dir: str | None = None,
                 sealed_dir: Path | None = None):
        self._api_url = api_url.rstrip("/")
        self._session = session
        self._cache = Path(cache_dir or DEFAULT_CACHE_DIR)
        # Sealed environments are used only from a directory this process can't write.
        sealed = sealing.environments_dir(sealed_dir)
        self._sealed = sealed if sealing.readable_only(sealed) else None
        self._in_use = []  # descriptors keeping sealed environments from being evicted

    def plan(self, job_id: str, lock: dict, dest_dir: str,
             build: module_env.BuildContext) -> dict:
        """What ``prepare`` would need for this package, without running any of its code:
        whether it has an environment, that environment's key and whether it is sealed."""
        label = f"{lock.get('name')} {lock.get('version')}"
        package_dir, manifest = self._package(job_id, lock, dest_dir, label, logger.info)
        spec, _executable, needed = self._requirements(lock, manifest, label)
        key = module_env.environment_key(module_env.fingerprint(spec, build)) if needed else ""
        return {"label": label, "key": key, "needs_environment": needed,
                "sealed": bool(key) and self._sealed is not None
                and module_env.ready(self._sealed / key, key)}

    def prepare(self, job_id: str, lock: dict, dest_dir: str, log=logger.info,
                build: module_env.BuildContext | None = None) -> PreparedModule:
        """Make one pinned package ready to run under ``dest_dir``. ``build`` is what the
        job gives the package's environment build. Raises ModuleError."""
        label = f"{lock.get('name')} {lock.get('version')}"
        package_dir, manifest = self._package(job_id, lock, dest_dir, label, log)
        command, env, path = self._runtime(
            lock, manifest, package_dir, label, log, build or module_env.BuildContext())
        return PreparedModule(lock["name"], lock["version"], lock["sha256"], package_dir,
                              manifest, tuple(command), env, tuple(path))

    # -- package ---------------------------------------------------------------------

    def _package(self, job_id: str, lock: dict, dest_dir: str, label: str, log) -> tuple:
        """(extracted package directory, its manifest)."""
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
        return package_dir, _read_manifest(package_dir, label)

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
        with locked(folder):
            if target.exists() and sha256_file(target) == sha256:
                log(f"Module {lock['name']} {lock['version']}: using the cached package "
                    f"(sha256 {sha256[:12]})")
                return target
            target.unlink(missing_ok=True)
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

    def _runtime(self, lock, manifest, package_dir, label, log, build) -> tuple:
        """(argv prefix, extra environment, PATH entries) to run this package's
        entrypoints."""
        language = manifest["runtime"]["language"]
        spec, executable, needs_environment = self._requirements(lock, manifest, label)
        if not needs_environment:
            return ([executable] if executable else []), {}, ()
        environment = self._environment(spec, build, package_dir, log)
        if language == "python":
            return [environment.python], {}, environment.path
        if language == "node":
            return [executable], {"NODE_PATH": environment.node_modules}, environment.path
        return ([executable] if executable else []), {}, environment.path

    def _requirements(self, lock, manifest, label) -> tuple:
        """(environment spec, installed interpreter or None, whether an environment is
        needed). Raises ModuleError when the runner can't run the module's runtime."""
        runtime = manifest["runtime"]
        language = runtime["language"]
        spec = module_env.EnvironmentSpec.from_manifest(label, lock["sha256"], manifest)
        executable = None
        if language == "binary":
            _check_platform(runtime, label)
        else:
            executable = capabilities.executable_for(language, runtime.get("version", ""))
        # A Python the image doesn't have is installed by uv, into the environment.
        if executable is None and language not in ("binary", "python"):
            wanted = f"{language} {runtime.get('version', '')}".strip()
            raise ModuleError(
                f"Module {label} needs {wanted}. This runner has {capabilities.describe()}."
            )
        needed = spec.installs_something or (language == "python" and executable is None)
        return spec, executable, needed

    def _sealed_environment(self, root: Path, key: str) -> bool:
        """Point ``root`` at the sealed copy of this environment, when there is one. The
        path stays the one the environment was built at, so everything in it still
        resolves."""
        if self._sealed is None:
            return False
        sealed = self._sealed / key
        held = sealing.hold_shared(sealed)  # first, so it can't be evicted under the job
        if held is None:
            return False
        if not module_env.ready(sealed, key):
            os.close(held)
            return False
        self._in_use.append(held)
        if root.is_symlink():
            root.unlink()
        elif root.exists():
            shutil.rmtree(root)
        root.symlink_to(sealed)
        return True

    def _environment(self, spec, build, package_dir, log) -> module_env.Environment:
        key = module_env.environment_key(module_env.fingerprint(spec, build))
        root = self._cache / "environments" / key
        root.parent.mkdir(parents=True, exist_ok=True)
        try:
            with locked(root.parent / f"{key}.lock"):
                if self._sealed_environment(root, key):
                    log(f"Module {spec.label}: using its cached environment ({key[:12]})")
                    return module_env.Environment(root, key)
                if module_env.ready(root, key):
                    log(f"Module {spec.label}: using its existing environment "
                        f"({key[:12]})")
                    return module_env.Environment(root, key)
                log(f"Module {spec.label}: building its environment ({key[:12]})")
                return module_env.build(spec, build, package_dir, root, log)
        except module_env.BuildError as exc:
            raise ModuleError(str(exc)) from exc
        except OSError as exc:
            raise ModuleError(
                f"Module {spec.label}: its environment could not be stored: {exc}") from exc


def _check_platform(runtime: dict, label: str) -> None:
    here = capabilities.platform_name()
    if here not in runtime.get("platforms", []):
        built = ", ".join(runtime.get("platforms", []))
        raise ModuleError(f"Module {label} is built for {built}. This runner is {here}.")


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
