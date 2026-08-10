"""Discord bot for the Dogs and Bogs Minecraft servers.

Multi-server: every server is an entry in SERVERS_FILE (bot-servers.json on the
host, mounted at /servers.json). Each entry names its rcon port, log file,
events channel, and optional stats/world/gc-log paths. Adding a server = add an
entry + the mounts in compose.yml, recreate the bot.

Slash commands (restricted to ALLOWED_CHANNEL_ID if set):
  /invite <username>   whitelist a player on every server (leading "." allowed
                       for Bedrock/Floodgate names)
Commands are guild-scoped and synced on startup. The bot must be invited with
the applications.commands scope for them to appear.

Per server: tails the log and posts joins/leaves/denials/deaths/advancements/
start/stop to that server's events channel.

Automatic messages (each a single message edited in place, ids persisted under
/leaderboard/):
  SERVER_STATS_CHANNEL_ID   dashboard: host metrics + a section per server
  HOW_TO_JOIN_CHANNEL_ID    join instructions built from SERVERS_FILE
  LEADERBOARD_CHANNEL_ID    daily rolling leaderboards (servers with
                            "leaderboard": true; posted, not edited)

rcon passwords come from env: RCON_PASSWORD_<KEY> (e.g. RCON_PASSWORD_MODS),
falling back to RCON_PASSWORD (the survival password).
"""
import os
import re
import sys
import glob
import json
import time
import socket
import struct
import asyncio
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo
import discord
from discord import app_commands
from discord.ext import tasks

TOKEN = os.environ["DISCORD_TOKEN"]
SERVERS_FILE = os.environ.get("SERVERS_FILE", "/servers.json")
ALLOWED_CHANNEL = os.environ.get("ALLOWED_CHANNEL_ID", "").strip()

LEADERBOARD_CHANNEL = os.environ.get("LEADERBOARD_CHANNEL_ID", "").strip()
SERVER_STATS_CHANNEL = os.environ.get("SERVER_STATS_CHANNEL_ID", "").strip()
HOW_TO_JOIN_CHANNEL = os.environ.get("HOW_TO_JOIN_CHANNEL_ID", "").strip()

SERVER_NAME = os.environ.get("SERVER_NAME", "Dogs and Bogs")
POST_HOUR = int(os.environ.get("LEADERBOARD_HOUR", "12"))      # NZ local hour
STATS_REFRESH_MIN = int(os.environ.get("STATS_REFRESH_MIN", "5"))
STATE_DIR = os.environ.get("STATE_DIR", "/leaderboard")

NZ = ZoneInfo("Pacific/Auckland")
KEEP_DAYS = 31
WINDOWS = (("24h", 1), ("7d", 7), ("30d", 30))
MEDALS = ("\U0001F947", "\U0001F948", "\U0001F949")  # gold/silver/bronze
# (stat key, emoji, label, unit) — unit drives formatting
METRICS = (
    ("play_time", "⏱️", "Playtime",       "hours"),
    ("mined",     "⛏️", "Blocks mined",    "int"),
    ("diamonds",  "\U0001F48E",   "Diamonds mined",  "int"),
    ("deaths",    "\U0001F480",   "Deaths",          "int"),
    ("distance",  "\U0001F97E",   "Distance",        "km"),
)


# --- rcon client -------------------------------------------------------------
# Minimal Source-RCON implementation. The mcrcon package times out via
# SIGALRM, and a stray alarm firing inside the asyncio event loop kills the
# whole process; plain socket timeouts don't have that failure mode.

RCON_TIMEOUT = 5.0
_AUTH, _AUTH_RESP, _CMD, _RESP = 3, 2, 2, 0


def _rcon_send(sock, pkt_id, pkt_type, body):
    payload = struct.pack("<ii", pkt_id, pkt_type) + body.encode("utf-8") + b"\x00\x00"
    sock.sendall(struct.pack("<i", len(payload)) + payload)


