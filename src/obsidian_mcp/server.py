"""FastMCP server: wiring, auth, health checks and the HTTP entry point."""

from __future__ import annotations

import logging

from fastmcp import FastMCP
from fastmcp.server.auth import AuthContext
from fastmcp.server.lifespan import lifespan
from fastmcp.server.middleware import AuthMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from .config import Settings
from .search import SearchIndex
from .sync import SyncManager
from .tools import register_tools
from .vault import Vault

log = logging.getLogger("obsidian_mcp")

INSTRUCTIONS = """Tools for the user's Obsidian vault (markdown notes, kept in sync with all
their devices). Find notes with read_note (list or query), read a note fully before changing
it, and change notes only by rewriting them completely with update_note so every note stays
cohesive."""


def build_auth(settings: Settings):
    """GitHub OAuth (works with Claude.ai custom connectors), or None for local dev."""
    if not settings.auth_enabled:
        if settings.require_auth:
            raise RuntimeError("REQUIRE_AUTH is true but GITHUB_CLIENT_ID is not set.")
        log.warning("Auth is DISABLED (no GITHUB_CLIENT_ID). Only do this locally.")
        return None, []

    from cryptography.fernet import Fernet
    from fastmcp.server.auth.providers.github import GitHubProvider
    from key_value.aio.stores.filetree import (
        FileTreeStore,
        FileTreeV1CollectionSanitizationStrategy,
        FileTreeV1KeySanitizationStrategy,
    )
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    missing = [
        name
        for name, value in {
            "GITHUB_CLIENT_SECRET": settings.github_client_secret,
            "JWT_SIGNING_KEY": settings.jwt_signing_key,
            "STORAGE_ENCRYPTION_KEY": settings.storage_encryption_key,
            "ALLOWED_GITHUB_USERS": settings.allowed_users,
        }.items()
        if not value
    ]
    if missing:
        raise RuntimeError(f"Auth is enabled but these settings are missing: {', '.join(missing)}")

    store_dir = settings.oauth_storage_dir
    store_dir.mkdir(parents=True, exist_ok=True)
    storage = FernetEncryptionWrapper(
        key_value=FileTreeStore(
            data_directory=store_dir,
            key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(store_dir),
            collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(store_dir),
        ),
        fernet=Fernet(settings.storage_encryption_key.get_secret_value().encode()),
    )
    provider = GitHubProvider(
        client_id=settings.github_client_id,
        client_secret=settings.github_client_secret.get_secret_value(),
        base_url=settings.base_url,
        jwt_signing_key=settings.jwt_signing_key.get_secret_value(),
        client_storage=storage,
        # FastMCP defaults to "user", which can also WRITE your GitHub profile.
        # Reading the login is all this server needs.
        required_scopes=["read:user"],
    )

    return provider, [AuthMiddleware(auth=allowed_users_check(settings.allowed_users))]


def allowed_users_check(allowed: set[str]):
    """Auth check: only the listed GitHub logins may see or call any tool."""

    def check(ctx: AuthContext) -> bool:
        login = str((ctx.token.claims or {}).get("login", "")).lower() if ctx.token else ""
        if not login or login not in allowed:
            log.warning("Denied GitHub user %r", login or "<none>")
            return False
        return True

    return check


def build_server(settings: Settings) -> FastMCP:
    vault = Vault(settings.vault_dir, max_note_bytes=settings.max_note_bytes)
    index = SearchIndex(vault)
    sync = SyncManager(settings)
    auth, middleware = build_auth(settings)

    @lifespan
    async def sync_lifespan(server):
        await sync.start()
        try:
            yield {"sync": sync}
        finally:
            await sync.stop()

    mcp = FastMCP(
        name="obsidian",
        instructions=INSTRUCTIONS,
        auth=auth,
        middleware=middleware,
        lifespan=sync_lifespan,
        mask_error_details=True,
    )
    register_tools(mcp, vault, index, sync, settings.max_list_entries)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> JSONResponse:
        """Readiness: 200 once the vault is fully downloaded."""
        status = sync.status()
        return JSONResponse(status, status_code=200 if status["ready"] else 503)

    @mcp.custom_route("/livez", methods=["GET"])
    async def livez(request: Request) -> JSONResponse:
        """Liveness: the process is up (even while the first sync is still running)."""
        return JSONResponse({"ok": True})

    return mcp


def create_app(settings: Settings | None = None):
    """ASGI app. Stateless HTTP: no server-side MCP sessions, so restarts and deploys
    never strand a connected client."""
    settings = settings or Settings()
    try:
        return build_server(settings).http_app(stateless_http=True)
    except RuntimeError as exc:
        if not settings.require_auth:
            raise
        # Auth is required but not configured yet (e.g. the very first Azure deploy, before
        # the GitHub OAuth App exists). Stay up so the URL can be looked up, serve nothing.
        log.error("SETUP MODE, serving no tools: %s", exc)
        return setup_mode_app(str(exc))


def setup_mode_app(reason: str):
    from starlette.applications import Starlette
    from starlette.routing import Route

    async def livez(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "setup_mode": True})

    async def not_ready(request: Request) -> JSONResponse:
        return JSONResponse({"ready": False, "setup_mode": True, "error": reason}, status_code=503)

    return Starlette(routes=[
        Route("/livez", livez),
        Route("/{path:path}", not_ready, methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"]),
    ])


def main() -> None:
    import os

    import uvicorn

    os.environ.setdefault("FASTMCP_CHECK_FOR_UPDATES", "off")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings = Settings()
    # Run uvicorn directly (not mcp.run) so SIGTERM from Azure triggers a graceful
    # shutdown: the lifespan teardown waits for pending Obsidian Sync uploads.
    uvicorn.run(
        create_app(settings),
        host=settings.host,
        port=settings.port,
        proxy_headers=True,
        forwarded_allow_ips="*",
        timeout_graceful_shutdown=int(settings.shutdown_flush_timeout) + 10,
    )


if __name__ == "__main__":
    main()
