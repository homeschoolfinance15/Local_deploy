"""Every side effect box-manager has on the machine goes through a ``System``.

``root`` prefixes every absolute path (``/`` on a box; a temp dir in tests), and commands
go through a ``runner`` (``subprocess.run`` on a box; a recorder in tests). Nothing in
box-manager calls ``subprocess`` or writes outside ``root`` directly, so the whole install
chain is unit-testable on any machine without touching it.
"""

import contextlib
import errno
import grp
import os
import pwd
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path


class CommandError(Exception):
    def __init__(self, cmd: Sequence[str], returncode: int, output: str):
        self.cmd = list(cmd)
        self.returncode = returncode
        self.output = output.strip()
        tail = self.output.splitlines()[-1] if self.output else f"exit status {returncode}"
        super().__init__(f"{cmd[0]}: {tail}")


@dataclass
class Result:
    returncode: int
    stdout: str
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


Runner = Callable[[Sequence[str], str | None, float], Result]


def subprocess_runner(cmd: Sequence[str], input: str | None, timeout: float) -> Result:
    try:
        p = subprocess.run(
            list(cmd), input=input, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError:
        return Result(127, "", f"{cmd[0]}: command not found")
    except subprocess.TimeoutExpired:
        return Result(124, "", f"{cmd[0]}: timed out after {timeout:.0f}s")
    return Result(p.returncode, p.stdout, p.stderr)


class System:
    def __init__(self, root: Path = Path("/"), runner: Runner | None = None):
        self.root = Path(root)
        self.runner = runner or subprocess_runner
        self.is_real = self.root == Path("/")

    # ── paths & files ────────────────────────────────────────────────────────

    def path(self, p: str | Path) -> Path:
        """Absolute machine path → where it is under ``root``."""
        p = Path(p)
        return self.root / p.relative_to("/") if p.is_absolute() else self.root / p

    def exists(self, p: str | Path) -> bool:
        return self.path(p).exists()

    def read(self, p: str | Path) -> str | None:
        try:
            return self.path(p).read_text()
        except (FileNotFoundError, NotADirectoryError):
            return None

    def mkdir(self, p: str | Path, mode: int = 0o755, owner: str | None = None) -> None:
        """Create (or fix up) a directory. Refuses a symlink in its place: mode and owner
        are set through a file descriptor opened with ``O_NOFOLLOW``."""
        target = self.path(p)
        target.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, mode)
            if owner:
                self._fchown(fd, p, owner)
        finally:
            os.close(fd)

    def write(
        self, p: str | Path, content: str | bytes, mode: int = 0o644, owner: str | None = None
    ) -> bool:
        """Atomic write. Returns True if the content changed.

        Some targets live in directories other users can write to (``data/`` is owned by
        ``box``), so nothing here follows a symlink at ``p``: mode and owner are set on the
        temp file's descriptor before it's renamed into place, never by path afterwards."""
        target = self.path(p)
        data = content.encode() if isinstance(content, str) else content
        if self._unchanged(target, data, mode):
            if owner:
                self.chown(p, owner)  # lchown: a swapped-in symlink isn't followed
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fchmod(f.fileno(), mode)
                if owner:
                    self._fchown(f.fileno(), p, owner)
            os.replace(tmp, target)
        except OSError as e:
            Path(tmp).unlink(missing_ok=True)
            if e.errno != errno.EBUSY:
                raise
            # A bind-mounted file (containers mount /etc/hostname and /etc/hosts) can't be
            # replaced, only rewritten in place (never through a symlink).
            wfd = os.open(target, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW)
            with os.fdopen(wfd, "wb") as f:
                f.write(data)
                f.flush()
                os.fchmod(f.fileno(), mode)
                if owner:
                    self._fchown(f.fileno(), p, owner)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return True

    @staticmethod
    def _unchanged(target: Path, data: bytes, mode: int) -> bool:
        """Same content and mode in a plain file (not a symlink, not a hard link)."""
        try:
            st = os.lstat(target)
        except (FileNotFoundError, NotADirectoryError):
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != mode:
            return False
        try:
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return False
        with os.fdopen(fd, "rb") as f:
            return f.read() == data

    def remove(self, p: str | Path) -> bool:
        target = self.path(p)
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
            return True
        try:
            target.unlink()
            return True
        except FileNotFoundError:
            return False

    def chown(self, p: str | Path, owner: str) -> None:
        """``owner`` = "user" or "user:group". Never follows a symlink at ``p``. Only on a
        real machine (tests have no such users); recorded as a command in tests instead."""
        if not self.is_real:
            self.runner(["chown", owner, str(p)], None, 5)
            return
        uid, gid = _ids(owner)
        os.chown(self.path(p), uid, gid, follow_symlinks=False)

    def _fchown(self, fd: int, p: str | Path, owner: str) -> None:
        if not self.is_real:
            self.runner(["chown", owner, str(p)], None, 5)
            return
        os.fchown(fd, *_ids(owner))

    # ── files in directories another user owns (update backups, SPEC §11.3) ───
    # ``data/`` and everything under it belong to ``box``, which could swap any file or
    # directory there for a symlink. These walk every path component with ``O_NOFOLLOW``
    # (from ``root``), so root never reads or writes through a link ``box`` planted.

    def _dir_fd(self, p: str | Path) -> int:
        """An fd for directory ``p``, opened component by component without following
        symlinks. A missing component raises FileNotFoundError; a symlink (or a file) in the
        way raises NotADirectoryError / OSError(ELOOP)."""
        parts = Path(p).relative_to("/").parts if Path(p).is_absolute() else Path(p).parts
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = nfd
        except BaseException:
            os.close(fd)
            raise
        return fd

    def copy_out(self, src: str | Path, dest: str | Path, mode: int = 0o600) -> bool:
        """Copy the regular file ``src`` (possibly in a directory another user owns) to
        ``dest`` (in a root-only directory). False if ``src`` doesn't exist."""
        src = Path(src)
        try:
            dfd = self._dir_fd(src.parent)
        except FileNotFoundError:
            return False
        try:
            try:
                fd = os.open(src.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dfd)
            except FileNotFoundError:
                return False
        finally:
            os.close(dfd)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise OSError(errno.EINVAL, f"{src} is not a regular file")
            target = self.path(dest)
            target.parent.mkdir(parents=True, exist_ok=True)
            out_fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
            try:
                with os.fdopen(out_fd, "wb") as out:
                    os.fchmod(out.fileno(), mode)
                    shutil.copyfileobj(f, out, 1 << 20)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp, target)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        return True

    def copy_in(self, src: str | Path, dest: str | Path, mode: int, owner: str) -> None:
        """Copy root's file ``src`` to ``dest`` in a directory another user owns: the temp
        file is created and renamed relative to the directory's fd, so a symlink anywhere
        in ``dest``'s path makes this fail instead of writing elsewhere."""
        dest = Path(dest)
        dfd = self._dir_fd(dest.parent)
        tmp = f".{dest.name}.restore"
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(tmp, dir_fd=dfd)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600,
                         dir_fd=dfd)  # fmt: skip
            try:
                with os.fdopen(fd, "wb") as out, self.path(src).open("rb") as f:
                    shutil.copyfileobj(f, out, 1 << 20)
                    out.flush()
                    os.fchmod(out.fileno(), mode)
                    self._fchown(out.fileno(), dest, owner)
                    os.fsync(out.fileno())
                os.replace(tmp, dest.name, src_dir_fd=dfd, dst_dir_fd=dfd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp, dir_fd=dfd)
                raise
        finally:
            os.close(dfd)

    def unlink_in(self, p: str | Path) -> bool:
        """Remove ``p`` (a file or symlink, never followed) in a directory another user
        owns. False if it wasn't there."""
        p = Path(p)
        try:
            dfd = self._dir_fd(p.parent)
        except FileNotFoundError:
            return False
        try:
            os.unlink(p.name, dir_fd=dfd)
            return True
        except FileNotFoundError:
            return False
        finally:
            os.close(dfd)

    def symlink(self, link: str | Path, target: str | Path) -> None:
        """Point ``link`` at ``target`` atomically (the ``current →`` swap)."""
        link_path = self.path(link)
        link_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = link_path.with_name(f".{link_path.name}.new")
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(target)
        os.replace(tmp, link_path)

    # ── commands ─────────────────────────────────────────────────────────────

    def run(
        self, *cmd: str | Path, input: str | None = None, check: bool = True, timeout: float = 120
    ) -> Result:
        args = [str(c) for c in cmd]
        r = self.runner(args, input, timeout)
        if check and not r.ok:
            raise CommandError(args, r.returncode, (r.stderr or "") + (r.stdout or ""))
        return r

    def ok(self, *cmd: str | Path, timeout: float = 30) -> bool:
        return self.run(*cmd, check=False, timeout=timeout).ok

    def user_exists(self, name: str) -> bool:
        return self.ok("id", "-u", name)


def _ids(owner: str) -> tuple[int, int]:
    user, _, group = owner.partition(":")
    uid = pwd.getpwnam(user).pw_uid
    gid = grp.getgrnam(group).gr_gid if group else pwd.getpwnam(user).pw_gid
    return uid, gid
