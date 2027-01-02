"""Moves finished work out of a worker's box. The worker may be hostile, so nothing here follows its links.

The work is packed once, inside the worker's own sandbox. Everyone after that reads the archive, so a process the
worker left behind cannot change what was checked, and no program outside a sandbox walks the worker's folder.
"""
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

from . import sandbox

MAX_BYTES = 1024 ** 3
MAX_FILES = 300_000
# Python calls these printable, but they show as nothing, and text can be hidden in them.
UNSEEN = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u3164\ufe00-\ufe0f\uffa0\U000e0000-\U000e0fff]")


class HandoverError(ValueError):
    """The work could not be moved safely."""


def archive_of(box: Path) -> Path:
    return box.with_suffix(box.suffix + ".tar")


def save(realm, box: Path, limit=MAX_BYTES, only=None):
    """Pack the box's work into one file beside the box, where the worker cannot write. `only` names the parts."""
    parts = [name for name in (only or ("work", "requests")) if os.path.lexists(box / name)]
    proc = sandbox.popen(realm, box, ["/usr/bin/tar", "-cf", "-", "--no-xattrs", "--no-mac-metadata",
                                      "--no-read-sparse", "-C", str(box), *parts],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    size, whole = 0, False
    part = box.with_suffix(box.suffix + ".part")  # a retry reads the archive name only once it is whole
    try:
        with open(part, "wb") as out:
            while block := proc.stdout.read(1 << 20):
                size += len(block)
                if size > limit:
                    raise HandoverError(f"the work is larger than {limit} bytes")
                out.write(block)
        if proc.wait() or not size:  # a packer that was cut off leaves a file that still looks complete
            raise HandoverError("the work could not be packed in full; was a file unreadable, or a socket left behind?")
        os.replace(part, archive_of(box))
        whole = True
    finally:
        proc.stdout.close()
        if not whole:
            proc.terminate()
            proc.wait()
            part.unlink(missing_ok=True)


def restore(archive: Path, part: str, dest: Path, skip=()):
    """Unpack one top folder of an archive into a new folder. Links come last and are never written through.
    If anything is wrong, the new folder is removed."""
    dest.mkdir(mode=0o700)
    files, links, size, skipped = {}, [], 0, set()
    try:
        with tarfile.open(archive, "r:") as tar:
            for count, item in enumerate(tar):
                if count >= MAX_FILES:
                    raise HandoverError("the work holds too many files")
                top, *rest = item.name.split("/")
                if top != part or set(rest) & set(skip) or (item.islnk() and item.linkname in skipped):
                    skipped.add(item.name)  # a second name for a skipped file is skipped too
                    continue
                if {"", ".", ".."} & set(rest) or (not rest and not item.isdir()) or item.issparse():
                    raise HandoverError(f"unsafe entry: {clean(item.name)[:200]}")
                target = dest.joinpath(*rest)
                if item.isdir():
                    target.mkdir(mode=0o700, exist_ok=True)
                elif item.issym():
                    links.append((target, item.linkname))
                elif item.isreg() or item.islnk():
                    source = item if item.isreg() else files.get(item.linkname)
                    if source is None:
                        raise HandoverError(f"broken link: {clean(item.name)[:200]}")
                    files[item.name], size = source, size + source.size
                    if size > MAX_BYTES:
                        raise HandoverError("the work is too large to unpack")
                    with open(target, "xb") as out:
                        shutil.copyfileobj(tar.extractfile(source), out)
                    target.chmod(0o700 if source.mode & 0o100 else 0o600)
        root = Path(os.path.realpath(dest))
        for target, goes_to in links:
            if os.path.realpath(target.parent) != os.path.normpath(root / target.parent.relative_to(dest)):
                raise HandoverError(f"a link inside a link: {clean(str(target))[-200:]}")
            os.symlink(goes_to, target)
    except BaseException as exc:
        shutil.rmtree(dest, ignore_errors=True)
        if isinstance(exc, (tarfile.TarError, OSError)):
            raise HandoverError(f"the work could not be unpacked: {exc}") from None
        raise


def read(archive: Path, name: str, limit: int) -> bytes:
    """One plain file from the archive, or nothing if it is not there."""
    try:
        with tarfile.open(archive, "r:") as tar:
            found = [item for item in tar if item.name == name]
            if not found:
                return b""
            item = found[0]
            if len(found) > 1 or not item.isreg() or item.size > limit:
                raise HandoverError(f"{name} must be one plain file of at most {limit} bytes")
            return tar.extractfile(item).read()
    except (tarfile.TarError, OSError) as exc:
        raise HandoverError(f"the work could not be read: {exc}") from None


def holds(archive: Path, top: str) -> bool:
    """Whether the archive has a folder of this name, so an archive of other parts is not taken for the work."""
    try:
        with tarfile.open(archive, "r:") as tar:
            return any(item.name.split("/")[0] == top for item in tar)
    except (tarfile.TarError, OSError):
        return False


def quiet_git(where, *args, **env) -> str:
    """Git with no config but the repo's own. That config can still run programs, so never use this on a repo that
    a worker made."""
    alone = {"PATH": os.environ["PATH"], "HOME": "/var/empty", "GIT_CONFIG_GLOBAL": "/dev/null",
             "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0"}
    done = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-C", str(where),
                           *args], env={**alone, **env}, capture_output=True, text=True, timeout=300)
    if done.returncode:
        raise HandoverError(f"git {args[0]} failed: {clean(done.stderr).strip()[-300:]}")
    return done.stdout.strip()


def clean(text: str) -> str:
    """Drop control and hidden characters, so text cannot drive the terminal or hide part of itself."""
    return "".join(c for c in text if c in "\n\t" or (c.isprintable() and not UNSEEN.match(c)))
