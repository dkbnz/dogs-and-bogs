# AGENTS.md — Dogs and Bogs Minecraft server

Operating guide for the "Dogs and Bogs" survival Minecraft server. This repo is
the source-of-truth config for a self-hosted Paper server running on Oracle Cloud
(OCI). The host runs the server in Docker via the itzg image; this repo holds the
compose file, the Discord bot, and the world-level config. Secrets and world data
stay on the host.

## What this is

A single OCI Arm VM hosting a public Paper Minecraft server plus a small Discord
rcon bridge bot. Java and Bedrock (via Geyser) cross-play, whitelist-only.

History: the server moved off the dkbnz homelab (Proxmox) to this OCI instance on
2026-06-06. It is intentionally NOT managed from the `dkbnz/homelab` repo. DNS
`A minecraft.dkb.nz -> 159.13.57.100` (OnlyDomains).

## Infrastructure

| Field        | Value                                                                 |
|--------------|-----------------------------------------------------------------------|
| Provider     | Oracle Cloud (OCI), tenancy on the **leighton** CLI profile           |
| Instance     | `mc-server`                                                           |
| Instance OCID| `ocid1.instance.oc1.ap-sydney-1.anzxsljrgfoh6aqc5fzfembwmnpht53wztnvv6tsbd3hgp3o2quphpjry3yq` |
| Shape        | VM.Standard.A1.Flex — 4 OCPU / 24 GB RAM (aarch64)                    |
| Region / AD  | ap-sydney-1 / `WzJz:AP-SYDNEY-1-AD-1`                                 |
| OS           | Ubuntu 24.04 (kernel `6.17.0-*-oracle`, aarch64)                      |
| Public IP    | 159.13.57.100                                                        |
| Private IP   | 10.10.0.234                                                          |
| Docker       | 29.5.3, Compose v5.1.4                                                |

## Access

- **SSH**: `ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100` (user `ubuntu`, passwordless
  sudo). The `mc-oci` key is the only one authorized — the default `id_ed25519`
  is rejected.
- **OCI CLI**: `oci ... --profile leighton --auth security_token`. Session-token
  auth; re-auth when expired:
  `oci session authenticate --profile-name leighton --region ap-sydney-1`.
- Server lives at `/opt/minecraft` on the host:
  - `compose.yml` — the two-service stack (mirrored here)
  - `minecraft.env` — `RCON_PASSWORD` (secret, not in repo)
  - `minecraft-bot.env` — `DISCORD_TOKEN`, `RCON_PASSWORD`, `ALLOWED_CHANNEL_ID` (secret)
  - `minecraft-bot.py` — Discord rcon bridge (mirrored here)
  - `data/` — world + server runtime (not in repo; backed up on host)
  - `backups/` — `tar.gz` snapshots of `data/`

## Stack

Two containers (`docker compose` in `/opt/minecraft`):

- **minecraft** — `itzg/minecraft-server:java25`. Paper, `MEMORY=12G`, Aikar flags,
  `TZ=Pacific/Auckland`. Ports: `25565/tcp` (Java), `19132/udp` (Bedrock/Geyser),
  `127.0.0.1:25575/tcp` (rcon, loopback only).
- **mc-discord-bot** — `python:3.12-slim`, `network_mode: host`, installs
  `discord.py` + `mcrcon` + `tzdata` at start and runs `minecraft-bot.py`. Bridges
  a Discord channel to the server over rcon on `127.0.0.1:25575`, and posts daily
  rolling leaderboards (see below). Mounts (read-only unless noted): the log,
  `world/players/stats/` (per-player stats; Paper nests these under `players/`),
  `usercache.json` (uuid→name), and a writable `data/leaderboard/` for snapshot
  history.

itzg resolves `VERSION` on every container start and downloads the matching Paper
build, so changing the version = edit `compose.yml` then recreate.

## Current state (2026-06-17)

- **Paper 26.2** (experimental/alpha build 15). Pinned via `VERSION: "26.2"` +
  `PAPER_CHANNEL: "experimental"`. Jumped from 26.1.2 because vanilla clients moved
  to 26.2 (protocol mismatch otherwise). 26.2 has no stable Paper build yet.
