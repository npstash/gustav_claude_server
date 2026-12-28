"""The workspace root, the user roots and the workspace folders of the chats.

The user root of a user is the folder ``<root>/<user_id>``. A workspace is one folder directly
below a user root. The user root itself is not a workspace.
"""
from __future__ import annotations

import errno
import os
import re
import shutil
import stat
from pathlib import Path, PurePosixPath

USER_PATTERN = re.compile(r"[a-z0-9_-]{1,32}")     # a user ID: 1 to USER_ID_MAX characters
NAME_MAX_BYTES = 255                                # the longest folder name of the file systems of Linux


class WorkspaceError(ValueError):
    """The base class of the workspace errors."""


class WorkspaceRootError(WorkspaceError):
    """WORKSPACE_ROOT is not usable. The text gives the reason."""


class InvalidWorkspaceError(WorkspaceError):
    """The workspace path is not valid: nested, a symlink or outside the root. The API answers 400."""


class WorkspaceNotFoundError(WorkspaceError):
    """The user root or the workspace folder does not exist and the request has no force. The API answers 404."""


class InvalidUserError(WorkspaceError):
    """The user ID is not valid. The API answers 400."""


def _git_root(path: Path) -> Path | None:
    for folder in [path, *path.parents]:
        if (folder / ".git").exists():
            return folder
    return None


def system_root(start: Path) -> Path | None:
    """Give the folder of the system that holds ``start``, or None.

    It is the first folder upwards with ``.git`` or ``pyproject.toml``. The image has no
    ``.git``. There, ``pyproject.toml`` marks the folder of the system.
    """
    start = start.resolve()
    for folder in (start, *start.parents):
        if (folder / ".git").exists() or (folder / "pyproject.toml").is_file():
            return folder
    return None


OWN_CLONE = system_root(Path(__file__).resolve().parent)    # the clone of the system; tests change it


def _is_submodule(root: Path) -> bool:
    """A submodule has a .git file that points into the modules folder of its parent.

    The .git file of a worktree can also have a folder ``modules`` in its path. Thus a folder
    ``modules`` before the folder ``.git`` does not count.
    """
    marker = root / ".git"
    if not marker.is_file():
        return False
    try:
        text = marker.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        if not line.startswith("gitdir:"):
            continue
        parts = PurePosixPath(line[len("gitdir:"):].strip().replace("\\", "/")).parts
        if ".git" in parts:
            last = len(parts) - 1 - parts[::-1].index(".git")
            parts = parts[last + 1:]
        return "modules" in parts[:-1]
    return False


def check_root(path: str | Path) -> Path:
    """Give the resolved WORKSPACE_ROOT. Raise WorkspaceRootError if it is not usable.

    The root must be an existing folder. It must not be in the clone of the system.
    It must not be in a submodule.
    """
    root = Path(path).expanduser().resolve()
    if not root.is_dir():
        raise WorkspaceRootError(f"server.workspace_root is not a folder: {root}")
    own = OWN_CLONE
    if own is not None and (root == own or own in root.parents):
        raise WorkspaceRootError(f"server.workspace_root must not be in the clone of the system: {root}")
    repo = _git_root(root)
    if repo is not None and _is_submodule(repo):
        raise WorkspaceRootError(f"server.workspace_root must not be a submodule: {root}")
    return root


def check_user(user_id: str) -> str:
    """Give the user ID. Raise InvalidUserError if it is not 1 to 32 characters of a-z, 0-9, _ and -."""
    if not USER_PATTERN.fullmatch(user_id):
        raise InvalidUserError(f"the user ID is not valid: {user_id!r}")
    return user_id


def _valid_name(name: str) -> bool:
    """A folder name of a workspace: not empty, no first ".", no control character and no backslash."""
    return bool(name) and not name.startswith(".") and "\\" not in name and not any(
        ord(char) < 32 or ord(char) == 127 for char in name)


def _name(workspace: str) -> str:
    """Give the folder name of a workspace path. Raise InvalidWorkspaceError.

    ``x``, ``/x`` and ``./x`` give ``x``. The function removes or trims no other character.
    """
    if not workspace.strip():
        raise InvalidWorkspaceError("the workspace is empty")
    if "\\" in workspace or any(ord(char) < 32 or ord(char) == 127 for char in workspace):
        raise InvalidWorkspaceError(f"the workspace has a forbidden character: {workspace!r}")
    if workspace != workspace.strip():
        raise InvalidWorkspaceError(f"the workspace starts or ends with a space: {workspace!r}")
    name = workspace[2:] if workspace.startswith("./") else workspace[1:] if workspace.startswith("/") else workspace
    if name in ("", "."):
        raise InvalidWorkspaceError(f"the user root is not a workspace: {workspace!r}")
    if "/" in name:
        raise InvalidWorkspaceError(f"the workspace must be one folder below the user root: {workspace!r}")
    if name == "..":
        raise InvalidWorkspaceError(f"the workspace is outside the user root: {workspace!r}")
    if not _valid_name(name):
        raise InvalidWorkspaceError(f"the workspace name must not start with a dot: {workspace!r}")
    try:
        size = len(name.encode("utf-8"))
    except UnicodeEncodeError:
        raise InvalidWorkspaceError(f"the workspace name is not valid UTF-8: {workspace!r}") from None
    if size > NAME_MAX_BYTES:
        raise InvalidWorkspaceError(f"the workspace name is longer than {NAME_MAX_BYTES} bytes")
    return name


