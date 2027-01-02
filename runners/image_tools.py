"""Make the Terraform / OpenTofu versions the image ships usable from a job's own,
writable directories.

The image is read-only and a job's home is empty, so tfenv and tofuenv are pointed at
config directories under $HOME, where they can install more. Linking the image's versions
into those directories means the ones already in the image are found there and never
downloaded again.

Python needs none of this: the image's interpreters are on PATH, where uv finds them
(uv does not accept linked entries in its own install directory).
"""
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

IMAGE_TFENV_DIR = "/opt/tfenv"
IMAGE_TOFUENV_DIR = "/opt/tofuenv"


def link_image_tools(env=None) -> int:
    """Link every image-provided tool version. Returns how many links were made; a
    directory that can't be written is skipped (the tool then downloads)."""
    env = os.environ if env is None else env
    made = sum(link_entries(source, target) for source, target in _pairs(env))
    for source, target in _pairs(env):
        copy_default_version(source.parent / "version", target.parent / "version")
    return made


def copy_default_version(source: Path, target: Path) -> None:
    """The image's default version (what plain `terraform` / `tofu` runs) carried into the
    job's own config directory, unless one is already selected there."""
    try:
        if source.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(source.read_text())
    except OSError as exc:
        logger.warning(f"Default version in {source} not carried into {target}: {exc}")


def _pairs(env) -> list[tuple[Path, Path]]:
    pairs = []
    for variable, image_dir in (("TFENV_CONFIG_DIR", IMAGE_TFENV_DIR),
                                ("TOFUENV_CONFIG_DIR", IMAGE_TOFUENV_DIR)):
        if env.get(variable):
            pairs.append((Path(image_dir, "versions"), Path(env[variable], "versions")))
    return pairs


def link_entries(source: Path, target: Path) -> int:
    """Give ``target`` a directory per version in ``source`` whose files link to the
    image's, unless that version is already there. The version itself has to be a real
    directory: tfenv and tofuenv don't list a linked one."""
    if not source.is_dir() or source.resolve() == target.resolve():
        return 0
    made = 0
    try:
        for version in sorted(source.iterdir()):
            folder = target / version.name
            if version.name.startswith(".") or not version.is_dir() or folder.exists():
                continue
            # Filled under another name first: a half-made folder is never taken for a version.
            staging = target / f".{version.name}.{os.getpid()}"
            staging.mkdir(parents=True, exist_ok=True)
            for entry in version.iterdir():
                link = staging / entry.name
                if not link.is_symlink():
                    link.symlink_to(entry)
            staging.rename(folder)
            made += 1
    except OSError as exc:
        logger.warning(f"Image tools under {source} not linked into {target}: {exc}")
    return made
