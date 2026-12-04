# obsidian-mcp

A small [FastMCP](https://gofastmcp.com) server that lets Claude (Claude.ai web/mobile, Claude Code) read and write the notes in your Obsidian vault. It runs on Azure Container Apps. Each push to `main` deploys it through GitHub Actions.

```
Laptop / phone (Obsidian + Sync) ◄── Obsidian Sync ──► Azure Container App
                                                        ├─ Obsidian Headless (`ob sync --continuous`)
                                                        └─ FastMCP server  ── HTTPS /mcp, GitHub login
GitHub (this repo, code only) ── push main ──► Actions ──► GHCR image ──► new revision
```

- **Your notes stay in Obsidian Sync.** The server joins your Sync account as one more device using [Obsidian Headless](https://obsidian.md/help/sync/headless), Obsidian's official headless client (open beta). Notes never go into git.
- **Changes flow both ways.** Edits you make in Obsidian reach the server within seconds. Edits Claude makes reach your devices the same way.
- **About $5–10/month.** That covers one small, always-on replica (0.25 vCPU / 0.5 GiB), mostly billed at the idle rate. The image is free on GHCR, logs are capped at 0.1 GB/day, and the OAuth state share costs a few cents.

## The four tools

| Tool | What it does |
|---|---|
| `read_note(path?, query?)` | A note path returns the full content plus a `version`. A folder or no path lists notes, newest first. `query` runs a full-text search. |
| `create_note(path, content)` | Creates a new note. Fails if it already exists. |
| `update_note(path, content, version)` | Replaces the **whole** note. Requires the `version` from the latest read. |
| `delete_note(path)` | Deletes the note. Restore it from Obsidian Sync's version history. |

There's deliberately no append or patch tool. To change a note, Claude reads it and rewrites it in full, so new material is woven into the note instead of tacked on.

Guardrails:
- An update based on a stale `version` is rejected.
- An update that would remove more than half of a substantial note is rejected unless `allow_major_shrink=true`.
- Writes are atomic (temp file, then rename).
- Paths can't leave the vault or touch hidden folders (`.obsidian/`, `.trash/`, ...).
- Only `.md` files are allowed, and names that would break sync on Windows/macOS/iOS are refused.

To undo anything Claude changed, open the note in Obsidian, then **File recovery / Sync version history**.

## Run it locally

```bash
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
VAULT_DIR=tests/fixtures/vault .venv/bin/obsidian-mcp     # serves http://localhost:8000/mcp, no auth
claude mcp add --transport http obsidian-local http://localhost:8000/mcp
.venv/bin/pytest -q                                        # tests
```

To try real sync locally against a **test vault**, see `.env.example` (Option B). With sync enabled, the server needs its own empty folder, which it wipes and re-downloads on every start. As a safety check, it refuses to use a non-empty folder it didn't create.

## One-time setup

### 1. Obsidian: a token and a test vault
1. Install Headless and log in. This only creates a token; it doesn't sync anything on this machine.
   ```bash
   npm install -g obsidian-headless
   ob login
   cat ~/.config/obsidian-headless/auth_token     # macOS/Windows: ~/.obsidian-headless/auth_token
   ```
   Treat the token like a password. Don't run `ob logout` on this machine later, because that may invalidate the token.
2. Create a **test vault** for the first deploy (`ob sync-create-remote --name "MCP Test Vault"`, or in Obsidian: Settings → Sync). Put a few notes in it. Switch to your real vault once everything works.

### 2. Azure: resource group and a deploy identity (no passwords)
Run this in [Azure Cloud Shell](https://shell.azure.com) (Bash):
```bash
RG=obsidian-mcp-rg; LOC=eastus; REPO=<github-user>/<repo-name>
az group create -n $RG -l $LOC
az provider register -n Microsoft.App --wait
az provider register -n Microsoft.OperationalInsights --wait
az provider register -n Microsoft.Storage --wait
APP_ID=$(az ad app create --display-name obsidian-mcp-github --query appId -o tsv)
az ad sp create --id $APP_ID
az ad app federated-credential create --id $APP_ID --parameters "{\"name\":\"github-production\",\"issuer\":\"https://token.actions.githubusercontent.com\",\"subject\":\"repo:$REPO:environment:production\",\"audiences\":[\"api://AzureADTokenExchange\"]}"
az role assignment create --assignee $APP_ID --role Contributor --scope $(az group show -n $RG --query id -o tsv)
echo "AZURE_CLIENT_ID=$APP_ID"; az account show --query "{AZURE_TENANT_ID:tenantId, AZURE_SUBSCRIPTION_ID:id}" -o table
```

If the Azure login step in Actions later fails with `AADSTS700213: No matching federated identity record found for presented assertion subject 'repo:<user>@<id>/<repo>@<id>:environment:production'`, GitHub is sending the newer ID-based subject. Add a second federated credential with exactly the subject shown in that error:
```bash
az ad app federated-credential create --id $APP_ID --parameters '{"name":"github-production-ids","issuer":"https://token.actions.githubusercontent.com","subject":"<subject from the error>","audiences":["api://AzureADTokenExchange"]}'
```

### 3. GitHub: repo, environment, variables and secrets
Create the repo and push this code. Then go to **Settings → Environments → New environment** and name it `production`. Add the items below under **Settings → Secrets and variables → Actions**.

| Variables | Value |
|---|---|
| `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID` | from step 2 |
| `AZURE_RG` | `obsidian-mcp-rg` |
| `APP_NAME` | `obsidian-mcp` (becomes part of the URL) |
| `OBSIDIAN_VAULT` | `MCP Test Vault` (your real vault name later) |
| `ALLOWED_GITHUB_USERS` | your GitHub username |
| `GH_OAUTH_CLIENT_ID` | leave unset until step 5 |

| Secrets | Value |
|---|---|
| `OBSIDIAN_AUTH_TOKEN` | from step 1 |
| `OBSIDIAN_VAULT_PASSWORD` | only if the vault uses end-to-end encryption |
| `JWT_SIGNING_KEY` | `python3 -c "import secrets;print(secrets.token_urlsafe(48))"` |
| `STORAGE_ENCRYPTION_KEY` | `python3 -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"` |
| `GH_OAUTH_CLIENT_SECRET` | leave unset until step 5 |

### 4. First deploy
1. The push to `main` runs **Deploy**: tests, then the image build and push to `ghcr.io/<you>/obsidian-mcp`. The Azure step is skipped because the app doesn't exist yet, which is expected.
2. Make the image public: GitHub profile → **Packages → obsidian-mcp → Package settings → Change visibility → Public**. It contains code only, never notes or secrets.
3. **Actions → Infrastructure → Run workflow.** This creates everything in Azure. The run summary shows the MCP URL and the OAuth callback URL. The app starts in *setup mode*: it is up but serves no tools until GitHub login is configured.

### 5. GitHub login (so only you can use it)
1. Go to GitHub **Settings → Developer settings → OAuth Apps → New OAuth App**.
   - Homepage URL: `https://<app>.<region>.azurecontainerapps.io`
   - Authorization callback URL: `https://<app>.<region>.azurecontainerapps.io/auth/callback` (both from the run summary)
2. Generate a client secret. Set the `GH_OAUTH_CLIENT_ID` variable and the `GH_OAUTH_CLIENT_SECRET` secret.
3. Run **Infrastructure** again. `https://<app>…/health` should return `"ready": true` once the vault has downloaded.

### 6. Connect Claude
- **Claude.ai** (web, desktop, mobile): Settings → Connectors → **Add custom connector** → `https://<app>…/mcp` → Connect → sign in with GitHub.
- **Claude Code:** `claude mcp add --transport http obsidian https://<app>…/mcp`, then `/mcp` to sign in.

Once it all works with the test vault, set `OBSIDIAN_VAULT` to your real vault and run **Infrastructure** again.

## Day to day

- **Change the code:** push to `main`. **Deploy** tests, builds and rolls out a new revision, then waits until `/health` is green. The old revision waits (up to 45s) for pending uploads before it stops.
- **Roll back:** Actions → Deploy → Run workflow, with `image_tag` set to an older commit SHA.
- **Change infra or secrets:** edit `infra/` and push, or update a secret and run **Infrastructure**.
- **Logs:** Azure portal → the Container App → Log stream. Claude's writes are logged as `obsidian_mcp.audit` lines.

## Settings (environment variables)

| Name | Default | Purpose |
|---|---|---|
| `VAULT_DIR` | `./vault` | Folder with the notes |
| `OBSIDIAN_SYNC_ENABLED` | `false` | Run Obsidian Headless to sync `VAULT_DIR` |
| `OBSIDIAN_VAULT` / `OBSIDIAN_AUTH_TOKEN` / `OBSIDIAN_VAULT_PASSWORD` | | Remote vault and credentials |
| `REQUIRE_AUTH` | `false` | Production: never serve tools without GitHub login |
| `BASE_URL` | `http://localhost:8000` | Public URL (used for OAuth redirects) |
| `GITHUB_CLIENT_ID` / `GITHUB_CLIENT_SECRET` | | GitHub OAuth App |
| `ALLOWED_GITHUB_USERS` | | Comma-separated logins allowed in |
| `JWT_SIGNING_KEY` / `STORAGE_ENCRYPTION_KEY` / `OAUTH_STORAGE_DIR` | | Keep Claude signed in across restarts |
| `MAX_NOTE_BYTES` | `1000000` | Size limit per note |

## Notes and caveats

- **Obsidian Headless is in open beta.** Its version is pinned in the `Dockerfile` (`OBSIDIAN_HEADLESS_VERSION`).
- **The server re-downloads the vault on every start**, so state and files can never drift apart. For a large vault, startup takes longer. Deploys still don't interrupt service, because the old revision keeps serving until the new one is ready.
- **Sync doesn't include hidden folders.** So a delete is a real delete, and you restore from Sync version history, not `.trash/`.
- **Only `.md` notes are visible to the tools.** Attachments sync according to Headless defaults but can't be read through MCP.
