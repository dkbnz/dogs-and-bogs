"""Discord bot for the Minecraft server (CT 102).

Slash commands (restricted to ALLOWED_CHANNEL_ID if set):
  /invite <username>   add a player to the whitelist (whitelist add via rcon)
  /who                 list whitelisted players
  /leaderboard         post the rolling leaderboards now
  /rcon <command>      forward a raw command to the server console via rcon
                       (requires the Manage Server permission on Discord)
Commands are guild-scoped and synced on startup. The bot must be invited with
the applications.commands scope for them to appear.

Access log: tails the server log and posts events to LOG_CHANNEL_ID (defaults to
ALLOWED_CHANNEL_ID). Log file mounted read-only at /logs/latest.log.
Events: join/leave, denied (not whitelisted), deaths, advancements,
server start/stop, watchdog stalls.

Config via env: DISCORD_TOKEN, RCON_HOST, RCON_PORT, RCON_PASSWORD,
ALLOWED_CHANNEL_ID, LOG_CHANNEL_ID (optional), LOG_FILE (default /logs/latest.log).
"""
import os
import re
import glob
import json
import time
import asyncio
from datetime import datetime, date, time as dtime, timedelta
from zoneinfo import ZoneInfo
import discord
from discord import app_commands
from discord.ext import tasks
from mcrcon import MCRcon

TOKEN = os.environ["DISCORD_TOKEN"]
RCON_HOST = os.environ.get("RCON_HOST", "127.0.0.1")
RCON_PORT = int(os.environ.get("RCON_PORT", "25575"))
RCON_PASS = os.environ["RCON_PASSWORD"]
ALLOWED_CHANNEL = os.environ.get("ALLOWED_CHANNEL_ID", "").strip()
LOG_CHANNEL = os.environ.get("LOG_CHANNEL_ID", "").strip() or ALLOWED_CHANNEL
LOG_FILE = os.environ.get("LOG_FILE", "/logs/latest.log")

# Leaderboards: post once a day to its own channel. Empty = feature off.
LEADERBOARD_CHANNEL = os.environ.get("LEADERBOARD_CHANNEL_ID", "").strip()
STATS_DIR = os.environ.get("STATS_DIR", "/stats")              # world/stats/*.json
USERCACHE = os.environ.get("USERCACHE", "/usercache.json")     # uuid -> name
SNAP_FILE = os.environ.get("SNAP_FILE", "/leaderboard/snapshots.json")
SERVER_NAME = os.environ.get("SERVER_NAME", "Dogs and Bogs")
POST_HOUR = int(os.environ.get("LEADERBOARD_HOUR", "12"))      # NZ local hour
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

# Server-stats dashboard: a single message edited in place. Empty = feature off.
SERVER_STATS_CHANNEL = os.environ.get("SERVER_STATS_CHANNEL_ID", "").strip()
WORLD_DIR = os.environ.get("WORLD_DIR", "/world")              # mounted world dir
STATS_MSG_FILE = os.environ.get("STATS_MSG_FILE", "/leaderboard/serverstats-msg.json")
STATS_REFRESH_MIN = int(os.environ.get("STATS_REFRESH_MIN", "5"))
SERVER_VERSION = os.environ.get("SERVER_VERSION", "").strip()  # rcon 'version' is async/unusable

NAME = r"[A-Za-z0-9_]{3,16}"
NAME_RE = re.compile(rf"^{NAME}$")
JOIN_RE = re.compile(rf"\]: ({NAME}) joined the game")
LEFT_RE = re.compile(rf"\]: ({NAME}) left the game")
DENY_RE = re.compile(rf"name=({NAME}).*?not white-?listed", re.IGNORECASE)

