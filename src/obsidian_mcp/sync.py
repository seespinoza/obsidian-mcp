"""Runs Obsidian Headless (`ob`) as a child process to keep the vault in Obsidian Sync.

Lifecycle:
1. Fresh start: wipe the Headless state dir and the local vault, so state and files always
   match. A stale state db next to an empty vault could make Headless think every note
   was deleted locally.
2. `ob sync-setup --json` links the local folder to the remote vault (non-interactive).
3. `ob sync --continuous` runs forever and is restarted with backoff if it exits.
4. Its stdout is parsed: "Fully synced" means nothing is pending. The first one marks the
   server ready (the /health check), and shutdown waits for one after the last write so
   that an AI edit is uploaded before the container stops.

Auth comes from OBSIDIAN_AUTH_TOKEN in the environment, read by `ob` itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import signal
import time
from pathlib import Path

from .config import Settings

log = logging.getLogger("obsidian_mcp.sync")

MANAGED_MARKER = ".obsidian-mcp-managed"  # hidden, so Obsidian Sync ignores it
_BUSY_MARKERS = ("Uploading", "Downloading", "Deleting", "Merging", "Renaming", "Restoring")


class SyncError(RuntimeError):
    pass


class SyncManager:
    def __init__(self, settings: Settings):
        self.s = settings
        self.enabled = settings.obsidian_sync_enabled
        self.ready = not self.enabled  # without sync the local folder is the source of truth
        self.idle = True
        self.last_synced: float | None = None
        self.last_write: float | None = None
        self.last_error: str | None = None
        self.restarts = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._synced_event = asyncio.Event()

    # ------------------------------------------------------------------ public
    def notify_write(self) -> None:
        """Called after every MCP write: an upload is now pending."""
        self.last_write = time.time()
        if self.enabled:
            self.idle = False
            self._synced_event.clear()

    def status(self) -> dict:
        return {
            "sync_enabled": self.enabled,
            "ready": self.ready,
            "idle": self.idle,
            "last_synced": self.last_synced,
            "last_write": self.last_write,
            "restarts": self.restarts,
            "last_error": self.last_error,
        }

    async def start(self) -> None:
        if not self.enabled:
            Path(self.s.vault_dir).mkdir(parents=True, exist_ok=True)
            log.info("Obsidian Sync disabled; serving %s as-is", self.s.vault_dir)
            return
        if not self.s.obsidian_vault:
            raise SyncError("OBSIDIAN_SYNC_ENABLED is true but OBSIDIAN_VAULT is not set.")
        if not os.environ.get("OBSIDIAN_AUTH_TOKEN"):
            raise SyncError("OBSIDIAN_AUTH_TOKEN is not set (get it with `ob login`).")
        if not shutil.which(self.s.ob_bin):
            raise SyncError(f"Obsidian Headless binary {self.s.ob_bin!r} not found on PATH.")
        self._fresh_dirs()
        await self._setup()
        self._task = asyncio.create_task(self._supervise(), name="ob-sync")

    async def stop(self) -> None:
        if not self.enabled:
            return
        self._stopping = True
        if not self.idle and self._proc and self._proc.returncode is None:
            log.info("Waiting up to %.0fs for pending uploads", self.s.shutdown_flush_timeout)
            try:
                await asyncio.wait_for(self._synced_event.wait(), self.s.shutdown_flush_timeout)
                log.info("All changes uploaded")
            except TimeoutError:
                log.warning("Timed out waiting for uploads; stopping anyway")
        await self._terminate()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    # ---------------------------------------------------------------- internals
    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = str(Path(self.s.ob_state_dir).resolve())
        return env

    def _fresh_dirs(self) -> None:
        vault = Path(self.s.vault_dir)
        state = Path(self.s.ob_state_dir)
        # Safety: only ever wipe a folder this server created. Never a real vault that
        # someone pointed VAULT_DIR at by mistake.
        if vault.exists() and any(vault.iterdir()) and not (vault / MANAGED_MARKER).exists():
            raise SyncError(
                f"{vault} is not empty and was not created by obsidian-mcp. With sync enabled "
                "the server needs its own empty folder (it downloads the vault itself)."
            )
        for d in (state, vault):
            if d.exists():
                shutil.rmtree(d)
        state.mkdir(parents=True, exist_ok=True)
        vault.mkdir(parents=True, exist_ok=True)
        (vault / MANAGED_MARKER).write_text("Managed by obsidian-mcp; wiped on every start.\n")

    async def _setup(self) -> None:
        cmd = [
            self.s.ob_bin, "sync-setup", "--json",
            "--vault", self.s.obsidian_vault or "",
            "--path", str(Path(self.s.vault_dir).resolve()),
            "--device-name", self.s.obsidian_device_name,
        ]
        if self.s.obsidian_vault_password:
            cmd += ["--password", self.s.obsidian_vault_password.get_secret_value()]
        log.info("Linking %s to remote vault %r", self.s.vault_dir, self.s.obsidian_vault)
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=self._env(),
        )
        out, _ = await proc.communicate()
        text = out.decode(errors="replace").strip()
        if proc.returncode != 0:
            raise SyncError(f"`ob sync-setup` failed (exit {proc.returncode}): {text[-500:]}")
        log.info("Vault linked")

    async def _supervise(self) -> None:
        backoff = 5.0
        while not self._stopping:
            started = time.monotonic()
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the supervisor alive no matter what
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("Sync process crashed")
            if self._stopping:
                return
            if time.monotonic() - started > 300:
                backoff = 5.0
            self.restarts += 1
            log.warning("`ob sync` exited; restarting in %.0fs", backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 120.0)

    async def _run_once(self) -> None:
        cmd = [self.s.ob_bin, "sync", "--continuous", "--path", str(Path(self.s.vault_dir).resolve())]
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=self._env(),
            start_new_session=True,  # a Ctrl-C/SIGTERM to us must not kill it before we flush
        )
        assert self._proc.stdout is not None
        async for raw in self._proc.stdout:
            self._on_line(raw.decode(errors="replace").rstrip())
        rc = await self._proc.wait()
        if not self._stopping:
            self.last_error = f"ob sync exited with code {rc}"

    def _on_line(self, line: str) -> None:
        if not line:
            return
        log.info("[ob] %s", line)
        if "Fully synced" in line:
            self.idle = True
            self.last_synced = time.time()
            self._synced_event.set()
            if not self.ready:
                self.ready = True
                log.info("Initial sync complete; server is ready")
        elif any(m in line for m in _BUSY_MARKERS):
            self.idle = False
            self._synced_event.clear()
        elif "error" in line.lower() or "failed" in line.lower():
            self.last_error = line[-300:]

    async def _terminate(self) -> None:
        proc = self._proc
        if not proc or proc.returncode is not None:
            return
        proc.send_signal(signal.SIGTERM)
        try:
            await asyncio.wait_for(proc.wait(), 10)
        except TimeoutError:
            proc.kill()
            await proc.wait()
