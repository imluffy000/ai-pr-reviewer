# Deploying CodeArmor on an Oracle Cloud Always Free VM

Everything runs on one VM with Docker Compose:

```
Internet ──► web (Caddy: HTTPS, ports 80/443)
               ├─ https://APP_DOMAIN  → the built frontend
               └─ https://API_DOMAIN  → api (FastAPI, port 8000, not published)
                                          └─ db (PostgreSQL 16, internal network only)
```

| Service | Image | Data |
|---|---|---|
| `db` | `postgres:16.6` | volume `pgdata` - users, repositories, reviews |
| `api` | built from `backend/Dockerfile` | none; stateless |
| `web` | built from `frontend/Dockerfile` (Caddy + the built frontend) | volume `caddy_data` - TLS certificates |

All three images run on Oracle's ARM (Ampere A1) machines as well as on x86.

## 1. Create the VM

1. Sign up at cloud.oracle.com. The home region is permanent; pick one near
   your users that lists Ampere A1 capacity.
2. **Compute → Instances → Create instance**
   - Image: **Canonical Ubuntu 24.04**
   - Shape: **VM.Standard.A1.Flex**, up to the Always Free limit (2 OCPU / 12 GB at the time of writing)
   - Networking: a public subnet with a public IPv4 address
   - SSH keys: upload your public key
3. **Open ports 80 and 443 in the cloud firewall.** Instance → Subnet →
   Security List → *Add Ingress Rules*: source `0.0.0.0/0`, TCP, destination
   port `80`; again for `443`.
4. **Idle reclamation.** Oracle may reclaim an Always Free instance that stays
   under 20% CPU, network and memory for 7 days. Upgrading the account to Pay
   As You Go is reported to prevent this while staying free within the limits.

## 2. Point a domain at it

Create two DNS **A records** to the VM's public IP, under one domain you own:

```
app.example.com  →  <public IP>
api.example.com  →  <public IP>
```

Both must be under the same registrable domain, so the session cookie is
same-site and works in every browser, Safari included.

## 3. Prepare the server

```bash
ssh ubuntu@<public IP>

# Oracle's Ubuntu image only allows SSH in its own firewall. Open 80 and 443
# just before its REJECT rule, and persist the change. Do this BEFORE
# installing Docker, so the saved rules do not include Docker's own chains.
N=$(sudo iptables -L INPUT --line-numbers -n | awk '$2 == "REJECT" { print $1; exit }')
sudo iptables -I INPUT "$N" -m state --state NEW -p udp --dport 443 -j ACCEPT
sudo iptables -I INPUT "$N" -m state --state NEW -p tcp --dport 443 -j ACCEPT
sudo iptables -I INPUT "$N" -m state --state NEW -p tcp --dport 80 -j ACCEPT
sudo netfilter-persistent save

# Docker Engine and the Compose plugin, from Docker's repository.
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker ubuntu
exit    # log out and back in so the group change applies
```

Check with `sudo iptables -L INPUT --line-numbers -n` that the three ACCEPT
rules sit above the `REJECT` line.

## 4. Get the code and configure it

```bash
ssh ubuntu@<public IP>
git clone https://github.com/imluffy000/CodeArmor.git
cd CodeArmor/deploy
cp .env.example .env
chmod 600 .env
nano .env
```

Fill in every empty value. Generate the secrets on the server:

```bash
openssl rand -hex 32   # POSTGRES_PASSWORD
openssl rand -hex 32   # SESSION_SECRET
docker run --rm python:3.11-slim sh -c \
  "pip -q install cryptography && python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'"
                       # TOKEN_ENCRYPTION_KEY
```

Keep a copy of `.env` somewhere safe. Losing `TOKEN_ENCRYPTION_KEY` makes
every stored GitHub token unreadable, so every user has to sign in again.

### GitHub OAuth App

GitHub → Settings → Developer settings → OAuth Apps → New OAuth App:

| Field | Value |
|---|---|
| Homepage URL | `https://app.example.com` |
| Authorization callback URL | `https://api.example.com/auth/github/callback` |

Put its client id and secret in `.env`. The callback must match `API_DOMAIN`
exactly, or GitHub answers `redirect_uri_mismatch`.

## 5. Start it

