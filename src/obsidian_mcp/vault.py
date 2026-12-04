"""Safe, atomic access to the markdown files in an Obsidian vault.

Every path coming from a client goes through `Vault.resolve`, which:
- only allows relative paths that stay inside the vault (no `..`, no symlink escapes)
- refuses hidden files/folders (`.obsidian/`, `.trash/`, `.git/`, Headless state...)
- only allows `.md` notes (a missing extension is added)
- refuses names that would break sync on Windows/macOS/iOS or Obsidian links
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

_BAD_CHARS = re.compile(r'[\\:*?"<>|#^\[\]\x00-\x1f]')
_WINDOWS_RESERVED = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
# An update that leaves less than this fraction of the note is treated as a probable
# accident (the model dropped most of the note) unless explicitly allowed.
SHRINK_RATIO = 0.5
SHRINK_MIN_CHARS = 200


class VaultError(Exception):
    """A problem the client should see (bad path, missing note, conflict...)."""


@dataclass(frozen=True)
class NoteInfo:
    path: str
    title: str
    modified: str
    size: int

    def as_dict(self) -> dict:
        return {"path": self.path, "title": self.title, "modified": self.modified, "size": self.size}


def content_version(text: str) -> str:
    """Short content hash used for optimistic concurrency on updates."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, UTC).isoformat(timespec="seconds")


