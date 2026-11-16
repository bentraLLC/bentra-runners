"""What the runner gives a step so it can install its own tools without root.

The runner installs nothing for a workflow: steps do (`uv pip install`, `npm install -g`,
`uv tool install`). The image's root filesystem is read-only, so user-level install
locations under $HOME go on PATH and npm's global prefix moves there.
"""
from pathlib import Path

# Dependency file -> (what a step that installs it mentions, the step to add).
DEPENDENCY_FILES = {
    "requirements.txt": (
        ("requirements.txt",),
        "uv venv && uv pip install -r requirements.txt",
    ),
    "package.json": (("npm ", "pnpm ", "yarn "), "npm ci"),
}


def user_install_env(env: dict) -> dict:
    """Additions to a step's environment. Values the operator already set are kept."""
    home = env.get("HOME")
    if not home:
        return {}
    npm_prefix = env.get("NPM_CONFIG_PREFIX") or f"{home}/.npm-global"
    wanted = [f"{home}/.local/bin", f"{npm_prefix}/bin"]
    current = [part for part in env.get("PATH", "").split(":") if part]
    path = [part for part in wanted if part not in current] + current
    return {
        "PATH": ":".join(path),
        "NPM_CONFIG_PREFIX": npm_prefix,
        # The uv cache and a step's .venv are often on different volumes.
        "UV_LINK_MODE": env.get("UV_LINK_MODE") or "copy",
    }


def uninstalled_dependency_notices(run_dir: str, steps: list) -> list[str]:
    """One line per dependency file in the working directory that no run step mentions.
    Runners before 0.23.0 installed these files themselves."""
    scripts = [step["run"] for step in steps
               if isinstance(step, dict) and isinstance(step.get("run"), str)]
    notices = []
    for name, (mentions, command) in DEPENDENCY_FILES.items():
        if not _has_entries(Path(run_dir, name)):
            continue
        if any(mention in script for script in scripts for mention in mentions):
            continue
        notices.append(
            f"{name} is not installed automatically. Add a step that installs it, "
            f"for example: run: {command}"
        )
    return notices


def _has_entries(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if path.name != "requirements.txt":
        return bool(text.strip())
    return any(line.strip() and not line.strip().startswith("#") for line in text.splitlines())
