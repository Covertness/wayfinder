<p align="center">
  <img src="assets/wayfinder_logo.svg" height="150">
</p>

<p align="center">
  <a href="https://opensource.org/licenses/MIT"><img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License: MIT"></a>
  <a href="https://img.shields.io/github/v/release/dontic/wayfinder"><img src="https://img.shields.io/github/v/release/dontic/wayfinder" alt="Latest version"></a>
</p>

<p align="center">Wayfinder is a self-hosted web app for <a href="https://github.com/aaronpk/Overland-iOS">Overland-iOS</a>.</p>

<p align="center">
  <img width="600px" src="assets/mockup.png">
</p>

---

Wayfinder is made up of the following services:

| Service | Description |
|---|---|
| **TimescaleDB** | Primary database for storing location data |
| **Redis** | Cache backend and Celery message broker |
| **Django** | REST API server |
| **Celery Worker** | Processes background tasks |
| **Chat Worker** | Processes chat queries on a dedicated Celery queue |
| **Celery Beat** | Schedules periodic tasks |
| **Frontend** | Desktop and mobile friendly React client |
| **Nginx** | Reverse proxy — routes `/` to the frontend and `/api/` to Django |

## Getting Started

> ℹ️ Pre-requisites:
> - Docker and Docker Compose installed
> - A domain or dynamic DNS service (for external access)
> - A tunnel or external reverse proxy pointing to port `8080` (e.g. Cloudflare Tunnel, nginx, Caddy)

1. Create a directory and download the `docker-compose.yml`:

    ```bash
    mkdir wayfinder && cd wayfinder
    ```

    ```bash
    curl -O https://raw.githubusercontent.com/dontic/wayfinder/main/docker-compose.yml
    ```

2. Edit the environment variables at the top of `docker-compose.yml`:

    ```bash
    nano docker-compose.yml
    ```

    At minimum, set these two values in the `x-environment` block:

    | Variable | Description |
    |---|---|
    | `SECRET_KEY` | A long, random secret string for Django.  |
    | `BASE_URL` | The public URL where Wayfinder will be accessible (e.g. `https://wayfinder.mydomain.com`) |

3. Run it!

    ```bash
    docker compose up -d
    ```

4. Access the app at `http://localhost:8080`

    > To change the port, update the `nginx` service ports in `docker-compose.yml`.

### Configuration

By default you will log in with username and password `admin` / `admin`.

Then go to your user (bottom left) → **Settings**:

1. Copy the **Overland token** (you can regenerate it at any time)
2. Paste the token into the Overland app's token field
3. Set the Overland server URL to `<BASE_URL>/api/wayfinder/overland/`
4. Update your username and password if needed

The Overland token is separate from web authentication and remains valid after
logging out. When upgrading from a version that shared the web token, copy the new
Overland token from Settings into the mobile app; the previous token will no longer
authenticate Overland uploads. Regenerating the Overland token invalidates the
previous mobile token without changing the web token.

### Chat with your data

Chat is optional and requires an OpenAI-compatible chat completions API and
model that support `response_format: {"type": "json_object"}`. Configure
`CHAT_LLM_BASE_URL` (the API base URL, typically
ending in `/v1`), `CHAT_LLM_MODEL`, and, if required by the provider,
`CHAT_LLM_API_KEY` in the Compose `x-environment` block, then recreate the
services. Keep the key private. Self-hosted OpenAI-compatible services are also
supported; the server must be able to reach the configured URL.
Providers that do not support JSON mode will return an error; chat does not
silently fall back to unstructured responses.

Questions and query results, including potentially precise coordinates, visit
times and device information, are sent to the configured provider. Choose a
provider you trust. Chat is available to authenticated users and, like the
existing location and visit views, queries the shared dataset rather than
per-user records. The browser's conversation history is cleared on reload.
Each submitted request and its result are also temporarily stored in the
database for background processing; input messages are removed after the
worker finishes. Jobs expire after 30 minutes and Celery Beat removes expired
records every 15 minutes. Protect database backups and logs accordingly.
By default, model request and response bodies are logged (up to 16,384
characters each), along with a request ID, response status and elapsed time.
Set `CHAT_LLM_LOG_PAYLOADS` to `false` to omit these bodies from informational
logs. HTTP errors, error objects and invalid responses are still logged at
warning level (up to 4,096 characters). The configured API key is redacted and
authorization headers are not logged, but messages, query results, location
data and other sensitive information may appear in logs. Restrict access to
logs and configure an appropriate retention policy.