def _rcon_recv(sock):
    def read(n):
        buf = b""
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("rcon connection closed")
            buf += chunk
        return buf
    (length,) = struct.unpack("<i", read(4))
    payload = read(length)
    pkt_id, _pkt_type = struct.unpack("<ii", payload[:8])
    return pkt_id, payload[8:-2].decode("utf-8", errors="replace")


def rcon_exec(host, port, password, cmds, timeout=RCON_TIMEOUT):
    """Auth then run cmds over one connection; returns list of responses."""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        _rcon_send(sock, 1, _AUTH, password)
        pkt_id, _body = _rcon_recv(sock)
        if pkt_id == -1:
            raise PermissionError("rcon auth failed")
        out = []
        for i, cmd in enumerate(cmds, start=2):
            _rcon_send(sock, i, _CMD, cmd)
            _pkt_id, body = _rcon_recv(sock)
            out.append(body)
        return out


class Server:
    """One Minecraft server from SERVERS_FILE."""

    def __init__(self, cfg):
        self.key = cfg["key"]
        self.name = cfg.get("name", self.key)
        self.emoji = cfg.get("emoji", "🌍")
        self.address = cfg.get("address", "")
        self.version = cfg.get("version", "")
        self.rcon_host = cfg.get("rcon_host", "127.0.0.1")
        self.rcon_port = int(cfg.get("rcon_port", 25575))
        self.rcon_pass = (os.environ.get(f"RCON_PASSWORD_{self.key.upper()}")
                          or os.environ["RCON_PASSWORD"])
        self.log_file = cfg.get("log_file", "")
        self.stats_dir = cfg.get("stats_dir", "")
        self.usercache = cfg.get("usercache", "")
        self.world_dir = cfg.get("world_dir", "")
        self.gc_log = cfg.get("gc_log", "")
        self.events_channel = cfg.get("events_channel_id", "").strip()
        self.leaderboard = bool(cfg.get("leaderboard")) and bool(self.stats_dir)
        self.join_info = cfg.get("join_info", [])

    def rcon(self, cmd: str) -> str:
        return rcon_exec(self.rcon_host, self.rcon_port, self.rcon_pass, [cmd])[0]

    def rcon_many(self, cmds):
        """Run several rcon commands over one connection. Raises if unreachable."""
        return rcon_exec(self.rcon_host, self.rcon_port, self.rcon_pass, cmds)

    def snap_file(self):
        # survival keeps the pre-multi-server filename so history carries over
        if self.key == "survival":
            return os.path.join(STATE_DIR, "snapshots.json")
        return os.path.join(STATE_DIR, f"snapshots-{self.key}.json")


with open(SERVERS_FILE) as _f:
    _CFG = json.load(_f)
SERVERS = [Server(c) for c in _CFG["servers"]]
MAP_URL = _CFG.get("map_url", "")

NAME = r"[A-Za-z0-9_]{3,16}"
# Leading "." is the Floodgate prefix for Bedrock players.
INVITE_RE = re.compile(rf"^\.?{NAME}$")
JOIN_RE = re.compile(rf"\]: (\.?{NAME}) joined the game")
LEFT_RE = re.compile(rf"\]: (\.?{NAME}) left the game")
DENY_RE = re.compile(rf"name=(\.?{NAME}).*?not white-?listed", re.IGNORECASE)

# Players whose events are never posted (admin in and out of the server all day).
# Server-level events (start/stop/watchdog) still post.
MUTED_PLAYERS = {"dkb_nz"}


def muted(name):
    return name.lower().lstrip(".") in MUTED_PLAYERS

