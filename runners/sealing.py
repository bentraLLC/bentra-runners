"""The sealed environment cache: module environments kept across jobs in a directory the
executor can read and never write.

Steps, builds and the runner's own job process share one uid, so anything they can write
could be changed by one job and run by the next. The sealed cache is written only by the
**keeper**, a container of its own (own uid, no token, runs no module or workflow code).
The executor mounts it read-only.

An environment gets in like this. Before a job's own process starts, the executor's
supervisor builds each missing environment in a child process, kills everything that child
left running, and only then asks the keeper to copy the result. The keeper has to know the
request comes from the supervisor at such a quiet moment and not from a step, which has the
same uid and can write the same files. Two locks in a directory only the keeper can write
say so:

* ``alive``: the supervisor holds it for its whole life.
* ``quiet``: the supervisor holds it whenever code it doesn't trust may be running, and lets
  go only after it has killed every other process and written its one request.

The keeper acts on a request only while it holds ``quiet`` and ``alive`` is held by someone
else: the supervisor is running and has let go on purpose. For that to mean anything the
supervisor must hold both locks before the first job ever runs (``Sealer.open`` at start-up:
a pod with a sealed cache does not take jobs without them), or a step could hold ``alive``
itself. A step can take neither lock from the supervisor (it is not dumpable and its
descriptors are not inherited), and files a step planted are removed before the request is
written. If the executor's container dies, so does every step in it: ``alive`` is free and
whatever is lying around is ignored. The lock files are on a volume of the pod's own, so
another pod sharing the cache can't touch them.

The cache is an optimisation. With no keeper, an empty cache or a rejected copy, the job
builds its environments itself, as it does without any of this.
"""
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import stat
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# Unset means no sealed cache: nothing is read from or offered to one.
SEALED_DIR = Path(os.environ["BENTRA_SEALED_CACHE"]) if os.environ.get(
    "BENTRA_SEALED_CACHE") else None
CONTROL_DIR = Path(os.environ.get("BENTRA_SEAL_CONTROL_DIR", "/seal-ctl"))
REQUEST_DIR = Path(os.environ.get("BENTRA_SEAL_REQUEST_DIR", "/seal"))
SOURCE_DIR = Path(os.environ.get("BENTRA_SEAL_SOURCE_DIR", "/workspace/modules/environments"))
ENV_MAX_BYTES = int(os.environ.get("BENTRA_SEALED_ENV_MAX_BYTES", 3 * 1024 ** 3))
ENV_MAX_ENTRIES = int(os.environ.get("BENTRA_SEALED_ENV_MAX_ENTRIES", 300_000))
CACHE_BYTES = int(os.environ.get("BENTRA_SEALED_CACHE_BYTES", 6 * 1024 ** 3))
SEAL_TIMEOUT = int(os.environ.get("BENTRA_SEAL_TIMEOUT", 600))
KEEPER_WAIT_SECONDS = int(os.environ.get("BENTRA_SEAL_KEEPER_WAIT", 180))
LOCK_TIMEOUT = SEAL_TIMEOUT + 60

ENVIRONMENTS = "environments"
ALIVE, QUIET, HEARTBEAT, ACKS = "alive", "quiet", "heartbeat", "acks"
REQUEST_FILE, SEALED_FILE, METADATA_FILE = "request.json", "sealed.json", "metadata.json"
SEALED, REJECTED = "sealed", "rejected"
KEEPER_STALE_SECONDS = 20
POLL_SECONDS = 0.2
MAX_REQUEST_BYTES = 1024
_KEY = re.compile(r"^[0-9a-f]{64}$")
_NONCE = re.compile(r"^[0-9a-f]{32}$")


class SealError(RuntimeError):
    """The executor can't keep the sealed cache's locks: it must not run another job."""