```bash
docker compose up -d --build
docker compose ps          # all three "running"; db and api "healthy"
docker compose logs -f api # Ctrl-C to stop following
```

The first build takes several minutes. Caddy requests both certificates on
first start; that needs DNS pointing at the VM and ports 80/443 open.

Database tables are created by the API on first start. There is nothing to
run by hand.

## 6. Check it

```bash
curl https://api.example.com/health   # {"status": "healthy", ...}
curl https://api.example.com/readyz   # "ready": true, config "ok", database "ok"
```

Then, in a private browser window, and again in Safari:

1. Open `https://app.example.com`, open a sample report without signing in
2. Sign in with GitHub
3. Connect a **public** repository, accept the data notice, review a pull request
4. Find the review under *Recent reviews*, reopen it
5. Sign out

Finally, restart the API in the middle of a review
(`docker compose restart api`) and confirm the browser shows
**The review was interrupted** with *Run it again*, and that the attempt
appears in history as interrupted.

## 7. Backups

```bash
./backup.sh --verify
```

That dumps the database to `deploy/backups/` and restores the dump into a
throwaway Postgres to prove it works. Do it once now. Then schedule a
nightly dump:

```bash
crontab -e
# 03:15 UTC every night
15 3 * * * cd /home/ubuntu/CodeArmor/deploy && ./backup.sh >> backups/backup.log 2>&1
```

Copy `deploy/backups/` off the VM regularly (Oracle Object Storage has an
Always Free tier). A backup on the same disk does not survive losing the VM.

**Restoring** (replaces the live database):

```bash
docker compose stop api
docker compose exec -T db psql -U codearmor -d postgres \
  -c "DROP DATABASE codearmor WITH (FORCE)" -c "CREATE DATABASE codearmor OWNER codearmor"
docker compose exec -T db pg_restore -U codearmor -d codearmor --no-owner < backups/<file>.dump
docker compose start api
```

## 8. Updating and rolling back

```bash
./update.sh             # back up, pull main, build, restart, check /readyz
./update.sh --rollback  # back to the previous build, no rebuild
```

Each build is tagged with its commit. A restart ends any review in progress;
it is recorded as interrupted and can be rerun.

Only deploy a commit whose CI run is green.

## Operating it

| Task | Command |
|---|---|
| Stop new reviews (kill switch) | set `REVIEWS_PAUSED=true` in `.env`, then `docker compose up -d api` |
| Change spend caps | edit `USER_DAILY_SPEND_LIMIT_USD` / `TOTAL_DAILY_SPEND_LIMIT_USD`, then `docker compose up -d api` |
| See logs | `docker compose logs --tail 200 api` |
| Restart everything | `docker compose restart` |
| Database shell | `docker compose exec db psql -U codearmor` |
| Disk used | `docker system df` |
| Free old images | `docker image prune` |

### Uptime and spend alerts

- **Uptime:** a free external monitor (UptimeRobot, Better Stack) checking
  `https://api.example.com/readyz` every 5 minutes, alerting by email.
- **Spend:** set a credit limit and email alert in your OpenRouter account.
  The in-app caps stop new reviews; the OpenRouter limit is the backstop if
  the app itself misbehaves.
- **Failure rate:** `GET /ops/usage?days=1` (signed in) shows failed agent
  runs per reviewer.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| Browser cannot connect at all | Port 80/443 closed: check the Security List **and** `iptables` |
| Caddy logs certificate errors | DNS does not point at this VM yet, or port 80 is closed |
| `/readyz` says config invalid | A required `.env` value is missing; the message names it |
| `/readyz` says database unreachable | `docker compose ps db`; check `POSTGRES_PASSWORD` has not changed since the first start |
| Signed in, but the app shows the login card | `APP_DOMAIN`/`API_DOMAIN` on different registrable domains with `COOKIE_SAMESITE=lax` |
| `redirect_uri_mismatch` from GitHub | OAuth App callback does not equal `https://API_DOMAIN/auth/github/callback` |
| Review progress arrives all at once at the end | Something between the browser and Caddy is buffering; `flush_interval -1` must stay in the Caddyfile |

`POSTGRES_PASSWORD` is only applied when the `pgdata` volume is first
created. To change it later, change it inside Postgres as well
(`ALTER ROLE codearmor PASSWORD '...'`), not only in `.env`.