# Significant events tailed from the server log. Death lines are a bare player
# name (no <chat> brackets) followed by a vanilla death phrase.
DEATH_PHRASES = (
    "was slain|was shot|was killed|was blown up|blew up|was struck by lightning|"
    "fell from|fell off|fell out|fell while|hit the ground|drowned|burned to death|"
    "went up in flames|walked into fire|tried to swim in lava|discovered the floor was lava|"
    "suffocated|starved to death|withered away|froze to death|was squashed|was poked|"
    "was impaled|experienced kinetic energy|went off with a bang|was skewered|died"
)
DEATH_RE = re.compile(rf"\]: (\.?{NAME}) ({DEATH_PHRASES})")
ADVANCE_RE = re.compile(
    rf"\]: (\.?{NAME}) has (made the advancement|reached the goal|completed the challenge) (\[.+\])")
START_RE = re.compile(r"\]: Done \([\d.]+s\)!")
STOP_RE = re.compile(r"\]: Stopping server")
WATCHDOG_RE = re.compile(r"Watchdog.*has not responded for (\d+) seconds")

DENY_COOLDOWN = 60      # seconds; suppress repeat denials from a reconnecting client
WATCHDOG_COOLDOWN = 300  # one stall warning per 5 min, not one per dump line

# Slash commands only — no message_content intent needed (the log tail reads the
# log file, not chat). Commands are guild-scoped at startup so they appear instantly.
intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


def strip_colour(s: str) -> str:
    """Drop Minecraft §-codes from rcon output."""
    return re.sub(r"§.", "", s)


def _wrong_channel(inter):
    """If a command channel is configured, gently reject use elsewhere."""
    if ALLOWED_CHANNEL and str(inter.channel_id) != ALLOWED_CHANNEL:
        return f"Use this in <#{ALLOWED_CHANNEL}>."
    return None


@tree.command(name="invite", description="Whitelist a player on every server")
@app_commands.describe(username="Minecraft username (Bedrock players: .Gamertag)")
async def invite_cmd(inter: discord.Interaction, username: str):
    if (m := _wrong_channel(inter)):
        await inter.response.send_message(m, ephemeral=True)
        return
    if not INVITE_RE.match(username):
        await inter.response.send_message(
            "Username must be 3-16 chars: letters, numbers, underscore "
            "(Bedrock names may start with a dot).", ephemeral=True)
        return
    await inter.response.defer(thinking=True)
    lines = []
    for srv in SERVERS:
        try:
            res = strip_colour(srv.rcon(f"whitelist add {username}")).strip()
            lines.append(f"{srv.emoji} {srv.name}: {res or 'added.'}")
        except Exception as e:
            lines.append(f"{srv.emoji} {srv.name}: failed ({e})")
    print(f"[invite] {inter.user} -> {username}", flush=True)
    await inter.followup.send(f"`{username}`\n" + "\n".join(lines))


@client.event
async def on_ready():
    # Guild-scoped sync = commands appear instantly (global sync can lag ~1h).
    guild = None
    for cid in (ALLOWED_CHANNEL, LEADERBOARD_CHANNEL, SERVER_STATS_CHANNEL):
        ch = client.get_channel(int(cid)) if cid else None
        if ch is not None and ch.guild is not None:
            guild = ch.guild
            break
    try:
        if guild:
            tree.copy_global_to(guild=guild)
            synced = await tree.sync(guild=guild)
        else:
            synced = await tree.sync()
        print(f"[bot] online as {client.user}; synced {len(synced)} slash commands "
              f"to {guild.name if guild else 'global'}", flush=True)
    except Exception as e:
        print(f"[bot] online as {client.user}; command sync FAILED: {e}", flush=True)
    if HOW_TO_JOIN_CHANNEL:
        try:
            await refresh_how_to_join()
        except Exception as e:
            print(f"[join] refresh failed: {e}", flush=True)