def pod_name() -> str:
    """Tells one pod's unfinished copies from another's on a shared cache volume."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", os.environ.get("HOSTNAME") or "local")


def environments_dir(sealed_dir: Path | None = None) -> Path | None:
    sealed_dir = sealed_dir or SEALED_DIR
    return sealed_dir / ENVIRONMENTS if sealed_dir else None


def readable_only(directory: Path | None) -> bool:
    """Whether the sealed cache can be trusted from here: it is, exactly when this process
    could not have written it."""
    return bool(directory) and directory.is_dir() and not os.access(directory, os.W_OK)


def _try_lock(fd: int, shared: bool = False) -> bool:
    try:
        fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _lock(fd: int, seconds: float, sleep=time.sleep) -> None:
    """Take an exclusive lock or raise SealError: never wait on it for ever."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            if _try_lock(fd):
                return
        except OSError as exc:  # a filesystem without flock
            raise SealError(f"the sealed cache's locks can't be used: {exc}") from exc
        if time.monotonic() >= deadline:
            raise SealError("the sealed cache's lock was not released in time")
        sleep(POLL_SECONDS)


def _open_lock(path: Path) -> int:
    return os.open(path, os.O_RDONLY | os.O_NOFOLLOW)  # not inheritable (PEP 446)


def hold_shared(sealed_root: Path) -> int | None:
    """Mark a sealed environment as in use: the keeper won't evict it while the returned
    descriptor is open. None when it can't be marked (it is used anyway)."""
    try:
        fd = _open_lock(sealed_root / SEALED_FILE)
    except OSError:
        return None
    try:
        if _try_lock(fd, shared=True):
            return fd
    except OSError:
        pass
    os.close(fd)
    return None


# -- the executor's side -----------------------------------------------------------------

class Sealer:
    """The supervisor's end. ``open`` returns None when there is no keeper to talk to."""

    def __init__(self, control: Path, request_dir: Path, alive_fd: int, quiet_fd: int,
                 sleep=time.sleep):
        self._control, self._requests = control, request_dir
        self._alive, self._quiet = alive_fd, quiet_fd
        self._sleep = sleep

    @classmethod
    def open(cls, control: Path = CONTROL_DIR, request_dir: Path = REQUEST_DIR,
             wait: float = KEEPER_WAIT_SECONDS, sleep=time.sleep) -> "Sealer":
        """Take both locks, waiting for the keeper to have made them. Call it before the
        first job, when nothing untrusted has run yet. Raises SealError: without the locks
        the executor must not take a job, because a step could then hold them itself."""
        deadline = time.monotonic() + wait
        while not (keeper_alive(control) and request_dir.is_dir()):
            if time.monotonic() >= deadline:
                raise SealError("the cache container did not start")
            sleep(POLL_SECONDS)
        try:
            alive, quiet = _open_lock(control / ALIVE), _open_lock(control / QUIET)
        except OSError as exc:
            raise SealError(f"the sealed cache's locks can't be opened: {exc}") from exc
        _lock(alive, LOCK_TIMEOUT, sleep)
        _lock(quiet, LOCK_TIMEOUT, sleep)
        return cls(control, request_dir, alive, quiet, sleep)

    def seal(self, key: str, source: Path) -> bool:
        """Ask the keeper to copy the environment built for ``key``. Call it only after
        every other process is dead. True when the keeper sealed it."""
        if not keeper_alive(self._control):
            return False
        nonce = secrets.token_hex(16)
        try:
            _clear(self._requests)
            _open_up(source)
            _write(self._requests / REQUEST_FILE, json.dumps({"nonce": nonce, "key": key}))
        except OSError as exc:
            logger.warning("Environment %s not offered to the cache: %s", key[:12], exc)
            return False
        fcntl.flock(self._quiet, fcntl.LOCK_UN)
        try:
            answer = self._wait_for(nonce)
        finally:
            # The keeper lets go when it is done. If it never does, SealError ends the
            # executor: it must not run a job without this lock.
            _lock(self._quiet, LOCK_TIMEOUT, self._sleep)
            _clear(self._requests)
        return answer == SEALED

    def _wait_for(self, nonce: str) -> str:
        deadline = time.monotonic() + SEAL_TIMEOUT
        ack = self._control / ACKS / nonce
        while time.monotonic() < deadline:
            try:
                return ack.read_text(encoding="utf-8")[:64].split(":", 1)[0]
            except OSError:
                pass
            if not keeper_alive(self._control):
                return ""
            self._sleep(POLL_SECONDS)
        return ""


