"""Build a module version's environment: its Python (installed by uv when the image has no
match), its declared dependencies and whatever its ``setup`` script installs.

An environment is identified by a fingerprint of everything that decides its contents. It
is built once in its own directory and marked ready by writing ``metadata.json`` last; a
failed build leaves nothing behind.

The build sees an allowlisted environment plus only the run variables the module names in
``dependencies.env`` (a private package index, a token). Those values exist for the build
alone: its home and temp directories are thrown away, and an environment that still
contains one of the secret values is refused instead of kept.
"""
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import capabilities
import masking
from proc import kill_group

logger = logging.getLogger(__name__)

FORMAT_VERSION = 1
METADATA_NAME = "metadata.json"
ENVIRONMENT_DIR = "environment"
PREPARE_TIMEOUT = int(os.environ.get("BENTRA_MODULE_PREPARE_TIMEOUT", 900))
SETUP_SHELL = ("bash", "--noprofile", "--norc", "-eo", "pipefail", "-c")
MIN_SECRET_LENGTH = 4
SCAN_CHUNK = 1 << 20

# What a build inherits from the runner: the same allowlist an action gets, plus the
# package-manager settings an operator put on the pod.
PASSTHROUGH_ENV = (
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "CURL_CA_BUNDLE", "LD_LIBRARY_PATH",
)
PASSTHROUGH_PREFIXES = ("UV_", "PIP_", "NPM_CONFIG_", "npm_config_")
_URL_PASSWORD = re.compile(r"://[^/\s:@]*:([^/\s@]+)@")
# Names a module may not ask for: they would move the build out of its own directories or
# change what it runs. A private index (UV_INDEX_URL, NPM_CONFIG_REGISTRY) is not one.
RESERVED_NAMES = frozenset({
    "HOME", "TMPDIR", "PATH", "VIRTUAL_ENV", "ENV", "IFS", "SHELL", "NODE_OPTIONS",
    "NODE_PATH", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "UV_PROJECT_ENVIRONMENT",
    "UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "NPM_CONFIG_PREFIX", "NPM_CONFIG_CACHE",
    "NPM_CONFIG_USERCONFIG", "NPM_CONFIG_GLOBALCONFIG", "PIP_TARGET", "PIP_PREFIX",
    "PIP_CONFIG_FILE", "UV_CONFIG_FILE",
})
RESERVED_PREFIXES = ("BENTRA_", "BENTO_", "LD_", "DYLD_", "BASH_", "PYTHON")


def reserved(name: str) -> bool:
    return name in RESERVED_NAMES or name.startswith(RESERVED_PREFIXES)


class BuildError(RuntimeError):
    """The environment could not be built; the message is shown in the run."""


@dataclass(frozen=True)
class BuildContext:
    """What a job gives its module builds. ``variables`` are the run's variables by
    environment name; ``secret_names`` says which of them are secrets."""

    variables: dict = field(default_factory=dict)
    secret_names: frozenset = frozenset()
    workflow_id: str = ""


@dataclass(frozen=True)
class EnvironmentSpec:
    label: str
    sha256: str
    language: str
    runtime_version: str
    dependency_file: str
    setup: str
    env_names: tuple

    @classmethod
    def from_manifest(cls, label: str, sha256: str, manifest: dict) -> "EnvironmentSpec":
        runtime = manifest.get("runtime") or {}
        dependencies = manifest.get("dependencies") or {}
        names = dependencies.get("env") or []
        setup = manifest.get("setup")
        return cls(
            label=label,
            sha256=sha256,
            language=str(runtime.get("language", "")),
            runtime_version=str(runtime.get("version") or ""),
            dependency_file=str(dependencies.get("file") or ""),
            setup=setup if isinstance(setup, str) else "",
            env_names=tuple(str(name) for name in names if isinstance(name, str)),
        )

    @property
    def installs_something(self) -> bool:
        return bool(self.dependency_file or self.setup.strip())


@dataclass(frozen=True)
class Environment:
    """A ready environment: what an action's command and PATH are made from."""

    root: Path
    key: str

    @property
    def directory(self) -> Path:
        return self.root / ENVIRONMENT_DIR

    @property
    def python(self) -> str:
        return str(self.directory / "venv" / "bin" / "python")

    @property
    def node_modules(self) -> str:
        return str(self.directory / "node_modules")

    @property
    def path(self) -> tuple:
        return (str(self.directory / "venv" / "bin"), str(self.directory / "bin"),
                str(self.directory / "node_modules" / ".bin"))


def fingerprint(spec: EnvironmentSpec, context: BuildContext) -> dict:
    """Everything that decides an environment's contents. The package digest covers
    module.yaml, the dependency file, its lockfile and the setup script. A build that
    reads a workflow's variables belongs to that workflow alone."""
    return {
        "format": FORMAT_VERSION,
        "package": spec.sha256,
        "language": spec.language,
        "runtime": spec.runtime_version,
        "interpreter": _installed_interpreter(spec),
        "platform": capabilities.platform_name(),
        "runner": os.environ.get("RUNNER_VERSION", "dev"),
        "epoch": os.environ.get("BENTRA_CACHE_EPOCH", ""),
        "scope": f"workflow:{context.workflow_id}" if spec.env_names else "pool",
    }