async def tail_access_log(srv: Server):
    """Poll one server's log and post its events to its channel."""
    await client.wait_until_ready()
    if not (srv.events_channel and srv.log_file):
        return
    channel = client.get_channel(int(srv.events_channel))
    if channel is None:
        print(f"[log:{srv.key}] channel {srv.events_channel} not found", flush=True)
        return

    last_deny = {}
    last_watchdog = 0.0
    pos = None      # byte offset; None until first stat (start at end, skip history)
    inode = None
    while not client.is_closed():
        try:
            st = os.stat(srv.log_file)
            if pos is None:
                pos, inode = st.st_size, st.st_ino
            elif st.st_ino != inode or st.st_size < pos:   # rotated or truncated
                pos, inode = 0, st.st_ino
            with open(srv.log_file, "r", errors="replace") as f:
                f.seek(pos)
                lines = f.readlines()
                pos = f.tell()
            for line in lines:
                # Discord-native timestamp: renders in each viewer's local TZ
                ts = f" — <t:{int(time.time())}:t>"
                m = JOIN_RE.search(line)
                if m:
                    if not muted(m.group(1)):
                        await channel.send(f"🟢 **{m.group(1)}** joined{ts}")
                    continue
                m = LEFT_RE.search(line)
                if m:
                    if not muted(m.group(1)):
                        await channel.send(f"🔴 **{m.group(1)}** left{ts}")
                    continue
                m = DENY_RE.search(line)
                if m:
                    name = m.group(1)
                    if muted(name):
                        continue
                    now = time.monotonic()
                    if now - last_deny.get(name, 0) > DENY_COOLDOWN:
                        last_deny[name] = now
                        await channel.send(
                            f"⛔ **{name}** tried to join but isn't whitelisted. "
                            f"Use `/invite {name}` to let them in.")
                    continue
                m = DEATH_RE.search(line)
                if m:
                    if not muted(m.group(1)):
                        detail = line.split("]: ", 1)[-1].strip()
                        await channel.send(f"💀 {detail}{ts}")
                    continue
                m = ADVANCE_RE.search(line)
                if m:
                    if not muted(m.group(1)):
                        await channel.send(
                            f"🏆 **{m.group(1)}** {m.group(2)} **{m.group(3)}**{ts}")
                    continue
                if START_RE.search(line):
                    await channel.send(f"✅ Server started{ts}")
                    continue
                if STOP_RE.search(line):
                    await channel.send(f"🛑 Server stopping{ts}")
                    continue
                m = WATCHDOG_RE.search(line)
                if m:
                    now = time.monotonic()
                    if now - last_watchdog > WATCHDOG_COOLDOWN:
                        last_watchdog = now
                        await channel.send(
                            f"⚠️ Server stalled (no tick for {m.group(1)}s){ts}")
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[log:{srv.key}] tail error: {e}", flush=True)
        await asyncio.sleep(3)


# --- Leaderboards -----------------------------------------------------------
# Vanilla stats/*.json are lifetime cumulative counters with no timestamps. To
# get rolling 24h/7d/30d windows we snapshot everyone's totals once a day (at
# post time) and diff against the snapshot from N days ago. Snapshots persist
# per server under STATE_DIR; we keep ~31 days and prune the rest.

def _load_names(srv: Server):
    """uuid -> current name, from the server's usercache.json."""
    try:
        with open(srv.usercache) as f:
            return {e["uuid"]: e["name"] for e in json.load(f)}
    except Exception:
        return {}


def _metrics_from(stats):
    """Reduce one player's stats blob to the counters we rank on."""
    s = stats.get("stats", {})
    custom = s.get("minecraft:custom", {})
    mined = s.get("minecraft:mined", {})

    def cust(*keys):
        for k in keys:
            if k in custom:
                return custom[k]
        return 0

    return {
        # play_time is ticks (1.17+); play_one_minute is the older key
        "play_time": cust("minecraft:play_time", "minecraft:play_one_minute"),
        "mined": sum(mined.values()),
        "diamonds": (mined.get("minecraft:diamond_ore", 0)
                     + mined.get("minecraft:deepslate_diamond_ore", 0)),
        "deaths": cust("minecraft:deaths"),
        "distance": sum(v for k, v in custom.items() if k.endswith("_one_cm")),
    }


