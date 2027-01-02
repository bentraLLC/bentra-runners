"""What this runner can execute: its platform and the language runtimes installed on it.

Reported to Bentra with every health report and checked before a module action runs, so a
missing runtime is an early, specific error instead of a failed step.
"""
import platform
import re
import shutil
import subprocess

MODULE_CONTRACT = 1
PYTHON_COMMANDS = ("python3", *(f"python3.{minor}" for minor in range(9, 16)))
_ARCHITECTURES = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
_VERSION = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_CONSTRAINT = re.compile(r"^(>=)?(\d+(?:\.\d+){0,2})$")

_detected: dict | None = None
_executables: dict = {}  # (language, version) -> executable path


def platform_name() -> str:
    """"<os>-<arch>" as binary modules name their builds, e.g. linux-amd64."""
    machine = platform.machine().lower()
    return f"{platform.system().lower()}-{_ARCHITECTURES.get(machine, machine)}"


def detect(refresh: bool = False) -> dict:
    """{"os", "arch", "module_contract", "runtimes": {language: [versions]}}. Probed once."""
    global _detected
    if _detected is None or refresh:
        _executables.clear()
        os_name, arch = platform_name().split("-", 1)
        runtimes = {
            "python": _probe("python", PYTHON_COMMANDS, ["-c", "import platform; "
                                                         "print(platform.python_version())"]),
            "node": _probe("node", ("node",), ["--version"]),
            "bash": _probe("bash", ("bash",), ["-c", "echo $BASH_VERSION"]),
        }
        _detected = {
            "os": os_name,
            "arch": arch,
            "module_contract": MODULE_CONTRACT,
            "runtimes": {language: found for language, found in runtimes.items() if found},
        }
    return _detected


def executable_for(language: str, constraint: str = "") -> str | None:
    """The newest installed ``language`` runtime satisfying ``constraint``, or None."""
    versions = detect()["runtimes"].get(language, [])
    matching = [v for v in versions if not constraint or satisfies(v, constraint)]
    if not matching:
        return None
    return _executables[(language, max(matching, key=_key))]


def satisfies(version: str, constraint: str) -> bool:
    """"3.12" matches any 3.12.x; ">=3.11" matches that version or newer."""
    match = _CONSTRAINT.match(constraint.strip())
    if match is None:
        return False
    wanted = _key(match.group(2))
    have = _key(version)
    if match.group(1):
        return have >= wanted
    return have[:len(match.group(2).split("."))] == wanted[:len(match.group(2).split("."))]


def describe() -> str:
    """"python 3.12.7, bash 5.2.21" for error messages."""
    runtimes = detect()["runtimes"]
    listed = [f"{language} {version}" for language, versions in runtimes.items()
              for version in versions]
    return ", ".join(listed) or "no runtimes"


def _probe(language: str, commands, arguments) -> list[str]:
    found = {}
    for command in commands:
        path = shutil.which(command)
        if not path:
            continue
        try:
            output = subprocess.run([path, *arguments], capture_output=True, text=True,
                                    timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        match = _VERSION.search(output)
        if match:
            version = ".".join(part for part in match.groups() if part is not None)
            found.setdefault(version, path)
    for version, path in found.items():
        _executables[(language, version)] = path
    return sorted(found, key=_key)


def version_key(version: str) -> tuple:
    return tuple(int(part) for part in version.split(".")[:3])


_key = version_key
