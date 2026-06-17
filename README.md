# Dogs and Bogs

Self-hosted Paper Minecraft server, "Dogs and Bogs". Runs on an OCI Arm VM in
Docker (itzg image) with a Discord rcon bridge bot. Whitelist-only survival,
Java + Bedrock cross-play.

- **Connect**: `minecraft.dkb.nz` (159.13.57.100), Java port 25565, Bedrock 19132.
- **Host**: OCI `mc-server`, ap-sydney-1, VM.Standard.A1.Flex (4 OCPU / 24 GB).
- **Manage**: `ssh -i ~/.ssh/mc-oci ubuntu@159.13.57.100`, stack at `/opt/minecraft`.

See [AGENTS.md](AGENTS.md) for full topology, access, update workflow, and current
state (Paper version, Geyser/Bedrock status).

## Layout

| File | Purpose |
|------|---------|
| `compose.yml` | Docker stack: `minecraft` + `mc-discord-bot` |
| `minecraft-bot.py` | Discord ↔ rcon bridge |
| `*.env.example` | Secret templates (real `.env` files gitignored) |
| `server.properties.example` | World config, secrets redacted |
| `whitelist.json` / `ops.json` | Players / operators |