def _current_totals(srv: Server):
    """uuid -> metrics, read live from every stats file."""
    out = {}
    for path in glob.glob(os.path.join(srv.stats_dir, "*.json")):
        uuid = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path) as f:
                out[uuid] = _metrics_from(json.load(f))
        except Exception as e:
            print(f"[lb:{srv.key}] read {path}: {e}", flush=True)
    return out


def _load_snaps(snap_file):
    try:
        with open(snap_file) as f:
            return json.load(f)
    except Exception:
        return []


def _save_snaps(snap_file, snaps):
    os.makedirs(os.path.dirname(snap_file), exist_ok=True)
    tmp = snap_file + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snaps, f)
    os.replace(tmp, snap_file)


def _baseline(snaps, today, days):
    """Snapshot to diff against for a window. Returns (players, since_start).
    Picks the newest snapshot on or before (today - days) for a true window.
    If none is old enough but earlier days exist, uses the earliest of those
    (partial window, since_start). If only today's snapshot exists (cold start),
    returns an empty baseline so deltas equal all-time totals."""
    target = today - timedelta(days=days)
    past = [s for s in snaps if date.fromisoformat(s["date"]) <= target]
    if past:
        return max(past, key=lambda s: s["date"])["players"], False
    prior = [s for s in snaps if date.fromisoformat(s["date"]) < today]
    if prior:
        return min(prior, key=lambda s: s["date"])["players"], True
    return {}, True   # cold start: baseline 0 -> show all-time totals


def _fmt(unit, v):
    if unit == "hours":
        return f"{v / 20 / 3600:.1f}h"      # ticks -> hours
    if unit == "km":
        return f"{v / 100000:.1f}km"        # cm -> km
    return f"{int(v):,}"


def _rank_line(label, current, base, key, unit, names):
    deltas = []
    for uuid, m in current.items():
        d = m.get(key, 0) - base.get(uuid, {}).get(key, 0)
        if d > 0:
            deltas.append((d, uuid))
    deltas.sort(reverse=True)
    if not deltas:
        return f"`{label:>4}` —"
    top = " · ".join(
        f"{MEDALS[i]} {names.get(uuid, uuid[:8])} {_fmt(unit, d)}"
        for i, (d, uuid) in enumerate(deltas[:3]))
    return f"`{label:>4}` {top}"


def build_leaderboard_embed(srv: Server):
    names = _load_names(srv)
    current = _current_totals(srv)
    snaps = _load_snaps(srv.snap_file())
    today = datetime.now(NZ).date()
    bases = {lbl: _baseline(snaps, today, days) for lbl, days in WINDOWS}

    e = discord.Embed(
        title=f"🏆 {srv.emoji} {srv.name} — Leaderboards",
        description=datetime.now(NZ).strftime("%a %d %b %Y"),
        colour=0x57F287)
    for key, emoji, label, unit in METRICS:
        lines = []
        for lbl, _days in WINDOWS:
            base, since_start = bases[lbl]
            tag = lbl + ("*" if since_start else "")
            lines.append(_rank_line(tag, current, base, key, unit, names))
        e.add_field(name=f"{emoji} {label}", value="\n".join(lines), inline=False)

    if any(since for _b, since in bases.values()):
        e.set_footer(text="* still building history — showing all data so far, not the full window yet")
    return e, current, snaps, today


async def post_leaderboard(channel, srv: Server):
    embed, current, snaps, today = build_leaderboard_embed(srv)
    await channel.send(embed=embed)
    # Record today's totals (replace if re-run same day), then prune old.
    snaps = [s for s in snaps if s["date"] != today.isoformat()]
    snaps.append({"date": today.isoformat(), "players": current})
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    _save_snaps(srv.snap_file(), [s for s in snaps if s["date"] >= cutoff])