- **Geyser + Floodgate DISABLED** — they don't support 26.2 yet
  (`CraftItemStack.asBukkitCopy(...)` `NoSuchMethodException`, even on the latest
  Geyser 2.10.1-SNAPSHOT). Jars moved to `data/plugins/disabled-pending-26.2/`.
  **Bedrock cross-play is OFF until GeyserMC ships 26.2 support.** Java play works.
- Plugins otherwise present: spark (profiler), bStats. Whitelist on; `dkb_nz` is
  the sole op.

To restore Bedrock once GeyserMC updates 26.2:
```shell
ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100 'cd /opt/minecraft/data/plugins && \
  sudo curl -fsSL -o Geyser-Spigot.jar  "https://download.geysermc.org/v2/projects/geyser/versions/latest/builds/latest/downloads/spigot" && \
  sudo curl -fsSL -o floodgate-spigot.jar "https://download.geysermc.org/v2/projects/floodgate/versions/latest/builds/latest/downloads/spigot" && \
  sudo docker restart minecraft'
# then check logs for "[Geyser-Spigot] Done"
```

## Networking

- Host iptables (INPUT): allow `25565/tcp`, `19132/udp`, `22/tcp`, ICMP, lo,
  RELATED/ESTABLISHED; everything else REJECTed. rcon `25575` is loopback only.
- OCI NSG/security list must match (25565 tcp, 19132 udp). rcon is never exposed.
- No reverse proxy; direct public hosting.

## Common workflows

### Connect / drive the server
```shell
ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100
sudo docker ps
sudo docker exec minecraft rcon-cli list          # players online
sudo docker logs --tail 100 minecraft
```

### Change Paper version
Edit `VERSION` (and `PAPER_CHANNEL` if experimental) in `/opt/minecraft/compose.yml`,
then back up and recreate:
```shell
sudo docker exec minecraft rcon-cli save-all flush
TS=$(date +%Y%m%d-%H%M%S); sudo tar czf /opt/minecraft/backups/data-$TS.tar.gz -C /opt/minecraft data
sudo docker compose -f /opt/minecraft/compose.yml up -d minecraft
sudo docker logs -f minecraft        # wait for: Done (...)
```
Keep `compose.yml` in this repo in sync after the edit.

### Tracking client versions automatically
Paper *stable* always lags the client release by days, so being "inline at release"
means accepting experimental builds — and Geyser usually lags too. Options:
- Stable, auto: `VERSION: "LATEST"` (no `PAPER_CHANNEL`) + a nightly
  `docker compose up -d minecraft` cron → newest stable within ~a day.
- Bleeding edge: `VERSION: "LATEST"` + `PAPER_CHANNEL: "experimental"` + nightly
  recreate → inline at release, but alpha instability and frequent Geyser breakage.

### Backups
Manual `tar` of `/opt/minecraft/data` to `/opt/minecraft/backups`. World is ~370 MB,
full `data/` ~1.9 GB. (No scheduled backup cron yet — host crontab only has
`e2scrub_all` + `sysstat`.)

### Discord bot
`minecraft-bot.py` bridges a Discord channel to rcon. Restart after editing:
```shell
sudo docker restart mc-discord-bot
```

### Leaderboards
The bot posts a rolling leaderboard once a day at 12:00 NZ to a dedicated channel
(`LEADERBOARD_CHANNEL_ID`; unset = feature off). Metrics: playtime, blocks mined,
diamonds mined, deaths, distance — top 3 per metric across 24h / 7d / 30d.

Vanilla `world/stats/*.json` are lifetime cumulative counters, so the bot builds
windows by snapshotting everyone's totals at post time into
`data/leaderboard/snapshots.json` and diffing against the snapshot from N days
ago. It keeps ~31 days. Until that much history exists, longer windows show
"since first snapshot" (marked `*`). Deaths/mob-kills stay low while
`DIFFICULTY` is `peaceful` (no hostile mobs; mob kills are not shown for that
reason). `!leaderboard` in the command channel posts on demand (good for testing).