def keeper_alive(control: Path) -> bool:
    try:
        return time.time() - (control / HEARTBEAT).stat().st_mtime < KEEPER_STALE_SECONDS
    except OSError:
        return False


def _clear(directory: Path) -> None:
    for entry in os.scandir(directory):
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path)
        else:
            os.unlink(entry.path)


def _write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)


def _open_up(source: Path) -> None:
    """Let the keeper (another uid) read everything in the tree."""
    for folder, dirs, files in os.walk(source):
        os.chmod(folder, os.stat(folder).st_mode | 0o055)
        for name in files:
            path = os.path.join(folder, name)
            if not os.path.islink(path):
                os.chmod(path, os.stat(path).st_mode | 0o044)


# -- the keeper --------------------------------------------------------------------------

class SealRejected(RuntimeError):
    """The offered environment is not stored; the message goes to the keeper's log."""


class Keeper:
    def __init__(self, sealed_dir: Path, control: Path = CONTROL_DIR,
                 request_dir: Path = REQUEST_DIR, source_dir: Path = SOURCE_DIR,
                 pod: str | None = None):
        self._sealed, self._requests, self._source = sealed_dir, request_dir, source_dir
        self._environments = environments_dir(sealed_dir)
        self._control = control
        self._pod = pod or pod_name()
        self._alive = self._quiet = None
        self._handled = ""

    def start(self) -> None:
        self._environments.mkdir(mode=0o755, parents=True, exist_ok=True)
        (self._control / ACKS).mkdir(mode=0o755, parents=True, exist_ok=True)
        for name in (ALIVE, QUIET):
            (self._control / name).touch(mode=0o644)
        for ack in (self._control / ACKS).iterdir():
            ack.unlink()
        for leftover in self._environments.iterdir():  # this pod's own unfinished work
            if leftover.name.startswith(".") and leftover.name.endswith(f"-{self._pod}"):
                shutil.rmtree(leftover, ignore_errors=True)
        self._alive = _open_lock(self._control / ALIVE)
        self._quiet = _open_lock(self._control / QUIET)
        self.beat()

    def beat(self) -> None:
        (self._control / HEARTBEAT).touch(mode=0o644)

    def run_forever(self, stop=lambda: False, sleep=time.sleep) -> None:
        self.start()
        while not stop():
            self.beat()
            self.step()
            sleep(POLL_SECONDS)

    def step(self) -> None:
        """Handle a request if the supervisor has let go of ``quiet`` on purpose."""
        if not _try_lock(self._quiet):
            return
        try:
            if _try_lock(self._alive):  # no supervisor: nothing here can be trusted
                fcntl.flock(self._alive, fcntl.LOCK_UN)
                return
            request = self._request()
            if request and request["nonce"] != self._handled:
                self._handled = request["nonce"]
                self._answer(request)
                self._evict()
        finally:
            fcntl.flock(self._quiet, fcntl.LOCK_UN)

    def _request(self) -> dict | None:
        try:
            fd = os.open(self._requests / REQUEST_FILE,
                         os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            request = json.loads(os.read(fd, MAX_REQUEST_BYTES))
        except (OSError, ValueError):
            return None
        finally:
            os.close(fd)
        if (isinstance(request, dict) and _NONCE.match(str(request.get("nonce", "")))
                and _KEY.match(str(request.get("key", "")))):
            return request
        return None

    def _answer(self, request: dict) -> None:
        key = request["key"]
        try:
            self._seal(key)
            answer = SEALED
            logger.info("Sealed environment %s", key[:12])
        except SealRejected as exc:
            answer = f"{REJECTED}: {exc}"
            logger.warning("Environment %s not sealed: %s", key[:12], exc)
        except OSError as exc:
            answer = f"{REJECTED}: {exc.__class__.__name__}"
            logger.warning("Environment %s not sealed: %s", key[:12], exc)
        acks = self._control / ACKS
        for old in acks.iterdir():
            old.unlink()
        (acks / request["nonce"]).write_text(answer[:200], encoding="utf-8")

    def _seal(self, key: str) -> None:
        final = self._environments / key
        if final.exists():
            return  # another pod got there first: same key, same contents
        source = self._source / key
        if not stat.S_ISDIR(os.lstat(source).st_mode):
            raise SealRejected("the environment is not a directory")
        if os.path.lexists(source / SEALED_FILE):
            raise SealRejected(f"it already holds a {SEALED_FILE}")
        staging = self._environments / f".partial-{key}-{self._pod}"
        shutil.rmtree(staging, ignore_errors=True)
        self._evict(reserve=ENV_MAX_BYTES)  # room for the copy before it is made
        try:
            copied = copy_tree(source, staging, ENV_MAX_BYTES, ENV_MAX_ENTRIES)
            if not _metadata_matches(staging, key):
                raise SealRejected("its metadata is for another environment")
            _write(staging / SEALED_FILE,
                   json.dumps({"key": key, "bytes": copied, "sealed_at": time.time()}))
            os.rename(staging, final)
        except OSError as exc:
            if final.exists():  # lost the race to another pod's keeper
                return
            raise SealRejected(str(exc)) from exc
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    def _evict(self, reserve: int = 0) -> None:
        """Drop the oldest environments past the size limit (less ``reserve``), never one
        a job has open."""
        entries = []
        for folder in self._environments.iterdir():
            if folder.name.startswith("."):
                continue
            try:
                info = json.loads((folder / SEALED_FILE).read_text(encoding="utf-8"))
                entries.append((float(info["sealed_at"]), int(info["bytes"]), folder))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        total = sum(size for _at, size, _folder in entries)
        limit = max(CACHE_BYTES - reserve, 0)
        for _at, size, folder in sorted(entries, key=lambda entry: entry[0]):
            if total <= limit:
                return
            if self._remove(folder):
                total -= size

    def _remove(self, folder: Path) -> bool:
        try:
            fd = _open_lock(folder / SEALED_FILE)
        except OSError:
            return False
        try:
            if not _try_lock(fd):
                return False  # in use
            trash = folder.with_name(f".trash-{folder.name}-{self._pod}")
            os.rename(folder, trash)
        except OSError:
            return False
        finally:
            os.close(fd)
        shutil.rmtree(trash, ignore_errors=True)
        logger.info("Evicted environment %s", folder.name[:12])
        return True


def _metadata_matches(root: Path, key: str) -> bool:
    try:
        if not stat.S_ISREG(os.lstat(root / METADATA_FILE).st_mode):
            return False
        metadata = json.loads((root / METADATA_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(metadata, dict) and metadata.get("key") == key


def copy_tree(source: Path, target: Path, max_bytes: int,
              max_entries: int = ENV_MAX_ENTRIES) -> int:
    """Copy a tree someone else made: directories, regular files and links only, links
    copied as links and never followed, no special modes. Returns the bytes copied."""
    copied = entries_seen = 0
    os.mkdir(target, 0o755)
    pending = [(source, target)]
    while pending:
        from_dir, to_dir = pending.pop()
        with os.scandir(from_dir) as entries:
            for entry in entries:
                entries_seen += 1
                if entries_seen > max_entries:
                    raise SealRejected("the environment has more files than the cache allows")
                destination = to_dir / entry.name
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    os.symlink(os.readlink(entry.path), destination)
                elif stat.S_ISDIR(info.st_mode):
                    os.mkdir(destination, 0o755)
                    pending.append((Path(entry.path), destination))
                elif stat.S_ISREG(info.st_mode):
                    copied += info.st_size
                    if copied > max_bytes:
                        raise SealRejected("the environment is larger than the cache allows")
                    _copy_file(entry.path, destination, info.st_mode)
                else:
                    raise SealRejected(f"{entry.name} is not a file, directory or link")
    return copied


def _copy_file(source: str, destination: Path, mode: int) -> None:
    executable = 0o755 if mode & 0o111 else 0o644
    in_fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        out_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, executable)
        try:
            with os.fdopen(in_fd, "rb", closefd=False) as reader, \
                    os.fdopen(out_fd, "wb", closefd=False) as writer:
                shutil.copyfileobj(reader, writer, 1 << 20)
            os.fchmod(out_fd, executable)
        finally:
            os.close(out_fd)
    finally:
        os.close(in_fd)