# Significant events tailed from the server log. Death lines are a bare player
# name (no <chat> brackets) followed by a vanilla death phrase.
DEATH_PHRASES = (
    "was slain|was shot|was killed|was blown up|blew up|was struck by lightning|"
    "fell from|fell off|fell out|fell while|hit the ground|drowned|burned to death|"
    "went up in flames|walked into fire|tried to swim in lava|discovered the floor was lava|"
    "suffocated|starved to death|withered away|froze to death|was squashed|was poked|"
    "was impaled|experienced kinetic energy|went off with a bang|was skewered|died"
)
DEATH_RE = re.compile(rf"\]: ({NAME}) ({DEATH_PHRASES})")
ADVANCE_RE = re.compile(
    rf"\]: ({NAME}) has (made the advancement|reached the goal|completed the challenge) (\[.+\])")
START_RE = re.compile(r"\]: Done \([\d.]+s\)!")
STOP_RE = re.compile(r"\]: Stopping server")
WATCHDOG_RE = re.compile(r"Watchdog.*has not responded for (\d+) seconds")

DENY_COOLDOWN = 60      # seconds; suppress repeat denials from a reconnecting client
WATCHDOG_COOLDOWN = 300  # one stall warning per 5 min, not one per dump line
_last_deny = {}
_last_watchdog = 0.0

# Slash commands only — no message_content intent needed (the log tail reads the
# log file, not chat). Commands are guild-scoped at startup so they appear instantly.
intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


def rcon(cmd: str) -> str:
    with MCRcon(RCON_HOST, RCON_PASS, port=RCON_PORT) as m:
        return m.command(cmd)


def strip_colour(s: str) -> str:
    """Drop Minecraft §-codes from rcon output."""
    return re.sub(r"§.", "", s)


def _wrong_channel(inter):
    """If a command channel is configured, gently reject use elsewhere."""
    if ALLOWED_CHANNEL and str(inter.channel_id) != ALLOWED_CHANNEL:
        return f"Use this in <#{ALLOWED_CHANNEL}>."
    return None


@tree.command(name="invite", description="Add a player to the whitelist")
@app_commands.describe(username="Minecraft username (3-16 chars)")
async def invite_cmd(inter: discord.Interaction, username: str):
    if (m := _wrong_channel(inter)):
        await inter.response.send_message(m, ephemeral=True)
        return
    if not NAME_RE.match(username):
        await inter.response.send_message(
            "Username must be 3-16 chars: letters, numbers, underscore.", ephemeral=True)
        return
    await inter.response.defer(thinking=True)
    try:
        res = rcon(f"whitelist add {username}")
        print(f"[invite] {inter.user} -> {username}: {res!r}", flush=True)
        await inter.followup.send(f"`{username}` — {res or 'added to the whitelist.'}")
    except Exception as e:
        await inter.followup.send(f"Failed to add `{username}`: {e}")


@tree.command(name="who", description="List whitelisted players")
async def who_cmd(inter: discord.Interaction):
    if (m := _wrong_channel(inter)):
        await inter.response.send_message(m, ephemeral=True)
        return
    await inter.response.defer()
    try:
        out = rcon("whitelist list")
        await inter.followup.send(out or "(empty)")
    except Exception as e:
        await inter.followup.send(f"Failed: {e}")


@tree.command(name="leaderboard", description="Post the rolling leaderboards now")
async def leaderboard_cmd(inter: discord.Interaction):
    if (m := _wrong_channel(inter)):
        await inter.response.send_message(m, ephemeral=True)
        return
    ch = (client.get_channel(int(LEADERBOARD_CHANNEL)) if LEADERBOARD_CHANNEL
          else None) or inter.channel
    await inter.response.send_message(
        f"👀 Posting the leaderboards to <#{ch.id}>…", ephemeral=True)
    try:
        await post_leaderboard(ch)
    except Exception as e:
        await inter.followup.send(f"Failed: {e}", ephemeral=True)