### Server-stats dashboard
The bot keeps one live message in `SERVER_STATS_CHANNEL_ID` (unset = off), edited
in place every `STATS_REFRESH_MIN` minutes (default 5) so it doesn't spam.
`/serverstats` forces a refresh. The message id is stored in
`data/leaderboard/serverstats-msg.json`; if that message is deleted the bot posts
a fresh one. Content:
- **Host** — uptime, load avg, CPU %, RAM, disk. Read from `/proc`
  (loadavg/stat/meminfo/uptime are host-global even inside the container) and
  `statvfs` on a bind-mounted path. No host agent needed.
- **Server** — online/offline, players online + names, TPS (1m/5m/15m), world age
  in days (from `time query gametime` ÷ 24000), version (`SERVER_VERSION` env —
  rcon `version` is async and returns "Checking version…", so it's unusable),
  world size on disk (the `/world` read-only mount).
- **World totals** — playtime, blocks mined, diamonds, deaths, distance summed
  across every player's stats file.

### Slash commands
All commands are Discord slash commands (guild-scoped, synced on startup):
`/invite`, `/who`, `/leaderboard`, `/serverstats`, and `/rcon <command>` (raw
console, Manage Server only — e.g. `/rcon time set day`). The bot must be invited
with the `applications.commands` scope. No `message_content` intent is used.

Deploy (mounts + env changed, so recreate not just restart):
```shell
scp -i ~/.ssh/mc-oci minecraft-bot.py compose.yml ubuntu@159.13.57.100:/tmp/
ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100 '
  sudo mkdir -p /opt/minecraft/data/leaderboard &&
  sudo install -m644 /tmp/minecraft-bot.py /opt/minecraft/minecraft-bot.py &&
  sudo install -m644 /tmp/compose.yml /opt/minecraft/compose.yml'
# add LEADERBOARD_CHANNEL_ID / SERVER_STATS_CHANNEL_ID / SERVER_VERSION to
# /opt/minecraft/minecraft-bot.env, then:
ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100 \
  'sudo docker compose -f /opt/minecraft/compose.yml up -d mc-discord-bot'
```

### Resource notes
- The dashboard's host RAM shows ~13 GB used mostly because the Minecraft JVM
  commits its whole heap at boot: `-Xms12G -Xmx12G` plus the Aikar flag
  `-XX:+AlwaysPreTouch` write every heap page up front, so RSS sits near 12.8 GB
  regardless of load. Live heap is far smaller (~2 GB with a few players). This is
  expected, not a leak. 12 GB is oversized for 4-10 players but left as-is since the
  box is single-purpose; `MEMORY: "6G"` in `compose.yml` would roughly halve it.
- To read live heap, TPS, tick times, CPU, or disk, use spark. Its report is only
  sent to a Player or the server console, never the rcon caller (rcon `spark health`
  returns just "Generating server health report…"). Send it through the console pipe
  (UID 1000 required) and read stdout:
  ```shell
  sudo docker exec -u 1000 minecraft mc-send-to-console spark health
  sudo docker logs --since 10s minecraft        # the report prints here
  ```
- The runtime is a trimmed JRE (`itzg/...:java25`): no `jcmd`/`jstat`/`jmap`/
  `jattach`/`javac` and no `jdk.attach` module, so live-JVM introspection from the
  host isn't possible. spark is the way in.

## Conventions

- Live host state is the source of truth; reconcile back into this repo after host
  changes (re-pull `compose.yml`, `minecraft-bot.py`, `whitelist.json`, `ops.json`).
- **Never commit secrets.** `minecraft.env` / `minecraft-bot.env` are gitignored;
  commit `*.example` templates instead. `server.properties.example` has the rcon
  password and management secret redacted.
- Plain, direct English in docs and commits.

## Files in this repo

```
compose.yml                  the two-service Docker stack (mirror of host)
minecraft.env.example        template for RCON_PASSWORD (real file gitignored)
minecraft-bot.env.example    template for Discord bot secrets (real file gitignored)
minecraft-bot.py             Discord <-> rcon bridge bot
server.properties.example    world-level config, secrets redacted (itzg regenerates live)
whitelist.json               allowed players
ops.json                     server operators
.gitignore                   excludes real .env files and data/
```
