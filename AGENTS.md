# AGENTS.md — Dogs and Bogs Minecraft server

Operating guide for the "Dogs and Bogs" survival Minecraft server. This repo is
the source-of-truth config for a self-hosted Paper server running on Oracle Cloud
(OCI). The host runs the server in Docker via the itzg image; this repo holds the
compose file, the Discord bot, and the world-level config. Secrets and world data
stay on the host.

## What this is

A single OCI Arm VM hosting a public Paper Minecraft server plus a small Discord
rcon bridge bot. Java and Bedrock cross-play, whitelist-only. On Paper 26.2
Bedrock runs through a standalone ViaProxy container (Geyser rides inside it),
not the Geyser Paper plugin — see "Bedrock cross-play (ViaProxy)" below. A
modded (Fabric) creative server on the same world seed as survival also runs on
the host — see "Modded server (Fabric)".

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
  - `compose.yml` — `minecraft`, `minecraft-mods`, `mc-discord-bot`, `caddy`, `mc-viaproxy` (mirrored here)
  - `minecraft.env` — `RCON_PASSWORD` (secret, not in repo)
  - `minecraft-mods.env` — `RCON_PASSWORD` for the mods server (secret, its own password)
  - `minecraft-bot.env` — `DISCORD_TOKEN`, `RCON_PASSWORD`, `ALLOWED_CHANNEL_ID` (secret)
  - `minecraft-bot.py` — Discord rcon bridge (mirrored here)
  - `data/` — survival world + server runtime (not in repo; backed up on host)
  - `data-mods/` — modded (Fabric) server world + runtime (not in repo)
  - `viaproxy/` — ViaProxy.jar, its Geyser plugin, and the generated Geyser config + `key.pem`
  - `backups/` — `tar.gz` snapshots of `data/`

## Stack

Five containers in `compose.yml` (`docker compose` in `/opt/minecraft`). (An
orphan `minecraft-creative` container — flat creative world, port 25566 — was
retired 2026-07-15; final backup `backups/data-creative-final-*.tar.gz`.)

- **minecraft** — `itzg/minecraft-server:java25`. Paper survival, `MEMORY=8G`
  (was 12G; cut 2026-07-15 to free RAM for `minecraft-mods` — live heap is ~2G),
  Aikar flags, `TZ=Pacific/Auckland`. Ports: `25565/tcp` (Java),
  `127.0.0.1:25575/tcp` (rcon, loopback only). Bedrock does NOT hit this container
  directly on 26.2 — it comes in via `mc-viaproxy` on `127.0.0.1:25565`.
- **minecraft-mods** — `itzg/minecraft-server:java25`, `TYPE=FABRIC`, `MEMORY=4G`.
  Fresh world generated from the survival seed on port `25567/tcp`. See
  "Modded server (Fabric)".
- **mc-discord-bot** — `python:3.12-slim`, `network_mode: host`, installs
  `discord.py` + `tzdata` at start and runs `minecraft-bot.py`. Multi-server:
  every server is an entry in `bot-servers.json` (mounted at `/servers.json`)
  naming its rcon port, log file, events channel, and optional
  stats/world/gc-log paths. Talks rcon on loopback (`25575` survival, `25576`
  mods) with a built-in socket rcon client (the `mcrcon` package's SIGALRM
  timeout kills the asyncio loop — do not reintroduce it). Mounts per server
  (read-only): logs, world, and for survival `world/players/stats/`,
  `usercache.json`, `gc.log`; one writable `data/leaderboard/` for snapshots
  and tracked message ids.
- **mc-viaproxy** — `eclipse-temurin:21-jre`, `network_mode: host`. Runs
  `ViaProxy.jar cli` with the Geyser-ViaProxy plugin. Owns `19132/udp` (Bedrock)
  and forwards to the survival server on `127.0.0.1:25565`. This is how Bedrock
  cross-play works on 26.2; details below.

- **caddy** (`mc-caddy`) — `caddy:2-alpine`. TLS front for the squaremap web map
  at `https://minecraft.dkb.nz`. Publishes `80` + `443`, proxies to squaremap's
  webserver (`minecraft:8080` on the compose network; 8080 is not published).
  Let's Encrypt cert auto-provisioned/renewed; certs persist in
  `/opt/minecraft/caddy/data`, config in `/opt/minecraft/caddy/Caddyfile`.

itzg resolves `VERSION` on every container start and downloads the matching Paper
build, so changing the version = edit `compose.yml` then recreate.

## Current state (2026-07-02)