@tree.command(name="rcon", description="Run a raw server console command (Manage Server only)")
@app_commands.describe(command="Console command without slash, e.g. 'time set day'")
async def rcon_cmd(inter: discord.Interaction, command: str):
    if (m := _wrong_channel(inter)):
        await inter.response.send_message(m, ephemeral=True)
        return
    # rcon is op-level (op, stop, whitelist remove), so require Manage Server.
    perms = getattr(inter.user, "guild_permissions", None)
    if not (perms and perms.manage_guild):
        await inter.response.send_message(
            "No. `/rcon` needs the Manage Server permission.", ephemeral=True)
        return
    await inter.response.defer()
    try:
        out = strip_colour(rcon(command)).strip() or "(no output)"
        if len(out) > 1900:
            out = out[:1900] + " …"
        print(f"[rcon] {inter.user}: {command} -> {out[:120]!r}", flush=True)
        await inter.followup.send(f"```{out}```")
    except Exception as e:
        await inter.followup.send(f"Failed: {e}")


@client.event
async def on_ready():
    # Guild-scoped sync = commands appear instantly (global sync can lag ~1h).
    guild = None
    for cid in (ALLOWED_CHANNEL, LEADERBOARD_CHANNEL):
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


async def tail_access_log():
    """Poll the server log and post joins/leaves/denials + significant events."""
    global _last_watchdog
    await client.wait_until_ready()
    if not LOG_CHANNEL:
        return
    channel = client.get_channel(int(LOG_CHANNEL))
    if channel is None:
        print(f"[log] channel {LOG_CHANNEL} not found", flush=True)
        return

    pos = None      # byte offset; None until first stat (start at end, skip history)
    inode = None
    while not client.is_closed():
        try:
            st = os.stat(LOG_FILE)
            if pos is None:
                pos, inode = st.st_size, st.st_ino
            elif st.st_ino != inode or st.st_size < pos:   # rotated or truncated
                pos, inode = 0, st.st_ino
            with open(LOG_FILE, "r", errors="replace") as f:
                f.seek(pos)
                lines = f.readlines()
                pos = f.tell()
            for line in lines:
                # Discord-native timestamp: renders in each viewer's local TZ
                ts = f" — <t:{int(time.time())}:t>"
                m = JOIN_RE.search(line)
                if m:
                    await channel.send(f"🟢 **{m.group(1)}** joined{ts}")
                    continue
                m = LEFT_RE.search(line)
                if m:
                    await channel.send(f"🔴 **{m.group(1)}** left{ts}")
                    continue
                m = DENY_RE.search(line)
                if m:
                    name = m.group(1)
                    now = time.monotonic()
                    if now - _last_deny.get(name, 0) > DENY_COOLDOWN:
                        _last_deny[name] = now
                        await channel.send(
                            f"⛔ **{name}** tried to join but isn't whitelisted. "
                            f"Use `/invite {name}` to let them in.")
                    continue
                m = DEATH_RE.search(line)
                if m:
                    detail = line.split("]: ", 1)[-1].strip()
                    await channel.send(f"💀 {detail}{ts}")
                    continue
                m = ADVANCE_RE.search(line)
                if m:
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
                    if now - _last_watchdog > WATCHDOG_COOLDOWN:
                        _last_watchdog = now
                        await channel.send(
                            f"⚠️ Server stalled (no tick for {m.group(1)}s){ts}")
        except FileNotFoundError:
            pass
        except Exception as e:
            print(f"[log] tail error: {e}", flush=True)
        await asyncio.sleep(3)


# --- Leaderboards -----------------------------------------------------------
# Vanilla stats/*.json are lifetime cumulative counters with no timestamps. To
# get rolling 24h/7d/30d windows we snapshot everyone's totals once a day (at
# post time) and diff against the snapshot from N days ago. Snapshots persist
# in SNAP_FILE; we keep ~31 days and prune the rest.

def _load_names():
    """uuid -> current name, from Paper's usercache.json."""
    try:
        with open(USERCACHE) as f:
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


def _current_totals():
    """uuid -> metrics, read live from every stats file."""
    out = {}
    for path in glob.glob(os.path.join(STATS_DIR, "*.json")):
        uuid = os.path.splitext(os.path.basename(path))[0]
        try:
            with open(path) as f:
                out[uuid] = _metrics_from(json.load(f))
        except Exception as e:
            print(f"[lb] read {path}: {e}", flush=True)
    return out