class Vault:
    def __init__(self, root: Path, max_note_bytes: int = 1_000_000):
        self.root = Path(root).resolve()
        self.max_note_bytes = max_note_bytes
        self._write_lock = threading.Lock()

    # ------------------------------------------------------------------ paths
    def normalize(self, path: str | None, *, note: bool) -> str:
        """Validate a client path and return it as a clean vault-relative POSIX path."""
        raw = (path or "").strip().replace("\\", "/").strip("/")
        if not raw:
            if note:
                raise VaultError("A note path is required, e.g. 'Projects/Plan.md'.")
            return ""
        if raw.startswith("~") or re.match(r"^[A-Za-z]:", raw):
            raise VaultError(f"Use a path relative to the vault root, not {path!r}.")
        parts = PurePosixPath(raw).parts
        for part in parts:
            if part in (".", ".."):
                raise VaultError(f"Path {path!r} must stay inside the vault.")
            if part.startswith("."):
                raise VaultError(f"Hidden files and folders are off limits: {path!r}.")
            if _BAD_CHARS.search(part) or part != part.strip() or part.endswith("."):
                raise VaultError(
                    f"Invalid name {part!r}: avoid \\ : * ? \" < > | # ^ [ ], "
                    "leading/trailing spaces and trailing dots."
                )
            if part.split(".")[0].lower() in _WINDOWS_RESERVED:
                raise VaultError(f"{part!r} is a reserved file name on Windows.")
        rel = "/".join(parts)
        if note:
            suffix = PurePosixPath(rel).suffix.lower()
            if suffix == "":
                rel += ".md"
            elif suffix != ".md":
                raise VaultError(f"Only markdown notes (.md) are supported, got {path!r}.")
        return rel

    def resolve(self, path: str | None, *, note: bool) -> tuple[str, Path]:
        rel = self.normalize(path, note=note)
        full = (self.root / rel).resolve()
        if full != self.root and not full.is_relative_to(self.root):
            raise VaultError(f"Path {path!r} must stay inside the vault.")
        return rel, full

    def _rel(self, full: Path) -> str:
        return full.relative_to(self.root).as_posix()

    # ------------------------------------------------------------------ reads
    def iter_notes(self, folder: str | None = None):
        """Yield (relative path, absolute path, stat) for every visible .md note."""
        _, base = self.resolve(folder, note=False)
        if not base.is_dir():
            raise VaultError(f"Folder not found: {folder!r}.")
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                if name.startswith(".") or not name.lower().endswith(".md"):
                    continue
                full = Path(dirpath) / name
                try:
                    st = full.stat()
                except FileNotFoundError:  # removed by sync mid-walk
                    continue
                yield self._rel(full), full, st

    def note_info(self, rel: str, st: os.stat_result) -> NoteInfo:
        return NoteInfo(rel, PurePosixPath(rel).stem, _iso(st.st_mtime), st.st_size)

    def list_notes(self, folder: str | None = None) -> list[NoteInfo]:
        notes = [self.note_info(rel, st) for rel, _, st in self.iter_notes(folder)]
        notes.sort(key=lambda n: n.modified, reverse=True)
        return notes

    def is_folder(self, path: str | None) -> bool:
        try:
            _, full = self.resolve(path, note=False)
        except VaultError:
            return False
        return full.is_dir()

    def note_exists(self, path: str) -> bool:
        try:
            _, full = self.resolve(path, note=True)
        except VaultError:
            return False
        return full.is_file()

    def read(self, path: str) -> dict:
        rel, full = self.resolve(path, note=True)
        if not full.is_file():
            raise VaultError(f"Note not found: {rel!r}.")
        text = full.read_text(encoding="utf-8", errors="replace")
        st = full.stat()
        return {
            "path": rel,
            "title": PurePosixPath(rel).stem,
            "modified": _iso(st.st_mtime),
            "version": content_version(text),
            "content": text,
        }

    # ----------------------------------------------------------------- writes
    def _check_size(self, content: str) -> None:
        if len(content.encode("utf-8")) > self.max_note_bytes:
            raise VaultError(f"Note is larger than the {self.max_note_bytes} byte limit.")

    @staticmethod
    def _atomic_write(full: Path, content: str) -> None:
        full.parent.mkdir(parents=True, exist_ok=True)
        # Keep the note's permissions (mkstemp would make it 0600); new notes get 0666 & ~umask.
        try:
            mode = full.stat().st_mode & 0o777
        except FileNotFoundError:
            umask = os.umask(0)
            os.umask(umask)
            mode = 0o666 & ~umask
        # Hidden temp name so neither Obsidian nor Headless ever picks up a half-written file.
        fd, tmp = tempfile.mkstemp(prefix=".mcp-tmp-", suffix=".md", dir=full.parent)
        try:
            os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, full)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def create(self, path: str, content: str) -> dict:
        rel, full = self.resolve(path, note=True)
        self._check_size(content)
        with self._write_lock:
            if full.exists():
                raise VaultError(
                    f"Note already exists: {rel!r}. Read it and use update_note to change it."
                )
            self._atomic_write(full, content)
        return {"path": rel, "version": content_version(content), "created": True}

    def update(
        self, path: str, content: str, version: str, allow_major_shrink: bool = False
    ) -> dict:
        rel, full = self.resolve(path, note=True)
        self._check_size(content)
        with self._write_lock:
            if not full.is_file():
                raise VaultError(f"Note not found: {rel!r}. Use create_note for new notes.")
            current = full.read_text(encoding="utf-8", errors="replace")
            current_version = content_version(current)
            if (version or "").strip() != current_version:
                raise VaultError(
                    f"Conflict: {rel!r} changed since you read it (your version {version!r}, "
                    f"current {current_version!r}). Read the note again and rewrite it from "
                    "the latest content."
                )
            if (
                not allow_major_shrink
                and len(current) >= SHRINK_MIN_CHARS
                and len(content) < len(current) * SHRINK_RATIO
            ):
                raise VaultError(
                    f"Refusing update: the new content is {len(content)} characters, less than "
                    f"half of the current {len(current)}. update_note replaces the WHOLE note, "
                    "so send the complete revised note. If removing most of it is intended, "
                    "retry with allow_major_shrink=true."
                )
            if content == current:
                return {"path": rel, "version": current_version, "updated": False}
            self._atomic_write(full, content)
        return {"path": rel, "version": content_version(content), "updated": True}

    def delete(self, path: str) -> dict:
        # Plain delete. Obsidian Sync does not sync hidden folders such as .trash/, so moving
        # the note there would strand it on this server. Sync keeps deleted files in its
        # version history, which is where a deleted note is restored from.
        rel, full = self.resolve(path, note=True)
        with self._write_lock:
            if not full.is_file():
                raise VaultError(f"Note not found: {rel!r}.")
            full.unlink()
            self._prune_empty_dirs(full.parent)
        return {"path": rel, "deleted": True}

    def _prune_empty_dirs(self, folder: Path) -> None:
        while folder != self.root and folder.is_relative_to(self.root):
            try:
                folder.rmdir()  # only succeeds when empty
            except OSError:
                return
            folder = folder.parent
