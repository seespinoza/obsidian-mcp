"""The four MCP tools: one per CRUD operation.

There is intentionally no append/patch/find-replace tool. Any change to a note is a full
rewrite through update_note, so the model integrates new material into the note instead of
bolting disconnected sections onto it.
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .search import SearchIndex
from .sync import SyncManager
from .vault import Vault, VaultError

audit = logging.getLogger("obsidian_mcp.audit")

READ_DESCRIPTION = """Read from the Obsidian vault. One tool, three modes:
- path to a note (e.g. "Projects/Plan.md"; ".md" optional): returns the full note content
  and its `version`. Keep the version; update_note requires it.
- path to a folder, or no path: lists the notes in it (recursive), newest first.
- query: full-text search (all words must match), optionally limited to the folder in
  `path`. Returns matching notes with snippets.
Always read a note in full before updating it."""

CREATE_DESCRIPTION = """Create a NEW note at `path` (".md" optional; missing folders are created).
Fails if the note already exists (then read it and use update_note).
Write a complete, cohesive note: markdown, optional YAML frontmatter at the top,
Obsidian [[wikilinks]] welcome. Don't create placeholder or stub notes."""

UPDATE_DESCRIPTION = """Replace the ENTIRE content of an existing note with `content`.
There is no append or partial edit: to change anything, read the note first, then send
back the complete revised note.

How to revise:
- Integrate new information where it belongs, in the note's existing voice, structure and
  formatting. Rework surrounding sentences and headings so the note reads as one cohesive
  piece.
- Don't tack a disconnected section onto the end or drop an unrelated block into the middle.
- Keep everything that should not change exactly as it is, including frontmatter and links.

`version` must be the version from your latest read_note of this note. If the note changed
since then, the update is rejected: read it again and redo the rewrite from the latest text.
Updates that would remove more than half of a substantial note are rejected unless
allow_major_shrink is true; only set it when the user really wants most of the note gone."""

DELETE_DESCRIPTION = """Delete a note. It disappears from all devices synced with Obsidian
Sync. It can be restored from Obsidian Sync's version history (deleted files).
Only delete when the user asked for it."""


def register_tools(mcp: FastMCP, vault: Vault, index: SearchIndex, sync: SyncManager,
                   max_list_entries: int = 500) -> None:
    def ensure_ready() -> None:
        if not sync.ready:
            raise ToolError("The vault is still syncing from Obsidian Sync. Try again shortly.")

    def fail(exc: VaultError) -> ToolError:
        return ToolError(str(exc))

    @mcp.tool(
        description=READ_DESCRIPTION,
        annotations=ToolAnnotations(title="Read notes", readOnlyHint=True, openWorldHint=False),
    )
    def read_note(
        path: Annotated[
            str | None,
            Field(description="Note path, or folder path to list/scope a search. Omit for the whole vault."),
        ] = None,
        query: Annotated[str | None, Field(description="Search words. Omit to read a note or list a folder.")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="Max search results.")] = 20,
    ) -> dict:
        ensure_ready()
        try:
            if query and query.strip():
                folder = path if path and vault.is_folder(path) else None
                if path and folder is None:
                    raise VaultError(f"Folder not found: {path!r}.")
                results = index.search(query, folder=folder, limit=limit)
                return {"mode": "search", "query": query, "folder": folder or "", "results": results}
            # A note wins over a same-named folder ("Projects.md" vs "Projects/").
            if path and (vault.note_exists(path) or not vault.is_folder(path)):
                return {"mode": "note", **vault.read(path)}
            notes = vault.list_notes(path)
            shown = notes[:max_list_entries]
            return {
                "mode": "list",
                "folder": vault.normalize(path, note=False),
                "count": len(notes),
                "truncated": len(notes) > len(shown),
                "notes": [n.as_dict() for n in shown],
            }
        except VaultError as exc:
            raise fail(exc) from exc

    @mcp.tool(
        description=CREATE_DESCRIPTION,
        annotations=ToolAnnotations(title="Create note", readOnlyHint=False,
                                    destructiveHint=False, idempotentHint=False,
                                    openWorldHint=False),
    )
    def create_note(
        path: Annotated[str, Field(description="Path of the new note, e.g. 'Ideas/Garden.md'.")],
        content: Annotated[str, Field(description="Full markdown content of the note.")],
    ) -> dict:
        ensure_ready()
        try:
            result = vault.create(path, content)
        except VaultError as exc:
            raise fail(exc) from exc
        sync.notify_write()
        audit.info("create %s -> %s", result["path"], result["version"])
        return result

    @mcp.tool(
        description=UPDATE_DESCRIPTION,
        annotations=ToolAnnotations(title="Rewrite note", readOnlyHint=False,
                                    destructiveHint=True, idempotentHint=True,
                                    openWorldHint=False),
    )
    def update_note(
        path: Annotated[str, Field(description="Path of the existing note.")],
        content: Annotated[str, Field(description="The COMPLETE new content of the note.")],
        version: Annotated[str, Field(description="`version` from your latest read_note of this note.")],
        allow_major_shrink: Annotated[bool, Field(description="Allow removing more than half of the note.")] = False,
    ) -> dict:
        ensure_ready()
        try:
            result = vault.update(path, content, version, allow_major_shrink)
        except VaultError as exc:
            raise fail(exc) from exc
        if result["updated"]:
            sync.notify_write()
            audit.info("update %s %s -> %s", result["path"], version, result["version"])
        return result

    @mcp.tool(
        description=DELETE_DESCRIPTION,
        annotations=ToolAnnotations(title="Delete note", readOnlyHint=False,
                                    destructiveHint=True, idempotentHint=False,
                                    openWorldHint=False),
    )
    def delete_note(
        path: Annotated[str, Field(description="Path of the note to delete.")],
    ) -> dict:
        ensure_ready()
        try:
            result = vault.delete(path)
        except VaultError as exc:
            raise fail(exc) from exc
        sync.notify_write()
        audit.info("delete %s", result["path"])
        return result
