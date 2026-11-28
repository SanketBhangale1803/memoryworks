# Single-server production deployment

The MemoryWorks control plane runs on one Ubuntu 24.04 server: Caddy/TLS,
FastAPI, the remote Streamable HTTP MCP service, SQLite durable state, and
persistent ArcadeDB graph storage (plus Next.js, unless the web app is hosted
on Vercel; see the variant below).

memoryworks.app runs on an **OVH VPS-2** (4 vCores, 8 GB, 75 GB NVMe, US East /
Vint Hill). An Oracle Cloud Ampere A1 VM works the same way.

## 1. Create the infrastructure

**The server.** Any Ubuntu 24.04 machine with at least 4 cores and 8 GB of
memory and a public IPv4 address. Add your SSH public key when ordering, or
afterwards to `~ubuntu/.ssh/authorized_keys`. Only Caddy publishes ports (80
and 443); `bootstrap.sh` also enables `ufw` for SSH, HTTP, and HTTPS. On Oracle
Cloud, open TCP 22, 80, and 443 in the network security list instead.

**The encryption key.** Connector grants (GitHub, Slack, and other tokens) are
encrypted at rest. On a single server, generate a Fernet key and set
`CONNECTOR_VAULT_PROVIDER=local` and `INTEGRATION_ENCRYPTION_KEY` in
`.env.production`:

```sh
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Production refuses to start with `local` unless this key is set explicitly, so
grants never depend on a key generated inside the data volume. Store a copy in a
password manager: backups contain the encrypted grants but never the key, and a
restore onto a new server needs it. Anyone with root on the server can read both
the key and the grants; a cloud KMS removes that exposure. To use one instead,
set `CONNECTOR_VAULT_PROVIDER=aws-kms` with `CONNECTOR_KMS_KEY_ID`, or on an
Oracle Cloud VM `oci-kms` with an OCI Vault key, a dynamic group matching the
instance, and `CONNECTOR_OCI_KMS_AUTH=instance-principal`.

## 2. Install Docker and clone

SSH to the server as `ubuntu`, copy `deploy/server/bootstrap.sh` to it, and run:

```sh
chmod +x bootstrap.sh
./bootstrap.sh
```

Log out and SSH in again, then:

```sh
git clone https://github.com/SanketBhangale1803/memoryworks.git
cd memoryworks
cp .env.production.example .env.production
chmod 600 .env.production
```

Replace dots in the reserved public IP with hyphens and use the result as a
free sslip.io domain. IP `203.0.113.10`, for example, becomes
`203-0-113-10.sslip.io`. Fill every required value in `.env.production`.

## 3. Configure delegated GitHub OAuth

Create a GitHub OAuth App with:

- Homepage: `https://app.<PUBLIC_DOMAIN>`
- Authorization callback: `https://api.<PUBLIC_DOMAIN>/api/auth/github/callback`

Put its client ID and client secret in `.env.production`. GitHub is used for
interactive sign-in; each connector authorization still creates a per-user
encrypted delegated grant.

## 4. Start and verify

```sh
chmod +x deploy/server/up.sh deploy/server/verify.sh
./deploy/server/up.sh
./deploy/server/verify.sh
```

Caddy obtains and renews public TLS certificates automatically. After the
verification script passes, the GitHub repository can be made private without
interrupting the checked-out deployment. Configure a read-only deploy key
before the next `git pull` from the private repository.

## Variant: web app on Vercel, API and MCP on the server

This is how memoryworks.app runs: Vercel keeps serving the web app and forwards
`/api/*` and `/.well-known/*` to `api.<PUBLIC_DOMAIN>` on this server. The
browser only ever talks to the site, so session cookies stay first-party and the
OAuth callbacks already registered on GitHub and Google do not change. Hosted
MCP is served at `https://mcp.<PUBLIC_DOMAIN>/mcp`.

Follow sections 1–4 above with these differences.