def _folder(*, parent: Path, name: str, force: bool, what: str) -> Path:
    """Give the folder ``parent/name``. With ``force``, make it if it does not exist.

    Raise InvalidWorkspaceError (400) or WorkspaceNotFoundError (404).
    """
    path = parent / name
    try:
        if path.is_symlink():
            raise InvalidWorkspaceError(f"the {what} is a symlink: {name!r}")
        if not path.exists():
            if not force:
                raise WorkspaceNotFoundError(f"the {what} does not exist: {path}")
            try:
                path.mkdir(exist_ok=True)
            except OSError as exc:
                if exc.errno == errno.ENAMETOOLONG:
                    raise
                raise WorkspaceNotFoundError(f"the {what} cannot be made: {path}: {exc}") from None
        if path.is_symlink() or path.resolve().parent != parent.resolve():
            raise InvalidWorkspaceError(f"the {what} resolves outside its parent folder: {name!r}")
        if not path.is_dir():
            raise InvalidWorkspaceError(f"the {what} is not a folder: {name!r}")
    except (OSError, ValueError) as exc:
        if isinstance(exc, WorkspaceError):
            raise
        raise InvalidWorkspaceError(f"the {what} is not a valid folder name: {exc}") from None
    return path


def resolve(root: Path, user_id: str, workspace: str, force: bool) -> tuple[str, Path]:
    """Give the relative form and the path of a workspace of a user.

    ``root`` is the result of check_root. ``x``, ``/x`` and ``./x`` give ``root/user/x``.
    ``/``, ``.`` and an empty text are not valid: the user root is not a workspace. With ``force``,
    make the user root and the workspace folder if they do not exist.
    Raise InvalidUserError (400), InvalidWorkspaceError (400) or WorkspaceNotFoundError (404).
    """
    check_user(user_id)
    name = _name(workspace)
    if not root.is_dir():
        raise WorkspaceNotFoundError(f"the workspace root does not exist: {root}")
    user_root = _folder(parent=root, name=user_id, force=force, what="user root")
    return name, _folder(parent=user_root, name=name, force=force, what="workspace folder")


def workspace_names(root: Path, user_id: str) -> list[str]:
    """Give the sorted names of the workspace folders of a user, also of a folder with no chat.

    ``root`` is the result of check_root. A user with no user root has no workspace. A symbolic link and
    a folder whose name is no workspace name are not in the list. Raise InvalidUserError or OSError.
    """
    user_root = root / check_user(user_id)
    if user_root.is_symlink() or not user_root.is_dir():
        return []
    found: list[str] = []
    with os.scandir(user_root) as entries:
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                continue
            try:
                found.append(_name(entry.name))
            except InvalidWorkspaceError:
                continue
    return sorted(found)


def is_below(root: Path, user_id: str, cwd: str) -> bool:
    """Tell if a working folder is the user root of the user or a folder at any level below it."""
    user_root = root / check_user(user_id)
    path = Path(os.path.normpath(cwd)) if cwd else None
    return path is not None and (path == user_root or user_root in path.parents)


def remove_user_root(root: Path, user_id: str) -> None:
    """Delete the user root with all its content. A missing folder is no error. Blocking file I/O.

    A symbolic link is removed; its target stays. Raise InvalidUserError or OSError.
    """
    user_root = root / check_user(user_id)
    if user_root.is_symlink():
        user_root.unlink()
        return
    if not user_root.exists():
        return
    # The content of a folder with no write permission cannot be deleted, e.g. a module cache of Go.
    _open_folder(user_root)
    for folder, children, _ in os.walk(user_root):
        for child in children:
            _open_folder(Path(folder, child))
    shutil.rmtree(user_root)


def _open_folder(path: Path) -> None:
    """Give the owner all permissions of the folder. Do not follow a symbolic link."""
    mode = path.lstat().st_mode
    if stat.S_ISDIR(mode) and mode & stat.S_IRWXU != stat.S_IRWXU:
        path.chmod(stat.S_IMODE(mode) | stat.S_IRWXU)


def relative(root: Path, cwd: str) -> tuple[str, str] | None:
    """Give the user and the workspace of the working folder of a chat.

    Give None if the folder is not exactly two levels below the root, or if its names are not a
    user ID and a workspace name.
    """
    if not cwd:
        return None
    path = Path(os.path.normpath(cwd))
    if path.parent.parent != root:
        return None
    user_id, name = path.parent.name, path.name
    if not USER_PATTERN.fullmatch(user_id) or not _valid_name(name):
        return None
    return user_id, name
