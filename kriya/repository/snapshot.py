"""REPOSITORY: byte-exact file snapshots and raw-byte revision identity (full modularization, slice M1;
MODULE-CONTRACTS §11; FILE-INTEGRITY-CONTRACT-001).

Moved verbatim from kriya/workflow/file_integrity.py, which re-exports every name until P1 and keeps the one edit
engine (``apply_line_block_edits``/``mutate_snapshot``, GENERATION) and the verification tree binding (AUTHORITY):
``load_snapshot`` reads the raw bytes once (their SHA-256 is the revision, ``raw_digest``); the text view is strict
UTF-8 (with or without BOM) with one newline convention, proven lossless, else a typed refusal
(``UNSUPPORTED_TEXT_ENCODING`` / ``MIXED_NEWLINE_UNSUPPORTED`` / ``SYMLINK_TARGET_UNSUPPORTED``);
``FileSnapshot.encode`` writes text back in the file's own convention; ``require_unchanged`` refuses a source that
changed since it was authorized; the stat/content identities and ``untracked_repository_paths`` (Git's own
untracked-and-not-ignored listing) are what the verification tree binding compares. Every refusal is a
``FileIntegrityError`` whose message starts with its reason code.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from dataclasses import dataclass, replace
from typing import Optional, Sequence, Tuple

from kriya.config.environment import child_environment
from kriya.platform import git_argv, git_environment

UNSUPPORTED_TEXT_ENCODING = "UNSUPPORTED_TEXT_ENCODING"
MIXED_NEWLINE_UNSUPPORTED = "MIXED_NEWLINE_UNSUPPORTED"
SOURCE_CHANGED_SINCE_AUTHORIZATION = "SOURCE_CHANGED_SINCE_AUTHORIZATION"
SYMLINK_TARGET_UNSUPPORTED = "SYMLINK_TARGET_UNSUPPORTED"

UTF8_BOM = b"\xef\xbb\xbf"

LF, CRLF, NO_NEWLINE, MIXED = "lf", "crlf", "none", "mixed"


class FileIntegrityError(ValueError):
    """A typed refusal; ``str(error)`` is ``"<REASON_CODE>: <detail>"``."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


def raw_digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_raw_digest(path: str) -> str:
    """The revision of the file at ``path``: SHA-256 of its raw bytes, the
    digest of no bytes when it does not exist."""
    try:
        with open(path, "rb") as handle:
            return raw_digest(handle.read())
    except FileNotFoundError:
        return raw_digest(b"")


def display_text(data: bytes) -> str:
    """A human/scanner view of ``data``. Never mutation or revision
    authority: undecodable bytes are shown as U+FFFD, and every decision is
    taken on the raw bytes (``raw_digest``) instead."""
    return data.decode("utf-8", errors="replace")


def newline_style(data: bytes) -> str:
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    if crlf and lf:
        return MIXED
    if crlf:
        return CRLF
    return LF if lf else NO_NEWLINE


@dataclass(frozen=True)
class FileSnapshot:
    """One immutable read of a file: the raw bytes and what they are."""

    path: str
    exists: bool
    raw_bytes: bytes
    raw_sha256: str
    bom: bool
    newline: str
    has_final_newline: bool
    file_mode: Optional[int]
    is_symlink: bool
    encoding: Optional[str]
    encoding_error: Optional[str] = None

    @property
    def text(self) -> str:
        """The strict, LF-normalized text the edit engine works on."""
        self.require_mutable()
        body = self.raw_bytes[len(UTF8_BOM):] if self.bom else self.raw_bytes
        decoded = body.decode("utf-8")
        return decoded.replace("\r\n", "\n") if self.newline == CRLF else decoded

    def require_mutable(self) -> None:
        if self.is_symlink:
            raise FileIntegrityError(
                SYMLINK_TARGET_UNSUPPORTED,
                f"'{self.path}' is a symbolic link; Kriya does not replace a link with a regular file",
            )
        if self.encoding is None:
            raise FileIntegrityError(
                UNSUPPORTED_TEXT_ENCODING,
                f"'{self.path}' is not valid UTF-8 ({self.encoding_error}); the file is left untouched",
            )
        if self.newline == MIXED:
            raise FileIntegrityError(
                MIXED_NEWLINE_UNSUPPORTED,
                f"'{self.path}' mixes CRLF and LF line endings; the file is left untouched",
            )

    def encode(self, text: str) -> bytes:
        """``text`` as bytes in this file's own convention.

        For an existing file every line break of ``text`` (LF, or a CR LF the
        model wrote) is expressed in the file's convention - the only way the
        LF-based edit engine can keep a CRLF file CRLF; a lone CR is payload
        and kept. A file with no newline yet is written LF. A new file keeps
        the payload's own convention, and a payload mixing CR LF and LF there
        is refused rather than normalized."""
        if self.exists:
            body = text.replace("\r\n", "\n")
            if self.newline == CRLF:
                body = body.replace("\n", "\r\n")
        else:
            body = text
        data = (UTF8_BOM if self.bom else b"") + body.encode("utf-8")
        if newline_style(data) == MIXED:
            raise FileIntegrityError(
                MIXED_NEWLINE_UNSUPPORTED,
                f"the content for '{self.path}' mixes CRLF and LF line endings; it is refused, never normalized",
            )
        return data