- **Paper 26.2** (experimental/alpha). Pinned via `VERSION: "26.2"` +
  `PAPER_CHANNEL: "experimental"`. Jumped from 26.1.2 because vanilla clients moved
  to 26.2 (protocol mismatch otherwise). 26.2 has no stable Paper build yet.
- **Bedrock cross-play is BACK ON, via ViaProxy** (not the Geyser Paper plugin).
  Geyser-Spigot still crashes on 26.2 (`CraftItemStack.asBukkitCopy(...)` NMS
  break), so Geyser now runs inside the `mc-viaproxy` container instead. The old
  Geyser-Spigot jar is parked as `data/plugins/Geyser-Spigot.jar.26.1bak`;
  `floodgate-spigot.jar` still loads on the Paper server for Bedrock auth. See
  "Bedrock cross-play (ViaProxy)".
- **Floodgate** 2.2.5-SNAPSHOT loads as a Paper plugin. Bedrock usernames get a
  `.` prefix (`username-prefix: "."`), so a Bedrock player "Gamertag" joins as
  `.Gamertag` and must be whitelisted under that name.
- Other plugins: BentoBox, Chunky (chunk pregen, added 2026-07-08), squaremap
  (web map at https://minecraft.dkb.nz, added 2026-07-08), spark (profiler),
  bStats. `online-mode=true` (Floodgate
  lets Bedrock players skip Java/Mojang auth). Whitelist on; `dkb_nz` is the sole op.

## Networking

- Host iptables (INPUT): allow `25565/tcp` (Java survival), `25567/tcp` (Java
  mods), `19132/udp` (Bedrock, served by `mc-viaproxy`), `80/tcp` + `443/tcp`
  (Caddy, squaremap web map), `22/tcp`, ICMP, lo, RELATED/ESTABLISHED; everything
  else REJECTed. rcon `25575` is loopback only. Rules persisted via
  `netfilter-persistent save`.
- `mc-viaproxy` also binds `0.0.0.0:25568/tcp` (its Java entry) but that port is
  not opened in iptables, so it's not publicly reachable — Bedrock uses 19132/udp.
- OCI NSG/security list must match (25565 tcp, 25567 tcp, 80 tcp, 443 tcp,
  19132 udp). rcon is never exposed.
- Minecraft ports are direct public hosting (no proxy). The only reverse proxy
  is Caddy, fronting the squaremap web map on 80/443.

## Bedrock cross-play (ViaProxy)

Geyser can't load as a Paper plugin on 26.2, so Bedrock runs through a standalone
ViaProxy container. Path:

```
Bedrock client (19132/udp) -> Geyser (in ViaProxy) -> ViaProxy Via stack -> 127.0.0.1:25565 (Paper survival)
```

- **Container** `mc-viaproxy`, `eclipse-temurin:21-jre`, `network_mode: host`,
  working dir `/opt/minecraft/viaproxy`. Command:
  `java -Xmx1G -jar ViaProxy.jar cli --target-address 127.0.0.1:25565 --target-version 26.2`.
- **ViaProxy** 3.4.12 supports 26.2 (protocol 776) as a target. It loads the
  **Geyser-ViaProxy** plugin (Geyser 2.10.1), which binds Bedrock on `19132/udp`.
- **Auth is Floodgate.** Geyser's config is `auth-type: floodgate`; it signs join
  data with the same `key.pem` the backend Floodgate plugin holds, so Bedrock
  players skip Java/Mojang auth on this `online-mode=true` server.
- **Working dir contents** (host, `/opt/minecraft/viaproxy/`, not in repo):
  `ViaProxy.jar`, `plugins/Geyser-ViaProxy.jar`, the generated
  `plugins/Geyser/config.yml` + `key.pem`, and the Via `*.yml` configs.
- **Restart / recreate**:
  ```shell
  sudo docker restart mc-viaproxy                                   # quick bounce
  sudo docker compose -f /opt/minecraft/compose.yml up -d mc-viaproxy   # after compose edits
  sudo docker logs --tail 40 mc-viaproxy    # want: "Started Geyser on UDP port 19132" + "ViaProxy started successfully!"
  ```
- **Health check**: `19132/udp` should be held by the viaproxy java process:
  ```shell
  sudo ss -ulnp | grep 19132
  ```
  Occasional `recvAddress(...) Connection reset by peer` lines in the log are
  benign (dropped clients / port scans), not a fault.

## Modded server (Fabric)

A third server (`minecraft-mods` in `compose.yml`) for playing with mods, added
2026-07-15. Same terrain as survival: its world was generated fresh from the
survival seed (`SEED: "-3365963081350068414"`, read via rcon `seed`; the env var
only applies at first world creation). No player data, builds, or map progress
carries over — only the terrain matches.

- **Image** `itzg/minecraft-server:java25`, `TYPE=FABRIC`, `VERSION=26.2`,
  `MEMORY=4G`, `MODE=creative` (normal terrain from the survival seed; this
  replaced the old flat creative world, retired 2026-07-15). Survival dropped
  from 12G to 8G the same day to make room (24G host; AlwaysPreTouch commits
  the full heap at boot).
- **World / data** `/opt/minecraft/data-mods`.
- **Port** `25567/tcp` on the host (open in iptables + OCI NSG). Java only —
  no ViaProxy/Bedrock, no Discord bot, no Caddy.
- **rcon** on `127.0.0.1:25576` (loopback only, for the Discord bot), or
  `sudo docker exec minecraft-mods rcon-cli`. Its `RCON_PASSWORD` lives in
  `/opt/minecraft/minecraft-mods.env` (own secret, template
  `minecraft-mods.env.example`; the bot gets it as `RCON_PASSWORD_MODS`).
- **Whitelist** enforced via `WHITELIST` env (survival roster); `dkb_nz` is op.
- **Mods**: drop Fabric mod jars into `/opt/minecraft/data-mods/mods/` and
  `sudo docker restart minecraft-mods`. Client-side, players need Fabric loader
  plus the same content mods. Fabric API is the usual first dependency.

## Common workflows

### Connect / drive the server
```shell
ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100
sudo docker ps
sudo docker exec minecraft rcon-cli list          # players online
sudo docker logs --tail 100 minecraft
```

### Test Bedrock connectivity
Fastest path is a Bedrock client that accepts a raw IP (Windows 10/11, iOS,
Android) — Xbox/PS/Switch can't add servers by IP and need the DNS/BedrockConnect
trick. Server: `minecraft.dkb.nz` (or `159.13.57.100`), port `19132`.

1. Whitelist the Bedrock account under its Floodgate name (`.` prefix):
   ```shell
   sudo docker exec minecraft rcon-cli whitelist add .YourGamertag
   ```
2. From a phone/PC Bedrock client: Play → Servers → Add Server → address
   `minecraft.dkb.nz`, port `19132` → Save → join.
3. Confirm the join server-side:
   ```shell
   sudo docker exec minecraft rcon-cli list        # should show .YourGamertag
   sudo docker logs --tail 20 mc-viaproxy          # connection handshake
   ```
4. Xbox/console: set console DNS to a BedrockConnect resolver, launch Minecraft →
   Servers → pick any Featured Server → BedrockConnect menu → Connect to a Server
   → `minecraft.dkb.nz` : `19132`.

If the join fails: check `sudo ss -ulnp | grep 19132` (viaproxy must own it),
check the OCI NSG allows `19132/udp`, and check the name is whitelisted with the
leading dot.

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
`data/leaderboard/snapshots.json` (survival; other servers with
`leaderboard: true` get `snapshots-<key>.json`) and diffing against the snapshot
from N days ago. It keeps ~31 days. Until that much history exists, longer
windows show "since first snapshot" (marked `*`). Deaths/mob-kills stay low
while `DIFFICULTY` is `peaceful` (no hostile mobs; mob kills are not shown for
that reason). Post on demand (no snapshot saved, daily baseline untouched):
`sudo docker exec mc-discord-bot python /app/bot.py --post-leaderboard`.

### Server-stats dashboard
The bot keeps one live message in `SERVER_STATS_CHANNEL_ID` (unset = off), edited
in place every `STATS_REFRESH_MIN` minutes (default 5) so it doesn't spam. The
message id is stored in `data/leaderboard/serverstats-msg.json`; if that message
is deleted the bot posts a fresh one. One embed covering everything:
- **Host** — uptime, load avg, CPU %, RAM, disk. Read from `/proc`
  (loadavg/stat/meminfo/uptime are host-global even inside the container) and
  `statvfs` on a bind-mounted path. No host agent needed.
- **Per server** (one section each, from `bot-servers.json`) — online/offline,
  players online + names, TPS (Paper only; Fabric has no `tps` command, the
  line is skipped), live JVM heap (only if a `gc_log` is configured, see below),
  world age in days (from `time query gametime` ÷ 24000), version (config —
  rcon `version` is async and returns "Checking version…", so it's unusable),
  world size on disk, join address.
- **World totals** — playtime, blocks mined, diamonds, deaths, distance summed
  across every player's stats file (servers with `leaderboard: true`).

JVM heap is the *live* heap after the last GC (used / max, e.g. `2.0 GB / 12.0 GB`),
not the ~12.8 GB RSS the Host RAM line shows — that RSS is pinned near `-Xmx` by
`AlwaysPreTouch` and doesn't reflect what the server is actually using. The bot
reads it from the JVM's GC log: minecraft runs with `JVM_OPTS:
"-Xlog:gc:file=/data/gc.log:time"`, the bot mounts that file read-only at `/gc.log`
(`GC_LOG` env), and parses the `…->after(total)` figure off the most recent pause
line. No rcon, no spark, no console pipe (a spark report never comes back to the
rcon caller, and relocating the itzg console pipe off `/tmp` onto the bind mount
breaks console-command delivery on this build, so neither works). The number only
moves when a GC runs, which is the point: post-GC live set is the real "in use"
figure. `gc.log` is truncated on each JVM start; unset `GC_LOG` to drop the line.

### Slash commands
One command: `/invite <username>` — whitelists the player on every configured
server (accepts `.Gamertag` for Bedrock/Floodgate names). Restricted to
`ALLOWED_CHANNEL_ID` (#minecraft-general). `/who`, `/leaderboard`,
`/serverstats`, and `/rcon` were removed 2026-07-15 in the Discord-guild
migration; the dashboard and daily leaderboard run on timers instead. Commands
are guild-scoped, synced on startup; the bot needs the `applications.commands`
scope. No `message_content` intent is used.

### How-to-join message
The bot keeps one message in `HOW_TO_JOIN_CHANNEL_ID` built from each server's
`join_info` lines in `bot-servers.json` plus the whitelist how-to and map link.
Refreshed on startup, so join-info edits = edit `bot-servers.json`, recreate
the bot. Message id persists in `data/leaderboard/howtojoin-msg.json`.

Deploy — always `--force-recreate`: the bot's files are single-file bind
mounts, which track inodes. `install`/`scp` replace the host file with a new
inode, so the running container keeps the old content, and plain `up -d` /
`restart` won't remap it (compose only recreates on config changes, and the
mount is fixed at container creation).
```shell
scp -i ~/.ssh/mc-oci minecraft-bot.py bot-servers.json compose.yml ubuntu@159.13.57.100:/tmp/
ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100 '
  sudo install -m644 /tmp/minecraft-bot.py /opt/minecraft/minecraft-bot.py &&
  sudo install -m644 /tmp/bot-servers.json /opt/minecraft/bot-servers.json &&
  sudo install -m644 /tmp/compose.yml /opt/minecraft/compose.yml &&
  sudo docker compose -f /opt/minecraft/compose.yml up -d --force-recreate mc-discord-bot'
```
Bot env (`/opt/minecraft/minecraft-bot.env`): `DISCORD_TOKEN`, `RCON_PASSWORD`,
`RCON_PASSWORD_MODS`, `ALLOWED_CHANNEL_ID`, `LEADERBOARD_CHANNEL_ID`,
`SERVER_STATS_CHANNEL_ID`, `HOW_TO_JOIN_CHANNEL_ID`. Channel ids point at the
"Cult HQ" guild (migrated 2026-07-15); per-server events channels live in
`bot-servers.json`.

The JVM-heap line needs `gc.log` and the `JVM_OPTS` GC flag. The bot bind-mounts
`gc.log` read-only, so it must exist before the bot is (re)created, and minecraft
must be recreated to pick up `JVM_OPTS`. Recreating minecraft kicks online players
— back up and pick a quiet time (see "Change Paper version"). One-time setup:
```shell
ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100 '
  sudo touch /opt/minecraft/data/gc.log &&
  sudo chown 1000:1000 /opt/minecraft/data/gc.log &&
  sudo docker exec minecraft rcon-cli save-all flush &&
  sudo docker compose -f /opt/minecraft/compose.yml up -d minecraft mc-discord-bot'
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
compose.yml                  minecraft, minecraft-mods, mc-discord-bot, caddy, mc-viaproxy (mirror of host)
minecraft.env.example        template for RCON_PASSWORD (real file gitignored)
minecraft-mods.env.example   template for the mods server RCON_PASSWORD (real file gitignored)
minecraft-bot.env.example    template for Discord bot secrets (real file gitignored)
minecraft-bot.py             Discord bot: events, dashboard, leaderboards, /invite
bot-servers.json             bot's per-server config (rcon ports, paths, channels)
server.properties.example    world-level config, secrets redacted (itzg regenerates live)
whitelist.json               allowed players
ops.json                     server operators
.gitignore                   excludes real .env files and data/
```
