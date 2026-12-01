# onedrive-mcp

MCP server giving Claude **read and write** access to a **personal** OneDrive
(outlook.com / hotmail.com / live.com accounts) through Microsoft Graph.
No work or school account required.

Tools exposed to Claude:

| Tool | What it does |
|---|---|
| `list_folder` | List a folder by drive path (`Documents/Taxes`) or item id; root if empty. Photos carry `taken_at` |
| `search` | Search names and contents across the drive |
| `get_metadata` | Size, type, dates and web link of one item |
| `read_file` | Download a file and return its text (pdf, docx, xlsx, plain text) |
| `view_image` | Show a photo to Claude as a JPEG rendered by OneDrive (HEIC and RAW included), longest side `max_side` px |
| `download_link` | Short-lived URL (about an hour) that downloads the original, or a JPEG rendering with `max_side` |
| `write_file` | Create a UTF-8 text file at a drive path (max 4 MB); replaces an existing file only with `overwrite` |
| `create_folder` | Create a folder at a drive path; fails if the name is taken |
| `move_item` | Move an item to another folder and/or rename it |
| `delete_item` | Send a file or folder to the OneDrive recycle bin |

## 1. Register an app (one time)

Microsoft no longer lets a bare personal account register apps outside a
directory, so you first need your own (free) Entra directory:

1. Create a free Azure account at <https://azure.microsoft.com/free> with your
   personal Microsoft account. This creates a *Default Directory* for you.
2. In <https://portal.azure.com> → **Microsoft Entra ID** → **App registrations**
   → **New registration**:
   - Supported account types: **Personal Microsoft accounts only**
   - Redirect URI: leave empty
3. In the new app → **Authentication** → **Advanced settings** → set
   **Allow public client flows** to **Yes** (required for the device code login).
4. **API permissions** → Microsoft Graph → *Delegated*: `Files.ReadWrite.All`, `User.Read`
   (`offline_access` is requested automatically).
5. Copy the **Application (client) ID** from the Overview page.

No client secret is needed: this is a public client.

## 2. Install and sign in

```bash
uv sync
export ONEDRIVE_CLIENT_ID=<your-client-id>
uv run onedrive-mcp login     # prints a code to enter at microsoft.com/devicelogin
```

Tokens are cached in `~/.config/onedrive-mcp/token_cache.json` (mode `0600`)
and refreshed silently. `uv run onedrive-mcp logout` removes them.

Upgrading from a read-only version: run `onedrive-mcp login` again so the
cached token is re-issued with the `Files.ReadWrite.All` permission.

## 3. Connect Claude

Claude Code:

```bash
claude mcp add onedrive -e ONEDRIVE_CLIENT_ID=<your-client-id> -- \
  uv --directory /absolute/path/to/onedrive-mcp run onedrive-mcp serve
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "onedrive": {
      "command": "uv",
      "args": ["--directory", "/absolute/path/to/onedrive-mcp", "run", "onedrive-mcp", "serve"],
      "env": { "ONEDRIVE_CLIENT_ID": "<your-client-id>" }
    }
  }
}
```

## Windows installer (Claude Desktop, nothing else required)

Copy the whole project folder to the PC (zip, USB, LocalSend…), then
double-click `scripts\windows\install.bat`. It:

1. installs [uv](https://docs.astral.sh/uv/) and Python 3.12 (per user, no admin)
2. copies the project to `%LOCALAPPDATA%\onedrive-mcp` and installs dependencies
3. opens the Microsoft sign-in page for the device code login (skipped if already signed in)
4. adds `onedrive` to `claude_desktop_config.json`, keeping existing servers (backup in `.bak`)

Then fully quit Claude Desktop (tray icon → Quit) and start it again.
Re-running the installer is safe. `scripts\windows\uninstall.bat` removes the
Claude Desktop entry, the OneDrive token and the install folder.

To update an existing install (new tools, new permissions): copy the new
project folder to the PC, quit Claude Desktop, then double-click
`scripts\windows\update.bat`. It replaces the installed code, refreshes the
dependencies and asks for the Microsoft sign-in again so the token carries the
new permissions.

`onedrive-mcp status` exits 0 when signed in, 3 when a login is needed.

## Running on a server (Docker, over SSH)

The container publishes no port: Claude starts it per session through SSH, so
MCP traffic only travels inside the SSH tunnel and tokens stay in a volume.

```bash
# on the server, in /opt/onedrive-mcp (code + .env with ONEDRIVE_CLIENT_ID)
docker compose build
docker compose run --rm -T mcp login   # device code, once

# on your machine
claude mcp add -s user onedrive -- ssh -o BatchMode=yes root@<host> \
  docker compose -f /opt/onedrive-mcp/compose.yaml run --rm -T mcp serve
```

Update: ship the new code (`git archive HEAD | ssh root@<host> tar -x -C
/opt/onedrive-mcp`) then `docker compose build` again; the token volume is kept.

## Remote (claude.ai)

claude.ai custom connectors reach the server over Streamable HTTP. They cannot
send headers, so the secret lives in the URL: the endpoint is `/mcp/<token>`
and every other path answers an empty 404. The token is compared in constant
time and masked (`/mcp/***`) in the server logs. Requests are stateless and
answered as plain JSON, which keeps the reverse proxy simple.

```bash
# on the server, in /opt/onedrive-mcp
python -c "import secrets;print(secrets.token_hex(32))"   # paste into .env:
#   ONEDRIVE_MCP_TOKEN=<64 hex chars>
docker compose build
docker compose run --rm -T mcp login   # device code, once (same token volume)
docker compose up -d http              # listens on 127.0.0.1:4310 only
```

`serve-http` refuses to start when `ONEDRIVE_MCP_TOKEN` is missing, shorter
than 32 characters, or contains anything but letters, digits, `-` and `_`.

Expose it through the reverse proxy of the connector host (Caddy):

```caddy
example.com {
    handle_path /onedrive/* {
        reverse_proxy 127.0.0.1:4310
    }
}
```

`handle_path` strips the `/onedrive` prefix, so the backend receives
`/mcp/<token>`. In claude.ai → Settings → Connectors → Add custom connector,
use `https://example.com/onedrive/mcp/<token>`.

The URL is the password: anyone holding it can read **and write** the drive.
Do not enable access logs for this host in the proxy (or make sure they do not
record the path), and rotate the token (edit `.env`, `docker compose up -d
http`) if it leaks.

## Site-visit photos and videos (`serve-photos`)

`onedrive-mcp serve-photos` is a small HTTP service, not an MCP transport. The
visit app at `rdv.omptinfrastructure.online` (repo `pendantrdv`) posts original
photos and videos to `POST /photos/upload`; each lands in
`Images/Visites/<YYYY-MM-DD>/<YYYY-MM-DD>_<HH-MM-SS>.<ext>`, named after the shot
time (start of recording for a video) sent in `X-Taken-At`, so reports can match
them to the Plaud recording.
With the optional `X-Client` header (URI-encoded client name, chosen in the app
from the CRM agenda or a customer search) the day folder becomes
`Images/Visites/<YYYY-MM-DD> – <Client>/`. The name is cleaned first: whitespace
collapsed, control characters and `" * : < > ? / \ |` dropped, leading/trailing
dots and spaces trimmed, 80 characters max; nothing left means the plain day folder.

- It verifies the CRM's access token itself, not only through Caddy's
  `forward_auth`: HS256 signature with `CRM_JWT_SECRET` (the same secret as the
  CRM api; set it in the `.env` of the `photos` service, **the service refuses to
  start without it**), issuer `crm-api`, `exp` required, `exp`/`nbf` with 30 s of
  leeway, `alg` other than HS256 (`none`, HS512, RS256) refused. A request with
  several `Authorization` headers gets `403`. Then only tokens without a scope or
  with `photo-upload`, and accounts in `ONEDRIVE_PHOTOS_ALLOWED_USERS`, pass.
  It listens on `127.0.0.1:4330` (compose service `photos`).
- Photos: jpg, png, heic, heif, webp, 40 MB max. Videos: mp4, mov, 500 MB max.
  The first bytes must match the extension (an MP4/QuickTime brand for a video).
- Bodies are spooled to `ONEDRIVE_PHOTOS_SPOOL` (compose: the `photo-spool`
  volume) above 8 MB and hashed on the way, never held whole in memory. Do not
  point it at a tmpfs: in the container `/tmp` counts against `mem_limit`.
- Files above 4 MB go through a Graph upload session (10 MiB fragments), each
  fragment sent up to 3 times on 429, 5xx or a dropped connection.
- Four files at a time (spool: 4 × 500 MB at most). The first bytes are checked
  as soon as they arrive; a sender silent for 30 s gets `408`. Uploads of the
  same shot second wait for each other, others do not.
- Caddy must let a 500 MB body through (`request_body max_size` on `/photos/*`).
- Same second, different photo: `_2`, `_3`… Same name and same size: taken as
  a retried upload, answered `200` with `"duplicate": true`.
- `ONEDRIVE_PHOTOS_ROOT` (default `Images/Visites`), `ONEDRIVE_PHOTOS_PORT` (default 8000),
  `ONEDRIVE_PHOTOS_SPOOL` (default: the system temp directory; must be writable).

```bash
docker compose up -d --build photos
curl -s http://127.0.0.1:4330/photos/health
```

## Configuration

| Variable | Default |
|---|---|
| `ONEDRIVE_CLIENT_ID` | required |
| `ONEDRIVE_TOKEN_CACHE` | `~/.config/onedrive-mcp/token_cache.json` |
| `ONEDRIVE_AUTHORITY` | `https://login.microsoftonline.com/consumers` |
| `ONEDRIVE_MAX_DOWNLOAD_BYTES` | `20971520` (20 MB) |
| `ONEDRIVE_MAX_TEXT_CHARS` | `100000` |
| `ONEDRIVE_MCP_TOKEN` | required by `serve-http` (32+ chars, URL-safe) |
| `ONEDRIVE_MCP_PORT` | `8000` (`serve-http` listen port, on `0.0.0.0`) |

## Development

```bash
uv run pytest        # hermetic: network access is blocked in tests
```