def load_snapshot(path: str) -> FileSnapshot:
    """Read ``path`` once. A missing file is an empty, non-existent snapshot."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return FileSnapshot(
            path=path, exists=False, raw_bytes=b"", raw_sha256=raw_digest(b""), bom=False,
            newline=NO_NEWLINE, has_final_newline=False, file_mode=None, is_symlink=False,
            encoding="utf-8",
        )
    is_link = stat.S_ISLNK(info.st_mode)
    if is_link:
        # A link's identity is its target text; it is never read through.
        data = os.fsencode(os.readlink(path))
        return FileSnapshot(
            path=path, exists=True, raw_bytes=data, raw_sha256=raw_digest(data), bom=False,
            newline=NO_NEWLINE, has_final_newline=False, file_mode=stat.S_IMODE(info.st_mode),
            is_symlink=True, encoding=None, encoding_error="symbolic link",
        )
    with open(path, "rb") as handle:
        data = handle.read()
    bom = data.startswith(UTF8_BOM)
    encoding: Optional[str] = "utf-8-sig" if bom else "utf-8"
    error = None
    try:
        (data[len(UTF8_BOM):] if bom else data).decode("utf-8")
    except UnicodeDecodeError as decode_error:
        encoding, error = None, f"invalid byte at offset {decode_error.start}"
    snapshot = FileSnapshot(
        path=path, exists=True, raw_bytes=data, raw_sha256=raw_digest(data), bom=bom,
        newline=newline_style(data), has_final_newline=data.endswith(b"\n"),
        file_mode=stat.S_IMODE(info.st_mode), is_symlink=False,
        encoding=encoding, encoding_error=error,
    )
    if encoding is not None and snapshot.newline != MIXED and snapshot.encode(snapshot.text) != data:
        # The text view is proven lossless, never assumed: a file it cannot
        # reproduce byte for byte (a stray CR before a CRLF, say) is not
        # mutable text.
        return replace(snapshot, newline=MIXED)
    return snapshot


def read_shown_text(path: str) -> Tuple[str, str]:
    """(text, shown revision) of the file at ``path`` for a prompt or a
    context-freshness decision. The revision is the digest of the strict,
    LF-normalized text when the file is mutable text - equal to
    content_revision() of that text - else ``"raw:" + raw digest``, which
    no decoded view can ever equal. Raises FileNotFoundError when absent."""
    snapshot = load_snapshot(path)
    if not snapshot.exists:
        raise FileNotFoundError(path)
    try:
        text = snapshot.text
    except FileIntegrityError:
        return display_text(snapshot.raw_bytes), "raw:" + snapshot.raw_sha256
    return text, raw_digest(text.encode("utf-8"))


def require_unchanged(snapshot: FileSnapshot, authorized_digest: str) -> None:
    """Refuse a mutation whose source changed since it was authorized."""
    if snapshot.raw_sha256 != authorized_digest:
        raise FileIntegrityError(
            SOURCE_CHANGED_SINCE_AUTHORIZATION,
            f"'{snapshot.path}' changed since the mutation was authorized "
            f"({authorized_digest[:12]} -> {snapshot.raw_sha256[:12]}); no edit is applied",
        )


def _stat_identity(path: str) -> Optional[Tuple[int, int, int, int, int]]:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    return (info.st_mode, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _content_identity(path: str) -> Optional[str]:
    """What the tree holds at ``path``: absent (None), a link (its target),
    or a file (its permission bits and raw-byte digest)."""
    if not os.path.lexists(path):
        return None
    if os.path.islink(path):
        return "link:" + os.readlink(path)
    if os.path.isdir(path):
        return "dir"
    mode = stat.S_IMODE(os.lstat(path).st_mode)
    return f"{mode:o}:{file_raw_digest(path)}"


def untracked_repository_paths(root: str) -> frozenset:
    """Every file under ``root`` that Git neither tracks nor ignores (its own
    exclude semantics: .gitignore, info/exclude, core.excludesFile), Kriya's
    ``.kriya/`` state excluded. Not a Git work tree: none. A failing listing
    raises (fail closed)."""
    inside = subprocess.run(git_argv(["git", "rev-parse", "--is-inside-work-tree"]), cwd=root, capture_output=True, text=True, env=git_environment(child_environment()))
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return frozenset()
    result = subprocess.run(git_argv(["git", "ls-files", "--others", "--exclude-standard", "-z"]), cwd=root,
                            capture_output=True, env=git_environment(child_environment()))
    if result.returncode != 0:
        raise RuntimeError(f"git ls-files --others failed: {os.fsdecode(result.stderr).strip() or result.returncode}")
    return frozenset(path for path in (os.fsdecode(item) for item in result.stdout.split(b"\0") if item)
                     if path != ".kriya" and not path.startswith(".kriya/"))


def committed_head(root: str) -> Optional[Tuple[str, str]]:
    """SO-1R (MAVEN-DEPENDENCY-SEED-002): ``(commit, tree)`` of ``root``'s HEAD - the operator's committed base, whatever the work tree holds
    (Kriya never commits to a target repository, so HEAD is never candidate content). None when ``root`` is not a Git work tree with a HEAD
    or Git cannot answer. What a dependency seed is derived from and keyed by: the committed tree object, never the work tree."""
    env = git_environment(child_environment())
    done = subprocess.run(git_argv(["git", "rev-parse", "HEAD", "HEAD^{tree}"]), cwd=root, capture_output=True, text=True, env=env)
    lines = done.stdout.split() if done.returncode == 0 else []
    if len(lines) != 2 or not all(len(value) in (40, 64) for value in lines):
        return None
    return lines[0], lines[1]


def committed_path_exists(root: str, commit: str, relpath: str) -> bool:
    """Whether ``commit`` holds ``relpath`` (relative to ``root``, the operating root) - Git's own object lookup, never the work tree. SO-1R greenfield
    (owner ruling 2026-12-04, ruling 4): whether the committed base has a build definition a dependency seed can be derived from. False also when Git cannot
    answer: the caller then derives nothing from the committed base."""
    done = subprocess.run(git_argv(["git", "cat-file", "-e", f"{commit}:./{relpath}"]), cwd=root, capture_output=True, env=git_environment(child_environment()))
    return done.returncode == 0


def export_committed_tree(root: str, commit: str, destination: str) -> None:
    """SO-1R: ``commit``'s tracked tree, written by ``git archive`` | ``tar`` into the Kriya-owned ``destination`` - never a checkout, never the
    work tree. ``git archive`` can run repository-defined filters: refused (S19 P1d) exactly as the acceptance oracle's base export refuses them.
    Raises RuntimeError when the export does not complete."""
    from kriya.repository.git import refuse_repository_content_filters

    refuse_repository_content_filters(root, revisions=(commit,))
    archive = subprocess.Popen(git_argv(["git", "archive", "--format=tar", commit]), cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               env=git_environment(child_environment()))
    try:
        extract = subprocess.run(["tar", "-x", "-f", "-", "-C", destination], stdin=archive.stdout, capture_output=True, check=False)
    finally:
        if archive.stdout is not None:
            archive.stdout.close()
        archive_code = archive.wait()
    if archive_code != 0 or extract.returncode != 0:
        raise RuntimeError(f"committed-tree export failed (git archive {archive_code}, tar {extract.returncode})")


def ignored_repository_paths(root: str, relpaths: Sequence[str]) -> frozenset:
    """Which of ``relpaths`` Git's own exclude rules (.gitignore, info/exclude, core.excludesFile) ignore in the work tree at
    ``root``, decided by the path alone (``--no-index``): the answer is the repository's, also for a path that exists only in a
    copy of the tree. A failing check raises (fail closed)."""
    if not relpaths:
        return frozenset()
    payload = b"".join(os.fsencode(path) + b"\0" for path in relpaths)
    result = subprocess.run(git_argv(["git", "check-ignore", "--no-index", "-z", "--stdin"]), cwd=root, input=payload,
                            capture_output=True, env=git_environment(child_environment()))
    if result.returncode not in (0, 1):  # 0: some ignored, 1: none ignored
        raise RuntimeError(f"git check-ignore failed: {os.fsdecode(result.stderr).strip() or result.returncode}")
    return frozenset(os.fsdecode(item) for item in result.stdout.split(b"\0") if item)


def repository_paths_by_declaration(root: str) -> Tuple[frozenset, frozenset]:
    """W3-3 A2 follow-on: ``(tracked, untracked)`` from the ONE ``git ls-files`` listing that decides repository membership (``-t`` tags every entry: ``?`` is an
    untracked non-ignored path, anything else an indexed one), Kriya's ``.kriya/`` state excluded from both. Their union is exactly ``visible_repository_paths``;
    the split is Git's own declaration (committed or staged vs merely present), never a second scan. A failing or unparseable listing raises (fail closed)."""
    result = subprocess.run(git_argv(["git", "ls-files", "-t", "-z", "--cached", "--others", "--exclude-standard"]), cwd=root, capture_output=True, env=git_environment(child_environment()))
    if result.returncode != 0:
        raise RuntimeError(f"git ls-files failed: {os.fsdecode(result.stderr).strip() or result.returncode}")
    tracked, untracked = set(), set()
    for item in (os.fsdecode(raw) for raw in result.stdout.split(b"\0") if raw):
        if len(item) < 3 or item[1] != " ":
            raise RuntimeError(f"git ls-files -t returned an unparseable entry: {item!r}")
        path = item[2:]
        if path == ".kriya" or path.startswith(".kriya/"):
            continue
        (untracked if item[0] == "?" else tracked).add(path)
    return frozenset(tracked), frozenset(untracked)


def visible_repository_paths(root: str) -> frozenset:
    """Git's own view of the tree at ``root``: every tracked path and every untracked non-ignored one (its exclude semantics), Kriya's
    ``.kriya/`` state excluded. A failing listing raises (fail closed). The union of ``repository_paths_by_declaration``."""
    tracked, untracked = repository_paths_by_declaration(root)
    return tracked | untracked