The model can perform up to ten sequential tool calls per answer, shared between
validated, read-only queries against location and visit fields and reverse
geocoding. After the limit is reached, it is instructed to answer using the
available results and acknowledge insufficient information. Queries support filters, sorting,
grouping and basic aggregates; they cannot execute arbitrary SQL or access
other database tables. Non-aggregate queries default to newest time first,
even when time is not selected; an explicit `order_by` overrides this.
Results are limited to 50 rows per query and the
interface indicates when a result is truncated.
Chat submissions return HTTP 202 with a job ID; the client polls
`GET /wayfinder/chat/<job-id>/` until it completes or fails. Jobs can only be
retrieved by the user who submitted them. Each user may have at most one
unexpired queued or running job and may submit at most five accepted jobs per
rolling minute. The checks are serialized per user in the database across
application instances. Excess submissions receive HTTP 429; the rate limit
response includes `Retry-After`, while the outstanding-job limit requires
waiting for the existing job to finish or expire. Failed enqueue attempts do
not count as submissions. These per-user limits do not impose a global queue
limit across different users. A dedicated `chat-worker` processes
the `chat` queue, so long model calls do not block other Celery tasks. The
model timeout is 120 seconds per call and each worker task has a 15-minute
hard limit; jobs expire 30 minutes after submission, including time spent
queued. Reloading or leaving the page stops browser polling but does not cancel
the background job. Run migrations and restart Django, Celery Beat, and both
workers when upgrading. For local development, also run
`celery -A core worker -l info --concurrency 1 -Q chat` from the backend
directory.

For place names, configure `TENCENT_MAP_API_KEY` with a Tencent Location Service
WebService key authorized for coordinate conversion and reverse geocoding.
Enable signature verification for that key in the Tencent console, and configure
the corresponding signing secret as `TENCENT_MAP_SECRET_KEY`. Both values are
required; keep the secret private and restrict the key to the required services
and server IPs. Restart the chat worker after changing the configuration.
The model can request reverse geocoding during the same ten-call tool budget;
the interface shows each lookup and any error. The server sends the selected
WGS84 GPS coordinates to Tencent's coordinate conversion service, then uses
the converted coordinates for reverse geocoding. This transmits potentially
sensitive location data and may incur charges. When Tencent returns a named
`famous_area`, it is sent to the model alongside the address, with any available
distance and direction; the model is instructed to prefer that place name and
preserve the distinction between an area and a nearby location. Otherwise the
address is used. Unavailable or unsupported
locations may not return an address. If either credential is absent, database chat
remains available without reverse geocoding. The previous
`GOOGLE_GEOCODING_API_KEY` is no longer used.

Both Tencent API calls share a Redis-based limiter across Wayfinder workers:
requests are spaced by at least 210 ms (at most five per second). A worker waits
up to 10 seconds for a slot; if Redis is unavailable or the wait times out, the
lookup reports an error instead of sending an unthrottled request. All instances
sharing this Tencent key must use the same Redis database and limiter; requests
from other applications are not included in this limit.

### Two-factor authentication

Use HTTPS, and apply database migrations when updating an existing installation.
In **Settings → User → Two-factor authentication**, enter your current password,
scan the QR code with an authenticator app (or enter the setup key), and confirm
with its six-digit code. Future web and Django admin logins require a new code.
Codes cannot be reused, so wait for the next code after enabling it. Disabling
two-factor authentication requires your password and a fresh code. Existing
authenticated sessions remain active when two-factor authentication is enabled.

There are no recovery codes. If you lose your authenticator, another administrator
can delete your TOTP device in Django admin under **OTP_TOTP → TOTP devices**.
Alternatively, an operator with server access can use `python manage.py shell`
to delete `TOTPDevice.objects.filter(user__username="<username>")` after importing
`TOTPDevice` from `django_otp.plugins.otp_totp.models`. Protect database backups:
they contain authenticator secrets. Overland tokens are restricted to location
uploads and cannot be used as general API login tokens.

### Overland Settings for Wayfinder

These are the settings that work best with Wayfinder:

> Note: only Wayfinder-relevant settings are listed. All others are up to you.

- **Tracking Enabled**: `On`
- **Continuous Tracking Mode**: `Both`
- **Visit Tracking**: `On` — required to log visits in Wayfinder
- **Logging Mode**: `All Data`
- **Locations per Batch**: Depends on your server. Larger servers can handle bigger batches. _For low-powered hardware like a Raspberry Pi, keep this at 50–100._

## Updating Wayfinder

> ⚠️ **Always read the release notes before updating!**
>
> Breaking changes are occasionally introduced that require manual steps, which will be documented in the release notes.

```bash
docker compose pull && docker compose up -d
```

## Contributing

Feel free to open issues, feature requests, or pull requests to improve Wayfinder!

### Local Development

With either VSCode or Cursor:

1. Open the `/backend` and `/frontend` directories in separate windows
2. Make sure you have the **Dev Containers** extension installed
3. In each window: `F1` → `Dev Containers: Reopen in Container`
4. See the `README.md` in each directory for setup and startup instructions