def environment_key(print_: dict) -> str:
    return hashlib.sha256(json.dumps(print_, sort_keys=True).encode()).hexdigest()


def ready(root: Path, key: str) -> bool:
    """Whether ``root`` holds a finished environment for ``key``."""
    try:
        metadata = json.loads((root / METADATA_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(metadata, dict) and metadata.get("key") == key
            and (root / ENVIRONMENT_DIR).is_dir())


def build(spec: EnvironmentSpec, context: BuildContext, package_dir: str, root: Path,
          log) -> Environment:
    """Build the environment in ``root`` (emptied first). Raises BuildError and
    leaves nothing in ``root`` when anything fails."""
    if spec.env_names and not context.workflow_id:
        raise BuildError(f"Module {spec.label}: its build reads workflow variables, but "
                         "this job names no workflow.")
    print_ = fingerprint(spec, context)
    key = environment_key(print_)
    environment = Environment(root, key)
    shutil.rmtree(root, ignore_errors=True)
    scratch = Path(tempfile.mkdtemp(prefix="bentra_env_build_"))
    try:
        environment.directory.mkdir(parents=True)
        (environment.directory / "bin").mkdir()
        env = _build_env(spec, context, package_dir, environment, scratch, log)
        _install(spec, environment, package_dir, env, log)
        shutil.rmtree(scratch, ignore_errors=True)
        _refuse_persisted_credentials(spec, context, environment)
        _write_metadata(root, key, print_, spec)
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return environment


# -- the build -------------------------------------------------------------------------

def _build_env(spec, context, package_dir, environment, scratch: Path, log) -> dict:
    env = {name: value for name, value in os.environ.items()
           if name in PASSTHROUGH_ENV or name.startswith(PASSTHROUGH_PREFIXES)}
    directory = environment.directory
    for name in ("home", "tmp"):
        (scratch / name).mkdir(mode=0o700)
    env.update({
        "HOME": str(scratch / "home"),
        "TMPDIR": str(scratch / "tmp"),
        "PATH": ":".join(part for part in (*environment.path, env.get("PATH", "")) if part),
        "UV_PYTHON_INSTALL_DIR": str(directory / "python"),
        "UV_LINK_MODE": env.get("UV_LINK_MODE") or "copy",
        "UV_NO_PROGRESS": "1",
        "NPM_CONFIG_PREFIX": str(directory),
        "BENTRA_MODULE_DIR": package_dir,
        "BENTRA_ENV_DIR": str(directory),
    })
    # A build's download caches are its own: what one workflow's credentials fetched is
    # never read by another build.
    env.pop("NPM_CONFIG_CACHE", None)
    env["UV_CACHE_DIR"] = str(scratch / "uv-cache")
    env["npm_config_cache"] = str(scratch / "npm-cache")
    if spec.language == "python":
        env["VIRTUAL_ENV"] = str(directory / "venv")
    forwarded = _forwarded(spec, context)
    missing = [name for name in spec.env_names
               if name not in forwarded and not reserved(name)]
    refused = [name for name in spec.env_names if reserved(name)]
    env.update(forwarded)
    masking.add_active(
        password for value in forwarded.values() for password in _URL_PASSWORD.findall(value))
    if missing:
        log(f"Module {spec.label}: not set on this workflow: {', '.join(missing)}")
    if refused:
        log(f"Module {spec.label}: not passed to the build (reserved names): "
            f"{', '.join(refused)}")
    return env


def _forwarded(spec, context) -> dict:
    """The declared run variables the build receives, by name."""
    return {name: str(context.variables[name]) for name in spec.env_names
            if name in context.variables and not reserved(name)}


def _install(spec, environment, package_dir: str, env: dict, log) -> None:
    directory = environment.directory
    if spec.language == "python":
        uv = _require("uv", spec)
        venv = [uv, "venv", "--quiet", str(directory / "venv")]
        if spec.runtime_version:
            venv += ["--python", spec.runtime_version]
        _run(venv, spec, "creating the Python environment", env, log)
        if spec.dependency_file:
            log(f"Module {spec.label}: installing {spec.dependency_file}")
            _run([uv, "pip", "install", "-r", _inside(package_dir, spec.dependency_file, spec)],
                 spec, "installing dependencies", env, log, cwd=package_dir)
    elif spec.language == "node" and spec.dependency_file:
        npm = _require("npm", spec)
        source = Path(_inside(package_dir, spec.dependency_file, spec)).parent
        for name in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
            if (source / name).exists():
                shutil.copy(source / name, directory / name)
        log(f"Module {spec.label}: installing {spec.dependency_file}")
        _run([npm, "ci", "--omit=dev", "--no-audit", "--no-fund"], spec,
             "installing dependencies", env, log, cwd=str(directory))
    if spec.setup.strip():
        log(f"Module {spec.label}: running setup")
        _run([*SETUP_SHELL, spec.setup], spec, "setup", env, log, cwd=package_dir)


def _inside(package_dir: str, relative: str, spec) -> str:
    """``relative`` as a path inside the package, refusing one that leads out of it."""
    root = Path(package_dir).resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise BuildError(
            f"Module {spec.label}: dependency file {relative!r} is not a file in the module.")
    return str(path)


def _require(command: str, spec) -> str:
    path = shutil.which(command)
    if path is None:
        raise BuildError(
            f"Module {spec.label} needs {command} to build its environment, and this "
            "runner doesn't have it.")
    return path


def _run(command, spec, what: str, env: dict, log, cwd=None) -> None:
    """One build command, each line it prints going to the job log as it appears."""
    try:
        process = subprocess.Popen(
            command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", start_new_session=True,
        )
    except OSError as exc:
        raise BuildError(
            f"Module {spec.label}: could not start {command[0]}: {exc}") from exc
    pump = threading.Thread(target=_pump, args=(process.stdout, log), daemon=True)
    pump.start()
    try:
        process.wait(timeout=PREPARE_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        kill_group(process)
        raise BuildError(
            f"Module {spec.label}: {what} took longer than {PREPARE_TIMEOUT}s.") from exc
    finally:
        _kill_leftovers(process)
        pump.join(timeout=5)
    if process.returncode != 0:
        raise BuildError(f"Module {spec.label}: {what} failed "
                                f"(exit {process.returncode}).")


def _kill_leftovers(process) -> None:
    """Whatever the command left running in its process group still has the build's
    environment (and credentials): it does not outlive the command."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _pump(pipe, log) -> None:
    with pipe:
        for line in pipe:
            try:
                log(line.rstrip("\n"))
            except Exception:  # a log sink that fails must not block the build's pipe
                logger.debug("build output line dropped", exc_info=True)


# -- after the build -------------------------------------------------------------------

def _refuse_persisted_credentials(spec, context, environment) -> None:
    """Fail the build when a secret it was given is still in the environment's files."""
    needles = _secret_needles(spec, context)
    if not needles:
        return
    found = _file_containing(environment.directory, needles)
    if found:
        relative = os.path.relpath(found, environment.directory)
        raise BuildError(
            f"Module {spec.label}: a credential passed to the build was written into the "
            f"environment ({relative}). Environments are reused, so it was discarded. "
            "Pass credentials to the installer through its environment variables only.")


def _secret_needles(spec, context) -> list[bytes]:
    values = set()
    for name, value in _forwarded(spec, context).items():
        if name in context.secret_names:
            values.add(value)
        values.update(_URL_PASSWORD.findall(value))
    needles = set()
    for value in values:
        if len(value) < MIN_SECRET_LENGTH:
            continue
        raw = value.encode()
        # As written, and as config files and installers record it.
        needles.update({raw, quote(value, safe="").encode(),
                        json.dumps(value)[1:-1].encode(), base64.b64encode(raw)})
    return sorted(needles)


def _unreadable(error: OSError):
    raise BuildError(f"The environment could not be checked for credentials: {error}")


def _file_containing(directory: Path, needles: list[bytes]) -> str:
    overlap = max(len(needle) for needle in needles) - 1
    for folder, _dirs, files in os.walk(directory, onerror=_unreadable):
        for name in files:
            path = os.path.join(folder, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            if _contains(path, needles, overlap):
                return path
    return ""


def _contains(path: str, needles: list[bytes], overlap: int) -> bool:
    tail = b""
    try:
        with open(path, "rb") as handle:
            while chunk := handle.read(SCAN_CHUNK):
                window = tail + chunk
                if any(needle in window for needle in needles):
                    return True
                tail = window[-overlap:] if overlap else b""
    except OSError as exc:  # a file that can't be read can't be cleared
        _unreadable(exc)
    return False


def _write_metadata(root: Path, key: str, print_: dict, spec) -> None:
    """Written last: its presence is what makes the environment ready. Names only."""
    metadata = {
        "key": key,
        "fingerprint": print_,
        "module": spec.label,
        "variables": list(spec.env_names),
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    partial = root / (METADATA_NAME + ".partial")
    partial.write_text(json.dumps(metadata, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(partial, root / METADATA_NAME)


def _installed_interpreter(spec) -> str:
    """The version of the installed interpreter the build would use, "" when uv will
    download one (Python) or none is involved."""
    if spec.language not in ("python", "node"):
        return ""
    versions = capabilities.detect()["runtimes"].get(spec.language, [])
    matching = [version for version in versions
                if not spec.runtime_version
                or capabilities.satisfies(version, spec.runtime_version)]
    return max(matching, key=capabilities.version_key) if matching else ""
