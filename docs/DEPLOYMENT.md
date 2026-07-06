# Deployment

This repository is deployed by building the container directly on the target Linux host from a Git checkout. In the current setup, the host is `pfsensehost`, the checkout lives under `/mnt/nvmepool/docker`, and updates are pulled from GitHub before rebuilding.

The pfSense firewall is not the deployment target. It runs as a VM on the same machine; HLSS itself runs on the Linux host via Docker.

## How this deployment works

- Source of truth: GitHub repo `git@github.com:glmoritz/eink_lichess_hlss.git`
- Build location: direct `docker compose build` on `pfsensehost`
- Runtime: Docker Compose using `deploy/compose.yml`
- Update model: `git pull` on the host, rebuild locally, run migrations, restart

Important constraint:

- A deploy from `pfsensehost` only includes commits that already exist on GitHub.
- Uncommitted or unpushed changes in a local workstation checkout are not part of the deploy.

## Current production shape

- Deployment file: `deploy/compose.yml`
- Image build: local build on the host using `deploy/Dockerfile`
- Runtime port: `8000`
- Container name: `eink-hlss`
- Docker network: external `internal_containers`
- Fixed container IP: `172.30.0.49`
- Expected DNS name: `eink-hlss-chess.tutu.lan`
- Health endpoint: `/health`
- API base: `/api`

The production compose file assumes that:

- the `internal_containers` Docker network already exists;
- `postgres.tutu.lan` is reachable from that network;
- LLSS reaches HLSS via `http://eink-hlss-chess.tutu.lan:8000/api`;
- the repository root contains a production `.env` file.

## Required `.env` values

Start from `.env.example` and adjust at least these values for production:

```env
APP_ENV=production
DEBUG=false
SECRET_KEY=replace-with-a-long-random-secret

HOST=0.0.0.0
PORT=8000
PUBLIC_URL=http://eink-hlss-chess.tutu.lan:8000

DATABASE_URL=postgresql://lichess_hlss_root:...@postgres.tutu.lan:5432/eink_lichess_hlss
DATABASE_SCHEMA=lichess

LLSS_BASE_URL=http://<llss-host>/api
LLSS_API_TOKEN=...
HLSS_SHARED_KEY=...

RENDERER_BACKEND=auto
```

Notes:

- `PUBLIC_URL` is used when HLSS generates configuration links for devices.
- Production startup does not auto-create tables; run Alembic migrations explicitly.
- `RENDERER_BACKEND=auto` is the default and uses the PIL renderer where available.

## Host checkout path

Examples below assume this checkout path on `pfsensehost`:

```bash
/mnt/nvmepool/docker/eink_lichess_hlss
```

If your clone directory name differs, adjust the `cd` command accordingly.

## First deployment on the Linux host

If this is a fresh host checkout, clone the repo first and create the production `.env`.

If the host has Compose v2, use `docker compose ...`.
If it only has the standalone binary, use `docker-compose ...`.

```bash
ssh pfsensehost
cd /mnt/nvmepool/docker
git clone git@github.com:glmoritz/eink_lichess_hlss.git
cd eink_lichess_hlss
cp .env.example .env
# edit .env with production values

docker compose -f deploy/compose.yml build
docker compose -f deploy/compose.yml run --rm hlss alembic upgrade head
docker compose -f deploy/compose.yml up -d
```

If the repository is already cloned, skip the `git clone` step.

## Update procedure

This is the normal production update path when code is pulled from GitHub and rebuilt on the host:

```bash
ssh pfsensehost
cd /mnt/nvmepool/docker/eink_lichess_hlss
git pull --ff-only
docker compose -f deploy/compose.yml build
docker compose -f deploy/compose.yml run --rm hlss alembic upgrade head
docker compose -f deploy/compose.yml up -d
```

If there are no schema changes, the migration command is still safe to run.

## Release checklist

Before running the update procedure:

1. Make sure the desired commit is pushed to GitHub.
2. Make sure the host-side `.env` still contains the correct production values.
3. Confirm the `internal_containers` Docker network still exists on the host.
4. Confirm `postgres.tutu.lan` and LLSS are reachable from the host/container network.

## Verification

After deploy:

```bash
docker compose -f deploy/compose.yml ps
docker compose -f deploy/compose.yml logs --tail=100 hlss
curl http://eink-hlss-chess.tutu.lan:8000/health
```

Expected health response shape:

```json
{"status":"ok","version":"...","database":"connected"}
```

## Operational notes

- The production compose file pins the container to `172.30.0.49` on `internal_containers`.
- The build uses host networking for `RUN` steps because this Docker host has no usable default bridge network for package installs.
- The app serves the web configuration UI at `/configure/<instance-id>` and the device-facing API under `/api`.
- The production compose file sets `PORT=8000`, overriding the development-oriented default from `.env.example`.

## Fast redeploy reference

For a normal code-only update on `pfsensehost`:

```bash
ssh pfsensehost
cd /mnt/nvmepool/docker/eink_lichess_hlss
git pull --ff-only
docker compose -f deploy/compose.yml build
docker compose -f deploy/compose.yml run --rm hlss alembic upgrade head
docker compose -f deploy/compose.yml up -d
docker compose -f deploy/compose.yml ps
docker compose -f deploy/compose.yml logs --tail=100 hlss
```

## Troubleshooting

If the container builds but the service is not reachable:

- check that the `internal_containers` network exists;
- confirm the DNS entry for `eink-hlss-chess.tutu.lan` points to `172.30.0.49`;
- confirm `postgres.tutu.lan` is reachable from the host/network;
- inspect container logs with `docker compose -f deploy/compose.yml logs -f hlss`.

If the app starts but database requests fail, rerun:

```bash
docker compose -f deploy/compose.yml run --rm hlss alembic upgrade head
```