@tasks.loop(time=dtime(hour=POST_HOUR, tzinfo=NZ))
async def daily_leaderboard():
    if not LEADERBOARD_CHANNEL:
        return
    channel = client.get_channel(int(LEADERBOARD_CHANNEL))
    if channel is None:
        print(f"[lb] channel {LEADERBOARD_CHANNEL} not found", flush=True)
        return
    for srv in SERVERS:
        if not srv.leaderboard:
            continue
        try:
            await post_leaderboard(channel, srv)
            print(f"[lb:{srv.key}] posted for {datetime.now(NZ).date()}", flush=True)
        except Exception as e:
            print(f"[lb:{srv.key}] post failed: {e}", flush=True)


@daily_leaderboard.before_loop
async def _before_leaderboard():
    await client.wait_until_ready()


# --- Server-stats dashboard -------------------------------------------------
# A single message in SERVER_STATS_CHANNEL, edited in place every few minutes:
# host hardware + one section per server. Host metrics come from /proc
# (loadavg/stat/meminfo/uptime are host-global even inside Docker) and statvfs
# on a bind-mounted path. Server sections come from rcon and the mounted paths.

# A G1 pause line ends with "<before>-><after>(<total>)", e.g. "8192M->2048M(12288M)".
# The middle figure is the live heap after that collection.
GC_HEAP_RE = re.compile(
    r"(\d+(?:\.\d+)?)([BKMGT])->(\d+(?:\.\d+)?)([BKMGT])\((\d+(?:\.\d+)?)([BKMGT])\)")
_UNIT = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def _read_gc_heap(gc_log):
    """Live (post-GC) heap from the most recent GC pause in the log.
    Returns (used_bytes, total_bytes) or None."""
    if not gc_log:
        return None
    try:
        size = os.path.getsize(gc_log)
        with open(gc_log, "r", errors="replace") as f:
            f.seek(max(0, size - 8192))    # tail; the latest pause is at the end
            lines = f.readlines()
    except Exception:
        return None
    last = None
    for line in lines:
        m = GC_HEAP_RE.search(line)
        if m:
            last = m
    if not last:
        return None
    used = float(last.group(3)) * _UNIT[last.group(4)]
    total = float(last.group(5)) * _UNIT[last.group(6)]
    return used, total


def _gb(b):
    return f"{b / 1024**3:.1f}"


def _dur(secs):
    secs = int(secs)
    d, r = divmod(secs, 86400)
    h, r = divmod(r, 3600)
    m, _ = divmod(r, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def _read_loadavg():
    with open("/proc/loadavg") as f:
        a = f.read().split()
    return float(a[0]), float(a[1]), float(a[2])


def _read_uptime():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def _read_mem():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            parts = line.split()
            info[parts[0].rstrip(":")] = int(parts[1])   # kB
    total = info["MemTotal"]
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    return (total - avail) * 1024, total * 1024          # used, total bytes


async def _cpu_percent():
    def snap():
        with open("/proc/stat") as f:
            vals = list(map(int, f.readline().split()[1:]))
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)   # idle + iowait
        return idle, sum(vals)
    i1, t1 = snap()
    await asyncio.sleep(1.0)
    i2, t2 = snap()
    dt, di = t2 - t1, i2 - i1
    return (1 - di / dt) * 100 if dt > 0 else 0.0


def _disk(path):
    s = os.statvfs(path)
    total = s.f_blocks * s.f_frsize
    free = s.f_bavail * s.f_frsize
    return total - free, total                            # used, total bytes


