"""Settings, read from environment variables (and an optional .env file)."""

from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Vault -------------------------------------------------------------
    vault_dir: Path = Path("./vault")
    max_note_bytes: int = 1_000_000
    max_list_entries: int = 500

    # --- HTTP --------------------------------------------------------------
    host: str = "0.0.0.0"
    port: int = 8000
    base_url: str = "http://localhost:8000"

    # --- Auth (GitHub OAuth). Leave GITHUB_CLIENT_ID unset to run without auth locally.
    require_auth: bool = False  # set true in production: refuse to start without auth
    github_client_id: str | None = None
    github_client_secret: SecretStr | None = None
    jwt_signing_key: SecretStr | None = None
    storage_encryption_key: SecretStr | None = None  # Fernet key for the OAuth state store
    oauth_storage_dir: Path = Path("./.data/oauth")
    allowed_github_users: str = ""  # comma-separated GitHub logins

    # --- Obsidian Sync via Obsidian Headless --------------------------------
    obsidian_sync_enabled: bool = False
    obsidian_vault: str | None = None  # remote vault name or id
    obsidian_vault_password: SecretStr | None = None  # only for end-to-end encrypted vaults
    obsidian_device_name: str = "obsidian-mcp (Azure)"
    ob_bin: str = "ob"
    ob_state_dir: Path = Path("./.data/ob-state")  # becomes XDG_CONFIG_HOME for `ob`
    shutdown_flush_timeout: float = Field(default=45.0, ge=0)

    @property
    def allowed_users(self) -> set[str]:
        return {u.strip().lower() for u in self.allowed_github_users.split(",") if u.strip()}

    @property
    def auth_enabled(self) -> bool:
        return bool(self.github_client_id)