**Infrastructure (section 1).**

- 8 GB of memory is enough for the API, MCP, and ArcadeDB (capped at a 2 GB
  heap); the Docker volumes live on the server's disk.
- On Oracle Cloud's Always Free Arm allowance (4 OCPUs and 24 GB in total), give
  the VM all of it and a 100 GB boot volume. Creation often fails with "Out of
  capacity"; retry another availability domain, upgrade to Pay As You Go, or
  use any other provider.
- Backups stay on the server (14 days of nightly archives) plus the
  provider's own snapshot. For an offsite copy on Oracle Cloud, create an Object
  Storage bucket with a 14-day lifecycle rule, allow the instance to
  `manage objects` in it, and set `OCI_BACKUP_BUCKET` and
  `OCI_CLI_AUTH=instance_principal`.

**DNS.** At the domain's registrar, add two A records pointing at the server's
public IP: `api` and `mcp`. Leave the apex and `www` on Vercel. Caddy issues
TLS for both names once DNS resolves.

**`.env.production` (section 2).**

```sh
PUBLIC_DOMAIN=memoryworks.app
SITE_URL=https://memoryworks.app
CONNECTOR_VAULT_PROVIDER=local
INTEGRATION_ENCRYPTION_KEY=<Fernet key>
```

Copy `GITHUB_CLIENT_ID`/`GITHUB_CLIENT_SECRET`, `GOOGLE_CLIENT_ID`/
`GOOGLE_CLIENT_SECRET`, and the model keys from the current Vercel backend
environment: the OAuth apps are already registered with callbacks on SITE_URL,
so section 3 is skipped. Generate a new `JWT_SECRET` and `ARCADEDB_PASSWORD`
(`openssl rand -base64 48`); everyone signs in once after cutover.

**Start and verify (section 4).** `up.sh` and `verify.sh` detect `SITE_URL` and
layer `deploy/server/compose.api-only.yml`, which drops the frontend container and
serves only `api.` and `mcp.`. `verify.sh` also fails unless `/api/health`
reports `"storage":"durable"`.

**Backups.** Add the nightly job with `crontab -e`:

```cron
15 3 * * * $HOME/memoryworks/deploy/server/backup.sh >> $HOME/memoryworks-backups/backup.log 2>&1
```

Run `deploy/server/backup.sh` once by hand, then do the restore drill: create a
second server the same way, copy the archive to it, run
`deploy/server/restore.sh <archive>`, and check that you can sign in and see the
same memories. Delete the second server afterwards.

**Cut over.** Point the site's forwarded paths at the server in `vercel.json`,
replacing the two rewrites that target the `backend` service:

```json
{ "source": "/api/:path*", "destination": "https://api.memoryworks.app/api/:path*" },
{ "source": "/.well-known/:path*", "destination": "https://api.memoryworks.app/.well-known/:path*" }
```

Then remove the `backend` service from `vercel.json` and deploy. Before calling
it done, check through the site: GitHub sign-in, listing repositories, a
streamed answer in chat, and a large file upload. Vercel proxies external
rewrites with its own body-size limit and a proxied request timeout of 120
seconds on every plan. That timeout cannot be raised in the dashboard or in
`vercel.json`. Streamed answers stay inside it: the API stops searching a slow
source, keeps what it already has, and sends a keepalive line every few
seconds. Caddy does not gzip those streams, or the keepalive never leaves the
server. This deploy has no nginx and no systemd service timeout; Caddy is the
only proxy on the VM, and it picks up `Caddyfile.api-only` when the `caddy`
container is recreated. If a large upload still fails at Vercel's body-size
limit, that call must go to `api.<PUBLIC_DOMAIN>` directly.

Anonymous requests all arrive from Vercel's proxy, so they share one public
rate-limit bucket (`API_RATE_LIMIT_PUBLIC_PER_MINUTE`); signed-in requests are
limited per session as before.
