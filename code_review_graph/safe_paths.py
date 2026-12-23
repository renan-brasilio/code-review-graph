"""Symlink-safe reads and writes for files inside a repository.

Repository content is untrusted: a cloned repo can commit ``.mcp.json``,
``.gitignore``, ``.cursor`` or ``.code-review-graph`` as symlinks that point
at files in the user's home directory. Following them would let the repo
redirect our writes (MCP configs, ignore files, databases) outside the
working tree.

Every helper here first validates the target with :func:`check_repo_path`,
which rejects the path when

* the target is not inside ``repo_root``, or uses ``..`` components,
* any existing path component between ``repo_root`` and the leaf (leaf
  included) is a symlink, or
* the resolved parent directory is outside ``repo_root.resolve()``.

``repo_root`` itself may be a symlink (e.g. ``/tmp`` on macOS); only the
components below it are checked.

Writes go to a temporary file in the same directory followed by
``os.replace``, which replaces a directory entry rather than following it.

While ``install`` is planning (see :mod:`install_plan`), a validated read or
write goes through the plan instead of the disk, so ``install --dry-run``
still writes nothing and a real install writes what it showed. The plan is
written later, after the install's question is answered, so each planned
write is registered with :meth:`install_plan.Plan.guard`: the path is
validated again at that point and written the same atomic way.

SQLite opens ``-wal``, ``-shm`` and ``-journal`` files next to a database by
name. :func:`check_sqlite_files` refuses a database when it, or one of those,
is a symlink.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path

from . import install_plan
from .errors import CodeReviewGraphError

#: The files SQLite opens next to ``<name>``: ``<name>-wal`` and ``<name>-shm``
#: in WAL mode, ``<name>-journal`` otherwise.
SQLITE_SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")

__all__ = [
    "SQLITE_SIDECAR_SUFFIXES",
    "UnsafeRepoPathError",
    "check_repo_path",
    "check_sqlite_files",
    "check_sqlite_sidecars",
    "safe_mkdir",
    "safe_read_text",
    "safe_write_text",
    "warn_refused",
]


class UnsafeRepoPathError(CodeReviewGraphError, OSError):
    """Raised when a repo-scoped path is a symlink or escapes the repo.

    A :class:`~code_review_graph.errors.CodeReviewGraphError`, so the CLI
    reports it as one ``Error:`` line and the MCP tools as ``status: error``.
    Also an ``OSError``, which it has been since before that base existed.
    """


def _relative_parts(repo_root: Path, target: Path) -> tuple[Path, tuple[str, ...]]:
    """Return ``(resolved_root, parts)`` for *target* relative to *repo_root*."""
    root_given = Path(repo_root)
    root_resolved = root_given.resolve()
    target = Path(target)
    if not target.is_absolute():
        rel = target
    else:
        rel = None
        for base in (root_given.absolute(), root_resolved):
            try:
                rel = target.relative_to(base)
                break
            except ValueError:
                continue
        if rel is None:
            raise UnsafeRepoPathError(
                f"{target} is outside the repository root {root_resolved}"
            )
    parts = rel.parts
    if any(part in ("..", "") for part in parts) or not parts:
        raise UnsafeRepoPathError(
            f"{target} is not a valid path inside the repository root {root_resolved}"
        )
    return root_resolved, parts


def check_repo_path(repo_root: Path, target: Path) -> Path:
    """Validate *target* as a symlink-free path inside *repo_root*.

    Returns the equivalent path under ``repo_root.resolve()``. Missing
    components are allowed (they will be created by the caller).

    Raises:
        UnsafeRepoPathError: if the path escapes the repo or any existing
            component below ``repo_root`` is a symlink.
    """
    root_resolved, parts = _relative_parts(repo_root, target)
    current = root_resolved
    for part in parts:
        current = current / part
        if current.is_symlink():
            raise UnsafeRepoPathError(
                f"refusing to use {current}: it is a symlink inside the repository"
            )
    parent_resolved = current.parent.resolve()
    if parent_resolved != root_resolved and root_resolved not in parent_resolved.parents:
        raise UnsafeRepoPathError(
            f"refusing to use {current}: its directory resolves outside "
            f"the repository root {root_resolved}"
        )
    return current


def check_sqlite_files(db_path: str | os.PathLike[str]) -> None:
    """Refuse a SQLite database when it, or a file SQLite opens beside it, is a symlink.

    A repository can commit ``graph.db-wal`` or ``memory.db-journal`` as a
    link to a file of the user's. A current SQLite will not open a link
    there and fails with a bare "unable to open database file"; an older one
    follows it and writes journal or WAL frames into the file it points to.
    Checking first gives one clear refusal on both, before anything is opened.

    Raises:
        UnsafeRepoPathError: naming the first link found.
    """
    db = Path(db_path)
    if db.is_symlink():
        raise UnsafeRepoPathError(
            f"refusing to use {db}: it is a symlink. Remove it and retry."
        )
    check_sqlite_sidecars(db)


def check_sqlite_sidecars(db_path: str | os.PathLike[str]) -> None:
    """Refuse a SQLite database when a file SQLite opens beside it is a symlink.

    The half of :func:`check_sqlite_files` that holds for any database,
    wherever its folder is: nothing legitimate links a ``-wal``, ``-shm`` or
    ``-journal`` file. The stores call it before they open a connection.

    Raises:
        UnsafeRepoPathError: naming the first link found.
    """
    db = Path(db_path)
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        sidecar = db.with_name(db.name + suffix)
        if sidecar.is_symlink():
            raise UnsafeRepoPathError(
                f"refusing to use {db}: {sidecar.name} is a symlink. "
                f"Remove {sidecar} and retry."
            )


def safe_mkdir(repo_root: Path, target: Path) -> Path:
    """Create directory *target* (and missing parents) inside *repo_root*.

    Each missing component is created without following symlinks, and the
    path is re-validated afterwards.
    """
    checked = check_repo_path(repo_root, target)
    root_resolved = Path(repo_root).resolve()
    current = root_resolved
    for part in checked.relative_to(root_resolved).parts:
        current = current / part
        try:
            os.mkdir(current)
        except FileExistsError:
            pass
        st = os.lstat(current)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise UnsafeRepoPathError(
                f"refusing to use {current}: not a real directory inside the repository"
            )
    return check_repo_path(repo_root, checked)


def safe_read_text(repo_root: Path, target: Path, *, encoding: str = "utf-8",
                   errors: str = "strict") -> str | None:
    """Read *target* inside *repo_root*; return ``None`` when it does not exist."""
    checked = check_repo_path(repo_root, target)
    if install_plan.active() is not None:
        if not install_plan.exists(checked):
            return None
        return install_plan.read_text(checked, encoding=encoding, errors=errors)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(checked, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if checked.is_symlink():
            raise UnsafeRepoPathError(
                f"refusing to read {checked}: it is a symlink inside the repository"
            ) from exc
        raise
    with os.fdopen(fd, "rb") as fh:
        data = fh.read()
    return data.decode(encoding, errors=errors)


def safe_write_text(repo_root: Path, target: Path, content: str, *,
                    encoding: str = "utf-8") -> Path:
    """Atomically write *content* to *target* inside *repo_root*.

    Missing parent directories are created with :func:`safe_mkdir`. The data
    is written to a temp file in the destination directory and moved into
    place with ``os.replace`` (which never follows a symlink at the leaf).
    An existing file's permission bits are preserved; new files get 0644.

    While ``install`` is planning, the write is held in the plan and made the
    same way when the plan is applied, after the path is validated again.
    """
    checked = check_repo_path(repo_root, target)
    plan = install_plan.active()
    if plan is not None:
        install_plan.write_text(checked, content, encoding=encoding)
        plan.guard(
            checked,
            check=lambda: check_repo_path(repo_root, checked),
            writer=lambda data: _replace_file(repo_root, checked, data),
        )
        return checked
    _replace_file(repo_root, checked, content.encode(encoding))
    return checked


def _replace_file(repo_root: Path, checked: Path, data: bytes) -> None:
    """Put *data* at the validated path *checked* without following a link."""
    check_repo_path(repo_root, checked)
    root_resolved = Path(repo_root).resolve()
    if checked.parent != root_resolved:
        safe_mkdir(repo_root, checked.parent)
    mode = 0o644
    try:
        st = os.lstat(checked)
        if stat.S_ISREG(st.st_mode):
            mode = stat.S_IMODE(st.st_mode)
    except FileNotFoundError:
        pass
    fd, tmp_name = tempfile.mkstemp(
        dir=str(checked.parent), prefix=f".{checked.name}.", suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        # Re-check right before the swap to narrow the window for a
        # component being swapped for a symlink.
        check_repo_path(repo_root, checked)
        os.replace(tmp_name, checked)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def warn_refused(exc: BaseException, what: str = "write") -> None:
    """Print a uniform warning for a refused repo-scoped path."""
    print(f"  WARNING: code-review-graph skipped {what}: {exc}", file=sys.stderr)