def _load_snaps():
    try:
        with open(SNAP_FILE) as f:
            return json.load(f)
    except Exception:
        return []


def _save_snaps(snaps):
    os.makedirs(os.path.dirname(SNAP_FILE), exist_ok=True)
    tmp = SNAP_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snaps, f)
    os.replace(tmp, SNAP_FILE)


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


def build_leaderboard_embed():
    names = _load_names()
    current = _current_totals()
    snaps = _load_snaps()
    today = datetime.now(NZ).date()
    bases = {lbl: _baseline(snaps, today, days) for lbl, days in WINDOWS}

    e = discord.Embed(
        title=f"🏆 {SERVER_NAME} — Leaderboards",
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


async def post_leaderboard(channel):
    embed, current, snaps, today = build_leaderboard_embed()
    await channel.send(embed=embed)
    # Record today's totals (replace if re-run same day), then prune old.
    snaps = [s for s in snaps if s["date"] != today.isoformat()]
    snaps.append({"date": today.isoformat(), "players": current})
    cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
    _save_snaps([s for s in snaps if s["date"] >= cutoff])


@tasks.loop(time=dtime(hour=POST_HOUR, tzinfo=NZ))
async def daily_leaderboard():
    if not LEADERBOARD_CHANNEL:
        return
    channel = client.get_channel(int(LEADERBOARD_CHANNEL))
    if channel is None:
        print(f"[lb] channel {LEADERBOARD_CHANNEL} not found", flush=True)
        return
    try:
        await post_leaderboard(channel)
        print(f"[lb] posted for {datetime.now(NZ).date()}", flush=True)
    except Exception as e:
        print(f"[lb] post failed: {e}", flush=True)


@daily_leaderboard.before_loop
async def _before_leaderboard():
    await client.wait_until_ready()


# --- Server-stats dashboard -------------------------------------------------
# A single message in SERVER_STATS_CHANNEL, edited in place every few minutes,
# showing host hardware + Minecraft world stats. Host metrics come from /proc
# (loadavg/stat/meminfo/uptime are host-global even inside Docker) and statvfs
# on a bind-mounted path. World stats come from rcon and the stats files.

def rcon_many(cmds):
    """Run several rcon commands over one connection. Raises if unreachable."""
    with MCRcon(RCON_HOST, RCON_PASS, port=RCON_PORT) as m:
        return [m.command(c) for c in cmds]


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


def _world_aggregate():
    """Sum every player's stats into server-wide totals."""
    tot = {"play_time": 0, "mined": 0, "diamonds": 0, "deaths": 0, "distance": 0}
    players = _current_totals()
    for m in players.values():
        for k in tot:
            tot[k] += m.get(k, 0)
    return tot, len(players)


async def build_server_stats_embed():
    # Host
    load = _read_loadavg()
    cpu = await _cpu_percent()
    mem_used, mem_total = _read_mem()
    disk_used, disk_total = _disk(STATS_MSG_FILE.rsplit("/", 1)[0] or "/leaderboard")
    cores = os.cpu_count() or 1

    # Minecraft via rcon
    online = "?"
    players_line = ""
    tps_line = "—"
    day = None
    up = True
    try:
        listing, tps, gametime = rcon_many(["list", "tps", "time query gametime"])
        lm = LIST_RE.search(strip_colour(listing))
        if lm:
            online = f"{lm.group(1)}/{lm.group(2)}"
            players_line = lm.group(3).strip()
        tm = TPS_RE.search(strip_colour(tps))
        if tm:
            tps_line = f"{tm.group(1)} / {tm.group(2)} / {tm.group(3)}"
        gm = GAMETIME_RE.search(strip_colour(gametime))
        if gm:
            day = int(gm.group(1)) // TICKS_PER_DAY
    except Exception:
        up = False

    totals, tracked = _world_aggregate()
    try:
        world_size = _dir_size(WORLD_DIR)
    except Exception:
        world_size = None

    e = discord.Embed(
        title=f"📊 {SERVER_NAME} — Server stats",
        description=f"As at <t:{int(time.time())}:f>",   # renders in each viewer's local tz
        colour=0x57F287 if up else 0xED4245)
    e.add_field(name="🖥️ Host", value="\n".join([
        f"Uptime `{_dur(_read_uptime())}`",
        f"CPU `{cpu:.0f}%`",
        f"Load `{load[1]/cores*100:.0f}% / {load[2]/cores*100:.0f}%`  (5m / 15m avg)",
        f"RAM `{_gb(mem_used)} / {_gb(mem_total)} GB`  ({mem_used/mem_total*100:.0f}%)",
        f"Disk `{_gb(disk_used)} / {_gb(disk_total)} GB`  ({disk_used/disk_total*100:.0f}%)",
    ]), inline=False)

    srv = [f"Status `{'online' if up else 'OFFLINE'}`"]
    if up:
        srv.append(f"Players `{online}`" + (f" — {players_line}" if players_line else ""))
        srv.append(f"TPS `{tps_line}` (1m/5m/15m)")
        if day is not None:
            srv.append(f"World age `{day:,} days`")
    if SERVER_VERSION:
        srv.append(f"Version `{SERVER_VERSION}`")
    if world_size is not None:
        srv.append(f"World size `{_gb(world_size)} GB`")
    e.add_field(name="🌍 Server", value="\n".join(srv), inline=False)

    e.add_field(name="🌐 World totals (all players)", value="\n".join([
        f"⏱️ Playtime `{totals['play_time']/20/3600:.0f}h`",
        f"⛏️ Blocks mined `{totals['mined']:,}`",
        f"💎 Diamonds `{totals['diamonds']:,}`",
        f"💀 Deaths `{totals['deaths']:,}`",
        f"🥾 Distance `{totals['distance']/100000:,.0f} km`",
        f"👥 Players tracked `{tracked}`",
    ]), inline=False)

    e.set_footer(text=f"Refreshes every {STATS_REFRESH_MIN} min")
    return e


def _load_stats_msg_id():
    try:
        with open(STATS_MSG_FILE) as f:
            return json.load(f).get("id")
    except Exception:
        return None


def _save_stats_msg_id(mid):
    os.makedirs(os.path.dirname(STATS_MSG_FILE), exist_ok=True)
    with open(STATS_MSG_FILE, "w") as f:
        json.dump({"id": mid}, f)


async def refresh_server_stats():
    """Edit the dashboard message in place, or send it if it doesn't exist."""
    channel = client.get_channel(int(SERVER_STATS_CHANNEL))
    if channel is None:
        print(f"[stats] channel {SERVER_STATS_CHANNEL} not found", flush=True)
        return
    embed = await build_server_stats_embed()
    mid = _load_stats_msg_id()
    if mid:
        try:
            msg = await channel.fetch_message(mid)
            await msg.edit(embed=embed)
            return
        except Exception:
            pass   # message gone; fall through and post a fresh one
    sent = await channel.send(embed=embed)
    _save_stats_msg_id(sent.id)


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


@tree.command(name="serverstats", description="Refresh the server-stats dashboard now")
async def serverstats_cmd(inter: discord.Interaction):
    if (m := _wrong_channel(inter)):
        await inter.response.send_message(m, ephemeral=True)
        return
    if not SERVER_STATS_CHANNEL:
        await inter.response.send_message(
            "Server-stats channel isn't configured.", ephemeral=True)
        return
    await inter.response.send_message(
        f"👀 Refreshing <#{SERVER_STATS_CHANNEL}>…", ephemeral=True)
    try:
        await refresh_server_stats()
    except Exception as e:
        await inter.followup.send(f"Failed: {e}", ephemeral=True)


async def main():
    async with client:
        client.loop.create_task(tail_access_log())
        if LEADERBOARD_CHANNEL:
            daily_leaderboard.start()
        if SERVER_STATS_CHANNEL:
            server_stats_loop.start()
        await client.start(TOKEN)


asyncio.run(main())
