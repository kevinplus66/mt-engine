# MT-Engine Deployment Skill (Irreducible Operational Rules)

Executable source of truth: `.env.example`, `docker-compose.yml`, `scripts/deploy-nas.sh`, `scripts/verify-deploy.sh`.

## Pre-Flight Confirmation
Before touching a live host, confirm with the user: target host/SSH access, install path, existing deployment preservation, whether PILOT auto-download/cleanup should be enabled, LAN vs reverse-proxy auth plan, and whether the host can pull Docker Hub images (use `PREBUILT_IMAGE_ARCHIVE` with `scripts/deploy-nas.sh` if offline; suggest a Docker mirror if builds fail on mainland China networks).

## Safety Rules
- Never delete `.env`, `data/`, download folders, or qBittorrent state by default.
- During post-deploy verification, run `./scripts/verify-deploy.sh` (read-only GETs only). Never invoke `/api/pilot/run-download`, `/api/pilot/run-cleanup`, `/api/panel/torrents/{delete,pause,resume}`, or `/api/auto-delete/toggle` without explicit on-the-spot authorization.
- In Docker, `QBITTORRENT_URL` must use the host LAN IP, not `localhost`. Pin the qBittorrent image tag (4.6.7 known-good; 5.x supported).
- If deploy or health checks fail, stop and report — do not reset the repo or wipe data.