def _dir_size(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.path.getsize(os.path.join(root, fn))
            except OSError:
                pass
    return total


LIST_RE = re.compile(r"are (\d+) of a max of (\d+) players online:?\s*(.*)", re.I)
TPS_RE = re.compile(r"([\d.]+),\s*([\d.]+),\s*([\d.]+)")
GAMETIME_RE = re.compile(r"game time is (\d+)", re.I)
TICKS_PER_DAY = 24000


def _server_field(srv: Server):
    """Build one server's dashboard lines. Returns (lines, up)."""
    online = "?"
    players_line = ""
    tps_line = None
    day = None
    up = True
    try:
        listing, gametime = srv.rcon_many(["list", "time query gametime"])
        lm = LIST_RE.search(strip_colour(listing))
        if lm:
            online = f"{lm.group(1)}/{lm.group(2)}"
            players_line = lm.group(3).strip()
        gm = GAMETIME_RE.search(strip_colour(gametime))
        if gm:
            day = int(gm.group(1)) // TICKS_PER_DAY
        # Paper-only command; Fabric answers "Unknown command" and we skip the line.
        try:
            tm = TPS_RE.search(strip_colour(srv.rcon("tps")))
            if tm:
                tps_line = f"{tm.group(1)} / {tm.group(2)} / {tm.group(3)}"
        except Exception:
            pass
    except Exception:
        up = False

    lines = [f"Status `{'online' if up else 'OFFLINE'}`"]
    if up:
        lines.append(f"Players `{online}`" + (f" — {players_line}" if players_line else ""))
        if tps_line:
            lines.append(f"TPS `{tps_line}` (1m/5m/15m)")
        heap = _read_gc_heap(srv.gc_log)
        if heap:
            used, total = heap
            pct = used / total * 100 if total else 0
            lines.append(f"JVM heap `{_gb(used)} / {_gb(total)} GB` ({pct:.0f}% live)")
        if day is not None:
            lines.append(f"World age `{day:,} days`")
    if srv.version:
        lines.append(f"Version `{srv.version}`")
    if srv.world_dir:
        try:
            lines.append(f"World size `{_gb(_dir_size(srv.world_dir))} GB`")
        except Exception:
            pass
    if srv.address:
        lines.append(f"Join `{srv.address}`")
    return lines, up


def _world_aggregate(srv: Server):
    """Sum every player's stats into server-wide totals."""
    tot = {"play_time": 0, "mined": 0, "diamonds": 0, "deaths": 0, "distance": 0}
    players = _current_totals(srv)
    for m in players.values():
        for k in tot:
            tot[k] += m.get(k, 0)
    return tot, len(players)


async def build_server_stats_embed():
    load = _read_loadavg()
    cpu = await _cpu_percent()
    mem_used, mem_total = _read_mem()
    disk_used, disk_total = _disk(STATE_DIR)
    cores = os.cpu_count() or 1

    fields = []       # (name, lines)
    all_up = True
    for srv in SERVERS:
        lines, up = _server_field(srv)
        all_up = all_up and up
        fields.append((f"{srv.emoji} {srv.name}", lines))

    e = discord.Embed(
        title=f"📊 {SERVER_NAME} — Server stats",
        description=f"As at <t:{int(time.time())}:f>",   # renders in each viewer's local tz
        colour=0x57F287 if all_up else 0xED4245)
    e.add_field(name="🖥️ Host", value="\n".join([
        f"Uptime `{_dur(_read_uptime())}`",
        f"CPU `{cpu:.0f}%`",
        f"Load `{load[1]/cores*100:.0f}% / {load[2]/cores*100:.0f}%`  (5m / 15m avg)",
        f"RAM `{_gb(mem_used)} / {_gb(mem_total)} GB`  ({mem_used/mem_total*100:.0f}%)",
        f"Disk `{_gb(disk_used)} / {_gb(disk_total)} GB`  ({disk_used/disk_total*100:.0f}%)",
    ]), inline=False)
    for name, lines in fields:
        e.add_field(name=name, value="\n".join(lines), inline=False)

    for srv in SERVERS:
        if not srv.leaderboard:
            continue
        totals, tracked = _world_aggregate(srv)
        e.add_field(name=f"🌐 World totals ({srv.name.lower()}, all players)",
                    value="\n".join([
                        f"⏱️ Playtime `{totals['play_time']/20/3600:.0f}h`",
                        f"⛏️ Blocks mined `{totals['mined']:,}`",
                        f"💎 Diamonds `{totals['diamonds']:,}`",
                        f"💀 Deaths `{totals['deaths']:,}`",
                        f"🥾 Distance `{totals['distance']/100000:,.0f} km`",
                        f"👥 Players tracked `{tracked}`",
                    ]), inline=False)

    e.set_footer(text=f"Refreshes every {STATS_REFRESH_MIN} min")
    return e


def _load_msg_id(path):
    try:
        with open(path) as f:
            return json.load(f).get("id")
    except Exception:
        return None


def _save_msg_id(path, mid):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump({"id": mid}, f)


async def _upsert_message(channel_id, msg_file, embed):
    """Edit the tracked message in place, or send a fresh one if it's gone."""
    channel = client.get_channel(int(channel_id))
    if channel is None:
        print(f"[msg] channel {channel_id} not found", flush=True)
        return
    mid = _load_msg_id(msg_file)
    if mid:
        try:
            msg = await channel.fetch_message(mid)
            await msg.edit(embed=embed)
            return
        except Exception:
            pass   # message gone; fall through and post a fresh one
    sent = await channel.send(embed=embed)
    _save_msg_id(msg_file, sent.id)


STATS_MSG_FILE = os.path.join(STATE_DIR, "serverstats-msg.json")
JOIN_MSG_FILE = os.path.join(STATE_DIR, "howtojoin-msg.json")


async def refresh_server_stats():
    embed = await build_server_stats_embed()
    await _upsert_message(SERVER_STATS_CHANNEL, STATS_MSG_FILE, embed)


@tasks.loop(minutes=STATS_REFRESH_MIN)
async def server_stats_loop():
    if not SERVER_STATS_CHANNEL:
        return
    try:
        await refresh_server_stats()
    except Exception as e:
        print(f"[stats] refresh failed: {e}", flush=True)


@server_stats_loop.before_loop
async def _before_server_stats():
    await client.wait_until_ready()


# --- How-to-join ------------------------------------------------------------
# One message built from SERVERS_FILE, refreshed on startup so it tracks
# config changes (addresses, versions, mod list notes) without manual edits.

async def refresh_how_to_join():
    e = discord.Embed(
        title=f"👋 How to join {SERVER_NAME}",
        colour=0x5865F2)
    for srv in SERVERS:
        if srv.join_info:
            e.add_field(name=f"{srv.emoji} {srv.name}",
                        value="\n".join(f"- {line}" for line in srv.join_info),
                        inline=False)
    whitelist = ("All servers are whitelist-only. Anyone here can invite a "
                 "player: run `/invite <username>`"
                 + (f" in <#{ALLOWED_CHANNEL}>" if ALLOWED_CHANNEL else "")
                 + " (Bedrock players: `/invite .Gamertag`).")
    e.add_field(name="✅ Whitelist", value=whitelist, inline=False)
    if MAP_URL:
        e.add_field(name="🗺️ Live map", value=MAP_URL, inline=False)
    await _upsert_message(HOW_TO_JOIN_CHANNEL, JOIN_MSG_FILE, e)


async def main():
    async with client:
        for srv in SERVERS:
            client.loop.create_task(tail_access_log(srv))
        if LEADERBOARD_CHANNEL:
            daily_leaderboard.start()
        if SERVER_STATS_CHANNEL:
            server_stats_loop.start()
        await client.start(TOKEN)


async def post_leaderboard_once():
    """One-shot: post the leaderboards now, WITHOUT saving a snapshot (so the
    daily 12:00 baseline isn't disturbed). Pure REST, no gateway connection —
    safe to run while the main bot is up: docker exec mc-discord-bot
    python /app/bot.py --post-leaderboard"""
    async with client:
        await client.login(TOKEN)
        channel = await client.fetch_channel(int(LEADERBOARD_CHANNEL))
        for srv in SERVERS:
            if not srv.leaderboard:
                continue
            embed, _current, _snaps, _today = build_leaderboard_embed(srv)
            await channel.send(embed=embed)
            print(f"[lb:{srv.key}] posted (one-shot, no snapshot)", flush=True)


if "--post-leaderboard" in sys.argv:
    asyncio.run(post_leaderboard_once())
else:
    asyncio.run(main())
