"""
HELLFIRE / XYNOS Web Control Dashboard (Olympus & Carl-bot Style)
Self-contained aiohttp web server + SPA UI with secure Discord session auth.
"""

import os
import re
import time
import hmac
import html
import json
import secrets
import hashlib
import urllib.parse
import asyncio
import datetime
import discord
from aiohttp import web, ClientSession

# Magic login tokens & short access PINs issued by Discord /dashboard command
# code -> {"user_id": int, "guild_id": int | None, "expires_at": float}
_PENDING_AUTH_CODES: dict[str, dict] = {}
_PENDING_PIN_MAP: dict[str, str] = {}  # uppercase pin -> code
_OAUTH_STATES: dict[str, float] = {}

_SESSION_COOKIE_NAME = "hellfire_dash_session"
_SESSION_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days
_ACTIVE_PORT: int = 8080


def get_active_dashboard_port() -> int:
    return _ACTIVE_PORT


def set_active_dashboard_port(port: int):
    global _ACTIVE_PORT
    _ACTIVE_PORT = port


def get_dashboard_base_url(port: int | None = None) -> str:
    env_url = os.getenv("DASHBOARD_URL", "").strip().rstrip("/")
    if env_url:
        return env_url
    p = port or _ACTIVE_PORT or 8080
    return f"http://127.0.0.1:{p}"


def _load_or_create_secret(base_dir: str) -> bytes:
    env_secret = os.getenv("DASHBOARD_SECRET", "").strip()
    if env_secret:
        return hashlib.sha256(env_secret.encode("utf-8")).digest()
    secret_path = os.path.join(base_dir, ".dashboard_secret")
    if os.path.exists(secret_path):
        try:
            with open(secret_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
                if len(raw) >= 32:
                    return bytes.fromhex(raw) if re.fullmatch(r"[0-9a-fA-F]{64}", raw) else hashlib.sha256(raw.encode("utf-8")).digest()
        except Exception:
            pass
    new_hex = secrets.token_hex(32)
    try:
        with open(secret_path, "w", encoding="utf-8") as f:
            f.write(new_hex)
    except Exception:
        pass
    return bytes.fromhex(new_hex)


def _prune_expired_codes():
    now = time.time()
    for code in [k for k, v in _PENDING_AUTH_CODES.items() if v["expires_at"] < now]:
        _PENDING_AUTH_CODES.pop(code, None)
    for pin, code in list(_PENDING_PIN_MAP.items()):
        if code not in _PENDING_AUTH_CODES:
            _PENDING_PIN_MAP.pop(pin, None)
    for st, exp in list(_OAUTH_STATES.items()):
        if exp < now:
            _OAUTH_STATES.pop(st, None)


def issue_dashboard_login(user_id: int, guild_id: int | None = None, ttl_seconds: int = 900) -> tuple[str, str, str]:
    """Generate a single-use magic URL + short 8-char access PIN for an authorized Discord admin."""
    _prune_expired_codes()
    code = secrets.token_urlsafe(24)
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    pin = "".join(secrets.choice(alphabet) for _ in range(8))
    expires_at = time.time() + ttl_seconds

    _PENDING_AUTH_CODES[code] = {
        "user_id": int(user_id),
        "guild_id": int(guild_id) if guild_id else None,
        "expires_at": expires_at,
    }
    _PENDING_PIN_MAP[pin] = code

    base = get_dashboard_base_url()
    qs = f"code={urllib.parse.quote(code)}"
    if guild_id:
        qs += f"&guild={guild_id}"
    return f"{base}/auth?{qs}", pin, code


def _sign_session(secret_key: bytes, user_id: int) -> str:
    exp = int(time.time() + _SESSION_TTL_SECONDS)
    payload = f"{int(user_id)}.{exp}"
    sig = hmac.new(secret_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _verify_session(secret_key: bytes, cookie_val: str | None) -> int | None:
    if not cookie_val:
        return None
    parts = cookie_val.split(".")
    if len(parts) != 3:
        return None
    uid_str, exp_str, sig = parts
    if not (uid_str.isdigit() and exp_str.isdigit()):
        return None
    payload = f"{uid_str}.{exp_str}"
    expected_sig = hmac.new(secret_key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None
    if int(exp_str) < int(time.time()):
        return None
    return int(uid_str)


def _get_session_user(request: web.Request, secret_key: bytes) -> int | None:
    cookie_val = request.cookies.get(_SESSION_COOKIE_NAME)
    return _verify_session(secret_key, cookie_val)


def _guild_has_access(ctx: dict, guild: discord.Guild, user_id: int) -> bool:
    return bool(guild and ctx["is_user_admin"](user_id, guild))


def _guild_is_owner_tier(ctx: dict, guild: discord.Guild, user_id: int) -> bool:
    return bool(guild and ctx["is_server_owner_or_extraowner"](guild, user_id))


def _serialize_channel(ch: discord.abc.GuildChannel, bot_member: discord.Member | None) -> dict:
    cat_name = ch.category.name if getattr(ch, "category", None) else "No Category"
    cat_pos = ch.category.position if getattr(ch, "category", None) else -1
    perms = ch.permissions_for(bot_member) if bot_member else None
    return {
        "id": str(ch.id),
        "name": ch.name,
        "type": "announcement" if getattr(ch, "type", None) == discord.ChannelType.news else (
            "voice" if isinstance(ch, (discord.VoiceChannel, discord.StageChannel)) else "text"
        ),
        "category": cat_name,
        "cat_pos": cat_pos,
        "position": getattr(ch, "position", 0),
        "can_send": bool(perms.send_messages and perms.embed_links) if perms else True,
        "can_react": bool(perms.add_reactions) if perms else True,
    }


def _serialize_role(r: discord.Role, bot_top: discord.Role | None, ctx: dict) -> dict:
    return {
        "id": str(r.id),
        "name": r.name,
        "position": r.position,
        "color": f"#{r.color.value:06x}" if r.color and r.color.value else "#99aab5",
        "managed": r.managed,
        "is_default": r.is_default(),
        "is_separator": ctx["is_separator_role_name"](r.name),
        "assignable": (
            not r.is_default()
            and not r.managed
            and not ctx["is_separator_role_name"](r.name)
            and (not bot_top or r < bot_top)
        ),
        "above_bot": bool(bot_top and r >= bot_top),
        "member_count": len(getattr(r, "members", []) or []),
    }


def _serialize_emoji(em: discord.Emoji) -> dict:
    return {
        "id": str(em.id),
        "name": em.name,
        "animated": em.animated,
        "url": str(em.url),
        "markup": str(em),
    }


def _build_guild_snapshot(ctx: dict, guild: discord.Guild, user_id: int) -> dict:
    bot = ctx["bot"]
    bot_member = guild.me or (guild.get_member(bot.user.id) if bot.user else None)
    bot_top = bot_member.top_role if bot_member else None

    text_channels = sorted(
        list(guild.text_channels),
        key=lambda c: (c.category.position if c.category else -1, c.position, c.id),
    )
    voice_channels = sorted(
        list(guild.voice_channels) + list(guild.stage_channels),
        key=lambda c: (c.category.position if c.category else -1, c.position, c.id),
    )
    roles_sorted = sorted(list(guild.roles), key=lambda r: r.position, reverse=True)

    # Human members sample/search list (top 300 sorted cleanly for dropdown pickers)
    humans = [m for m in guild.members if not m.bot]
    humans.sort(key=lambda m: (m.top_role.position if m.top_role else 0, m.display_name.lower()), reverse=True)

    return {
        "guild": {
            "id": str(guild.id),
            "name": guild.name,
            "icon": guild.icon.url if guild.icon else None,
            "banner": guild.banner.url if guild.banner else None,
            "member_count": guild.member_count or len(guild.members),
            "human_count": len(humans),
            "bot_count": sum(1 for m in guild.members if m.bot),
            "voice_members": sum(len(vc.members) for vc in guild.voice_channels),
            "text_channel_count": len(text_channels),
            "voice_channel_count": len(voice_channels),
            "role_count": len(roles_sorted),
            "emoji_count": len(guild.emojis),
            "bot_top_role": bot_top.name if bot_top else "Unknown",
            "bot_top_pos": bot_top.position if bot_top else 0,
            "is_owner_tier": _guild_is_owner_tier(ctx, guild, user_id),
        },
        "channels": [_serialize_channel(c, bot_member) for c in text_channels],
        "voice_channels": [_serialize_channel(c, bot_member) for c in voice_channels],
        "roles": [_serialize_role(r, bot_top, ctx) for r in roles_sorted if not r.is_default()],
        "emojis": [_serialize_emoji(e) for e in guild.emojis if getattr(e, "available", True)],
        "members": [
            {
                "id": str(m.id),
                "name": m.name,
                "display_name": m.display_name,
                "avatar": m.display_avatar.url if m.display_avatar else None,
            }
            for m in humans[:400]
        ],
    }


def create_dashboard_app(ctx: dict) -> web.Application:
    """Create the aiohttp Application wired directly into bot.py state & helpers."""
    bot = ctx["bot"]
    base_dir = ctx["base_dir"]
    secret_key = _load_or_create_secret(base_dir)

    app = web.Application()

    async def require_auth(request: web.Request) -> int | None:
        return _get_session_user(request, secret_key)

    async def get_authorized_guild(request: web.Request, owner_only: bool = False):
        uid = await require_auth(request)
        if not uid:
            return None, None, web.json_response({"error": "Authentication required"}, status=401)
        gid_raw = request.match_info.get("gid", "")
        if not gid_raw.isdigit():
            return uid, None, web.json_response({"error": "Invalid guild ID"}, status=400)
        guild = bot.get_guild(int(gid_raw))
        if not guild:
            return uid, None, web.json_response({"error": "Server not found"}, status=404)
        if not _guild_has_access(ctx, guild, uid):
            return uid, None, web.json_response({"error": "Forbidden: You are not a bot admin in this server"}, status=403)
        if owner_only and not _guild_is_owner_tier(ctx, guild, uid):
            return uid, None, web.json_response({"error": "Owner/Extraowner clearance required for this action"}, status=403)
        return uid, guild, None

    # --------------------------------------------------------------------------
    # HEALTH & AUTH ROUTES
    # --------------------------------------------------------------------------
    async def handle_health(request: web.Request):
        return web.json_response({
            "status": "ok",
            "bot_ready": bot.is_ready(),
            "latency_ms": round(bot.latency * 1000, 1) if bot.latency else 0,
            "guilds": len(bot.guilds),
        })

    async def handle_index(request: web.Request):
        uid = await require_auth(request)
        if not uid:
            raise web.HTTPFound("/login")
        return web.Response(text=_render_dashboard_html(ctx), content_type="text/html")

    async def handle_login_page(request: web.Request):
        uid = await require_auth(request)
        if uid:
            raise web.HTTPFound("/")
        err = request.query.get("error", "")
        oauth_enabled = bool(os.getenv("DISCORD_CLIENT_ID") and os.getenv("DISCORD_CLIENT_SECRET"))
        pw_enabled = bool(os.getenv("DASHBOARD_PASSWORD", "").strip())
        return web.Response(
            text=_render_login_html(ctx, error_msg=err, oauth_enabled=oauth_enabled, pw_enabled=pw_enabled),
            content_type="text/html",
        )

    async def handle_magic_auth(request: web.Request):
        _prune_expired_codes()
        code = (request.query.get("code") or "").strip()
        guild_hint = (request.query.get("guild") or "").strip()
        entry = _PENDING_AUTH_CODES.pop(code, None)
        if not entry:
            raise web.HTTPFound("/login?error=" + urllib.parse.quote("Login link expired or already used. Run /dashboard in Discord for a fresh link."))
        uid = entry["user_id"]
        target_guild = guild_hint or (str(entry["guild_id"]) if entry.get("guild_id") else "")
        redirect_url = f"/?guild={urllib.parse.quote(target_guild)}" if target_guild.isdigit() else "/"
        resp = web.HTTPFound(redirect_url)
        resp.set_cookie(
            _SESSION_COOKIE_NAME,
            _sign_session(secret_key, uid),
            max_age=_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return resp

    async def handle_code_login(request: web.Request):
        _prune_expired_codes()
        try:
            body = await request.json()
        except Exception:
            body = await request.post()

        raw_code = (body.get("code") or "").strip()
        # Accept either 8-char uppercase Access PIN from /dashboard OR optional DASHBOARD_PASSWORD
        pin_upper = raw_code.upper()
        matched_code = _PENDING_PIN_MAP.pop(pin_upper, None)
        uid = None
        guild_id = None

        if matched_code and matched_code in _PENDING_AUTH_CODES:
            entry = _PENDING_AUTH_CODES.pop(matched_code)
            uid = entry["user_id"]
            guild_id = entry.get("guild_id")
        else:
            env_pw = os.getenv("DASHBOARD_PASSWORD", "").strip()
            if env_pw and raw_code and hmac.compare_digest(raw_code, env_pw):
                uid = ctx["BOT_OWNER_ID"]

        if not uid:
            return web.json_response({"error": "Invalid or expired Access Code. Run /dashboard in Discord to get a fresh code."}, status=401)

        resp = web.json_response({"ok": True, "guild_id": str(guild_id) if guild_id else None})
        resp.set_cookie(
            _SESSION_COOKIE_NAME,
            _sign_session(secret_key, uid),
            max_age=_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return resp

    async def handle_oauth_start(request: web.Request):
        client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        if not client_id:
            raise web.HTTPFound("/login?error=" + urllib.parse.quote("Discord OAuth2 is not configured on this instance."))
        redirect_uri = os.getenv("DISCORD_REDIRECT_URI", "").strip() or f"{get_dashboard_base_url()}/auth/callback"
        state = secrets.token_urlsafe(16)
        _OAUTH_STATES[state] = time.time() + 300
        params = urllib.parse.urlencode({
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "identify",
            "state": state,
        })
        raise web.HTTPFound(f"https://discord.com/api/oauth2/authorize?{params}")

    async def handle_oauth_callback(request: web.Request):
        _prune_expired_codes()
        state = request.query.get("state", "")
        code = request.query.get("code", "")
        if not state or state not in _OAUTH_STATES:
            raise web.HTTPFound("/login?error=" + urllib.parse.quote("OAuth state expired. Please try again."))
        _OAUTH_STATES.pop(state, None)

        client_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        client_secret = os.getenv("DISCORD_CLIENT_SECRET", "").strip()
        redirect_uri = os.getenv("DISCORD_REDIRECT_URI", "").strip() or f"{get_dashboard_base_url()}/auth/callback"
        if not (client_id and client_secret and code):
            raise web.HTTPFound("/login?error=" + urllib.parse.quote("Discord OAuth failed."))

        async with ClientSession() as session:
            async with session.post(
                "https://discord.com/api/oauth2/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as tr:
                tdata = await tr.json()
                access_token = tdata.get("access_token")
                if not access_token:
                    raise web.HTTPFound("/login?error=" + urllib.parse.quote("Could not obtain Discord OAuth token."))
            async with session.get(
                "https://discord.com/api/users/@me",
                headers={"Authorization": f"Bearer {access_token}"},
            ) as ur:
                udata = await ur.json()
                uid_str = str(udata.get("id", ""))
                if not uid_str.isdigit():
                    raise web.HTTPFound("/login?error=" + urllib.parse.quote("Could not verify Discord identity."))
                uid = int(uid_str)

        has_any_guild = any(_guild_has_access(ctx, g, uid) for g in bot.guilds) or uid == ctx["BOT_OWNER_ID"]
        if not has_any_guild:
            raise web.HTTPFound("/login?error=" + urllib.parse.quote("You must be a Server Owner, Extra Owner, or Bot Admin in a server with this bot."))

        resp = web.HTTPFound("/")
        resp.set_cookie(
            _SESSION_COOKIE_NAME,
            _sign_session(secret_key, uid),
            max_age=_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return resp

    async def handle_logout(request: web.Request):
        resp = web.HTTPFound("/login")
        resp.del_cookie(_SESSION_COOKIE_NAME, path="/")
        return resp

    # --------------------------------------------------------------------------
    # API: SESSION, BOT TELEMETRY, LOGS, GUILD LIST
    # --------------------------------------------------------------------------
    async def api_me(request: web.Request):
        uid = await require_auth(request)
        if not uid:
            return web.json_response({"error": "Unauthorized"}, status=401)
        user_obj = bot.get_user(uid)
        guilds_out = []
        for g in bot.guilds:
            if _guild_has_access(ctx, g, uid):
                guilds_out.append({
                    "id": str(g.id),
                    "name": g.name,
                    "icon": g.icon.url if g.icon else None,
                    "member_count": g.member_count or len(g.members),
                    "is_owner_tier": _guild_is_owner_tier(ctx, g, uid),
                })

        return web.json_response({
            "user": {
                "id": str(uid),
                "name": user_obj.display_name if user_obj else f"Admin {uid}",
                "username": user_obj.name if user_obj else str(uid),
                "avatar": user_obj.display_avatar.url if user_obj else "https://cdn.discordapp.com/embed/avatars/0.png",
                "is_bot_owner": (uid == ctx["BOT_OWNER_ID"] or (bot.owner_id and uid == bot.owner_id)),
            },
            "bot": {
                "id": str(bot.user.id) if bot.user else "",
                "name": bot.user.name if bot.user else "HELLFIRE CLUB",
                "avatar": bot.user.display_avatar.url if bot.user else None,
                "latency_ms": round(bot.latency * 1000, 1) if bot.latency else 0,
                "guild_count": len(bot.guilds),
                "command_count": len(bot.tree.get_commands()),
            },
            "guilds": guilds_out,
        })

    async def api_logs(request: web.Request):
        uid = await require_auth(request)
        if not uid:
            return web.json_response({"error": "Unauthorized"}, status=401)
        log_path = os.path.join(base_dir, "bot.log")
        err_path = os.path.join(base_dir, "bot_error.log")

        def read_tail(path: str, n: int = 80) -> list[str]:
            if not os.path.exists(path):
                return []
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.read().splitlines()
                    return lines[-n:]
            except Exception:
                return []

        return web.json_response({
            "bot_log": read_tail(log_path, 90),
            "error_log": read_tail(err_path, 50),
        })

    # --------------------------------------------------------------------------
    # API: FULL GUILD OVERVIEW + SNAPSHOT
    # --------------------------------------------------------------------------
    async def api_guild_full(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err

        gid = guild.id
        antinuke_cfg = ctx["get_antinuke_config"](gid)
        automod_cfg = ctx["get_automod_config"](gid)
        autorole_cfg = ctx["get_autorole_config"](gid)
        greet_cfg = ctx["get_greet_config"](gid)
        bday_cfg = ctx["get_birthday_config"](gid)
        lvl_cfg = ctx["get_leveling_config"](gid)
        rr_cfg = ctx["get_reaction_roles_config"](gid)
        cl_cfg = ctx["get_checklists_config"](gid)
        stay_vc_cfg = ctx["get_stay_vc_config"](gid)
        bump_cfg = ctx["get_bump_config"](gid)
        follow_cfg = ctx["load_follow_config"]()
        bye_ch_id = ctx["get_bye_channel"](gid)
        default_prefix = ctx["get_default_prefix"](gid)

        def user_card(user_id_int: int) -> dict:
            m = guild.get_member(user_id_int)
            u = m or bot.get_user(user_id_int)
            return {
                "id": str(user_id_int),
                "name": m.display_name if m else (u.name if u else f"User {user_id_int}"),
                "username": u.name if u else str(user_id_int),
                "avatar": (m.display_avatar.url if m else (u.display_avatar.url if u else "https://cdn.discordapp.com/embed/avatars/0.png")),
            }

        extraowners = [user_card(x) for x in sorted(ctx["get_extraowner_ids"](gid))]
        whitelist = [user_card(x) for x in sorted(ctx["get_whitelist_ids"](gid))]
        admins = [user_card(x) for x in sorted(ctx["get_server_admin_ids"](gid))]

        # Leveling leaderboard (top 50)
        users_xp = lvl_cfg.get("users", {})
        lb_rows = []
        for u_id_str, u_data in users_xp.items():
            if not str(u_id_str).isdigit():
                continue
            uid_i = int(u_id_str)
            m = guild.get_member(uid_i)
            lvl = u_data.get("level", 0)
            cur_xp = u_data.get("xp", 0)
            need_xp = ctx["xp_needed_for_level"](lvl)
            lb_rows.append({
                "id": u_id_str,
                "name": m.display_name if m else f"Member {u_id_str}",
                "avatar": m.display_avatar.url if m else "https://cdn.discordapp.com/embed/avatars/0.png",
                "level": lvl,
                "xp": cur_xp,
                "needed_xp": need_xp,
                "total_xp": u_data.get("total_xp", 0),
                "in_server": bool(m),
            })
        lb_rows.sort(key=lambda r: (r["level"], r["total_xp"]), reverse=True)

        # Birthdays table
        bday_rows = []
        for u_id_str, b_data in bday_cfg.get("users", {}).items():
            if not str(u_id_str).isdigit():
                continue
            m = guild.get_member(int(u_id_str))
            month_i = b_data.get("month", 1)
            day_i = b_data.get("day", 1)
            year_i = b_data.get("year")
            days_until = ctx["days_until_birthday"](month_i, day_i)
            bday_rows.append({
                "id": u_id_str,
                "name": m.display_name if m else f"User {u_id_str}",
                "avatar": m.display_avatar.url if m else "https://cdn.discordapp.com/embed/avatars/0.png",
                "month": month_i,
                "day": day_i,
                "year": year_i,
                "days_until": days_until,
                "last_wished_year": b_data.get("last_wished_year"),
            })
        bday_rows.sort(key=lambda b: b["days_until"])

        # Reaction role panels enriched
        rr_panels = []
        for msg_id, p_data in rr_cfg.items():
            ch_id = str(p_data.get("channel_id") or "")
            ch_obj = guild.get_channel(int(ch_id)) if ch_id.isdigit() else None
            pairs = []
            for em_str, r_id in p_data.get("roles", {}).items():
                ro = guild.get_role(int(r_id)) if str(r_id).isdigit() else None
                m_em = re.match(r"^<(a)?:([a-zA-Z0-9_]+):(\d+)>$", em_str)
                em_url = None
                if m_em:
                    ext = "gif" if m_em.group(1) else "png"
                    em_url = f"https://cdn.discordapp.com/emojis/{m_em.group(3)}.{ext}?size=48"
                pairs.append({
                    "emoji_raw": em_str,
                    "emoji_url": em_url,
                    "role_id": str(r_id),
                    "role_name": ro.name if ro else f"Role {r_id}",
                    "role_color": f"#{ro.color.value:06x}" if ro and ro.color and ro.color.value else "#99aab5",
                })
            rr_panels.append({
                "message_id": str(msg_id),
                "channel_id": ch_id,
                "channel_name": f"#{ch_obj.name}" if ch_obj else f"#{ch_id}",
                "title": p_data.get("title") or "Reaction Roles",
                "description": p_data.get("description") or "",
                "jump_url": f"https://discord.com/channels/{gid}/{ch_id}/{msg_id}" if ch_id else "",
                "pairs": pairs,
            })

        # Active checklists enriched
        cl_list = []
        for msg_id, c_data in cl_cfg.items():
            ch_id = str(c_data.get("channel_id") or "")
            ch_obj = guild.get_channel(int(ch_id)) if ch_id.isdigit() else None
            cl_list.append({
                "message_id": str(msg_id),
                "channel_id": ch_id,
                "channel_name": f"#{ch_obj.name}" if ch_obj else f"#{ch_id}",
                "title": c_data.get("title") or "Checklist",
                "owner_id": str(c_data.get("owner_id") or ""),
                "shared": bool(c_data.get("shared", False)),
                "tasks": c_data.get("tasks", []),
                "jump_url": f"https://discord.com/channels/{gid}/{ch_id}/{msg_id}" if ch_id else "",
            })

        vc = guild.voice_client
        voice_status = {
            "connected": bool(vc and vc.is_connected()),
            "current_channel_id": str(vc.channel.id) if (vc and vc.is_connected() and vc.channel) else None,
            "current_channel_name": vc.channel.name if (vc and vc.is_connected() and vc.channel) else None,
            "stay_enabled": bool(stay_vc_cfg.get("enabled", False)),
            "stay_channel_id": str(stay_vc_cfg.get("channel_id") or "") or None,
            "follow_enabled": bool(follow_cfg.get("enabled", True)),
        }

        snap = _build_guild_snapshot(ctx, guild, uid)
        snap["modules"] = {
            "antinuke": {"enabled": bool(antinuke_cfg.get("enabled", False))},
            "automod": {
                "enabled": bool(automod_cfg.get("enabled", True)),
                "channels": [str(c) for c in automod_cfg.get("channels", [])],
            },
            "autorole": {
                "human_role_id": str(autorole_cfg.get("human_role_id")) if autorole_cfg.get("human_role_id") else None,
                "bot_role_id": str(autorole_cfg.get("bot_role_id")) if autorole_cfg.get("bot_role_id") else None,
                "default_prefix": default_prefix or "",
            },
            "greet": {
                "enabled": bool(greet_cfg.get("enabled", False)),
                "channel_ids": [str(c) for c in greet_cfg.get("channel_ids", [])],
                "template": int(greet_cfg.get("template", 1)),
                "message": greet_cfg.get("message") or "",
                "banner_url": greet_cfg.get("banner_url") or "",
                "bye_channel_id": str(bye_ch_id) if bye_ch_id else None,
            },
            "leveling": {
                "enabled": bool(lvl_cfg.get("enabled", True)),
                "channel_id": str(lvl_cfg.get("channel_id")) if lvl_cfg.get("channel_id") else None,
                "leaderboard": lb_rows[:60],
                "total_tracked": len(lb_rows),
            },
            "birthdays": {
                "enabled": bool(bday_cfg.get("enabled", True)),
                "channel_id": str(bday_cfg.get("channel_id")) if bday_cfg.get("channel_id") else None,
                "input_channel_id": str(bday_cfg.get("input_channel_id")) if bday_cfg.get("input_channel_id") else None,
                "users": bday_rows,
            },
            "reaction_roles": rr_panels,
            "checklists": cl_list,
            "voice": voice_status,
            "bump": {
                "enabled": bool(bump_cfg.get("enabled", False)),
                "channel_id": str(bump_cfg.get("channel_id")) if bump_cfg.get("channel_id") else None,
                "interval_minutes": int(bump_cfg.get("interval_minutes", 120)),
                "bump_text": bump_cfg.get("bump_text") or "/bump",
                "ping_role_id": str(bump_cfg.get("ping_role_id")) if bump_cfg.get("ping_role_id") else None,
                "next_bump_timestamp": bump_cfg.get("next_bump_timestamp"),
            },
            "access": {
                "extraowners": extraowners,
                "whitelist": whitelist,
                "admins": admins,
            },
        }
        return web.json_response(snap)

    # --------------------------------------------------------------------------
    # API: SECURITY (ANTINUKE, AUTOMOD, EXTRAOWNERS, WHITELIST, ADMINS, LOCKDOWN)
    # --------------------------------------------------------------------------
    async def api_security_update(request: web.Request):
        uid, guild, err = await get_authorized_guild(request, owner_only=True)
        if err:
            return err
        body = await request.json()
        action = body.get("action")

        if action == "toggle_antinuke":
            enabled = bool(body.get("enabled"))
            ctx["set_antinuke_config"](guild.id, enabled)
            return web.json_response({"ok": True, "enabled": enabled})

        if action == "save_automod":
            enabled = bool(body.get("enabled"))
            ch_ids = [int(c) for c in body.get("channels", []) if str(c).isdigit()]
            ctx["set_automod_config"](guild.id, {"enabled": enabled, "channels": ch_ids})
            return web.json_response({"ok": True})

        target_id_raw = str(body.get("user_id") or "").strip()
        if action in ("add_extraowner", "remove_extraowner", "add_whitelist", "remove_whitelist", "add_admin", "remove_admin"):
            if not target_id_raw.isdigit():
                return web.json_response({"error": "Invalid user ID"}, status=400)
            target_uid = int(target_id_raw)
            if action == "add_extraowner":
                ctx["add_extraowner"](guild.id, target_uid)
            elif action == "remove_extraowner":
                ctx["remove_extraowner"](guild.id, target_uid)
            elif action == "add_whitelist":
                ctx["add_whitelist_user"](guild.id, target_uid)
            elif action == "remove_whitelist":
                ctx["remove_whitelist_user"](guild.id, target_uid)
            elif action == "add_admin":
                ctx["add_server_admin"](guild.id, target_uid)
            elif action == "remove_admin":
                ctx["remove_server_admin"](guild.id, target_uid)
            return web.json_response({"ok": True})

        return web.json_response({"error": "Unknown security action"}, status=400)

    async def api_lockdown(request: web.Request):
        uid, guild, err = await get_authorized_guild(request, owner_only=True)
        if err:
            return err
        body = await request.json()
        mode = body.get("mode")
        changed = 0
        default_role = guild.default_role

        try:
            if mode in ("lock_vcs", "unlock_vcs"):
                connect_val = False if mode == "lock_vcs" else None
                for vc in list(guild.voice_channels) + list(guild.stage_channels):
                    ow = vc.overwrites_for(default_role)
                    if ow.connect != connect_val:
                        ow.connect = connect_val
                        await vc.set_permissions(default_role, overwrite=ow, reason=f"[Dashboard Lockdown] {mode} by {uid}")
                        changed += 1
            elif mode in ("hide_all", "unhide_all"):
                view_val = False if mode == "hide_all" else None
                for ch in list(guild.text_channels) + list(guild.voice_channels):
                    ow = ch.overwrites_for(default_role)
                    if ow.view_channel != view_val:
                        ow.view_channel = view_val
                        await ch.set_permissions(default_role, overwrite=ow, reason=f"[Dashboard Lockdown] {mode} by {uid}")
                        changed += 1
            elif mode == "slowmode":
                seconds = max(0, min(21600, int(body.get("seconds", 0))))
                for ch in guild.text_channels:
                    if ch.slowmode_delay != seconds:
                        await ch.edit(slowmode_delay=seconds, reason=f"[Dashboard Slowmode] set {seconds}s by {uid}")
                        changed += 1
            else:
                return web.json_response({"error": "Unknown lockdown mode"}, status=400)
        except Exception as e:
            return web.json_response({"error": f"Lockdown partially failed ({changed} updated): {e}"}, status=500)

        return web.json_response({"ok": True, "updated_channels": changed})

    # --------------------------------------------------------------------------
    # API: REACTION ROLES STUDIO
    # --------------------------------------------------------------------------
    async def api_rr_publish(request: web.Request):
        uid, guild, err = await get_authorized_guild(request, owner_only=True)
        if err:
            return err
        body = await request.json()
        ch_id = str(body.get("channel_id") or "")
        title = (body.get("title") or "Reaction Roles").strip()
        description = (body.get("description") or "React below to claim your roles!").strip()
        color_hex = (body.get("color") or "purple").strip()
        pairs = body.get("pairs") or []

        if not ch_id.isdigit():
            return web.json_response({"error": "Select a valid target channel."}, status=400)
        channel = guild.get_channel(int(ch_id))
        if not isinstance(channel, discord.TextChannel):
            return web.json_response({"error": "Channel not found."}, status=404)
        if not pairs or len(pairs) > 20:
            return web.json_response({"error": "Add between 1 and 20 Emoji + Role pairs."}, status=400)

        bot_member = guild.me or (guild.get_member(bot.user.id) if bot.user else None)
        if bot_member and not bot_member.guild_permissions.manage_roles:
            return web.json_response({"error": "Bot lacks Manage Roles permission."}, status=400)

        resolved_pairs = []
        seen_em = set()
        for pair in pairs:
            em_input = str(pair.get("emoji") or "").strip()
            r_id_str = str(pair.get("role_id") or "").strip()
            if not r_id_str.isdigit():
                return web.json_response({"error": "Invalid role selection."}, status=400)
            ro = guild.get_role(int(r_id_str))
            if not ro or ro.managed or ro.is_default():
                return web.json_response({"error": f"Role '{ro.name if ro else r_id_str}' cannot be assigned."}, status=400)
            if bot_member and ro >= bot_member.top_role:
                return web.json_response({"error": f"Hierarchy error: Move bot role above '{ro.name}'."}, status=400)

            res = ctx["resolve_reaction_emoji"](guild, em_input)
            if not res:
                return web.json_response({"error": f"Could not resolve emoji '{em_input}'."}, status=400)
            disp_str, reaction_obj = res
            if disp_str in seen_em:
                return web.json_response({"error": f"Duplicate emoji {disp_str} in panel."}, status=400)
            seen_em.add(disp_str)
            resolved_pairs.append((disp_str, reaction_obj, ro))

        role_lines = [f"• {disp} ➔ {ro.mention}" for disp, _, ro in resolved_pairs]
        roles_map = {disp: ro.id for disp, _, ro in resolved_pairs}
        panel_color = ctx["parse_reaction_panel_color"](color_hex)
        embed = ctx["build_reaction_panel_embed"](title, description, role_lines, panel_color)

        try:
            msg = await channel.send(embed=embed)
        except Exception as e:
            return web.json_response({"error": f"Failed to send message in #{channel.name}: {e}"}, status=500)

        failed_reactions = []
        for disp, reaction_obj, _ in resolved_pairs:
            try:
                await msg.add_reaction(reaction_obj)
                await asyncio.sleep(0.25)
            except Exception:
                failed_reactions.append(disp)

        rr_cfg = ctx["get_reaction_roles_config"](guild.id)
        rr_cfg[str(msg.id)] = {
            "channel_id": channel.id,
            "guild_id": guild.id,
            "title": title,
            "description": description,
            "roles": roles_map,
        }
        ctx["set_reaction_roles_config"](guild.id, rr_cfg)

        return web.json_response({
            "ok": True,
            "message_id": str(msg.id),
            "jump_url": msg.jump_url,
            "failed_reactions": failed_reactions,
        })

    async def api_rr_delete(request: web.Request):
        uid, guild, err = await get_authorized_guild(request, owner_only=True)
        if err:
            return err
        msg_id = request.match_info.get("msg_id", "").strip()
        rr_cfg = ctx["get_reaction_roles_config"](guild.id)
        if msg_id not in rr_cfg:
            return web.json_response({"error": "Reaction role panel not found."}, status=404)
        panel = rr_cfg.pop(msg_id)
        ctx["set_reaction_roles_config"](guild.id, rr_cfg)

        # Optionally delete Discord message if requested
        if request.query.get("delete_message") == "1":
            ch = guild.get_channel(panel.get("channel_id"))
            if ch:
                try:
                    msg = await ch.fetch_message(int(msg_id))
                    await msg.delete()
                except Exception:
                    pass
        return web.json_response({"ok": True})

    # --------------------------------------------------------------------------
    # API: GREET, BYE & AUTOROLE
    # --------------------------------------------------------------------------
    async def api_onboarding_save(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err
        body = await request.json()
        section = body.get("section")

        if section == "autorole":
            h_raw = str(body.get("human_role_id") or "")
            b_raw = str(body.get("bot_role_id") or "")
            prefix = (body.get("default_prefix") or "").strip()
            ctx["set_autorole_config"](guild.id, {
                "human_role_id": int(h_raw) if h_raw.isdigit() else None,
                "bot_role_id": int(b_raw) if b_raw.isdigit() else None,
            })
            if prefix:
                ctx["set_default_prefix"](guild.id, prefix)
            else:
                ctx["remove_default_prefix"](guild.id)
            return web.json_response({"ok": True})

        if section == "greet":
            ch_ids = [int(c) for c in body.get("channel_ids", []) if str(c).isdigit()][:3]
            tmpl = max(1, min(3, int(body.get("template", 1))))
            ctx["set_greet_config"](guild.id, {
                "enabled": bool(body.get("enabled", False)),
                "channel_ids": ch_ids,
                "template": tmpl,
                "message": (body.get("message") or "").strip(),
                "banner_url": (body.get("banner_url") or "").strip(),
            })
            bye_raw = str(body.get("bye_channel_id") or "")
            if bye_raw.isdigit():
                ctx["set_bye_channel"](guild.id, int(bye_raw))
            else:
                ctx["remove_bye_channel"](guild.id)
            return web.json_response({"ok": True})

        return web.json_response({"error": "Invalid onboarding section"}, status=400)

    async def api_greet_test(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err
        greet_cfg = ctx["get_greet_config"](guild.id)
        ch_ids = greet_cfg.get("channel_ids", [])
        if not ch_ids:
            return web.json_response({"error": "Select at least one Welcome Channel and save first."}, status=400)
        member = guild.get_member(uid) or guild.me
        content, embed = ctx["build_welcome_card"](
            member,
            template_id=int(greet_cfg.get("template", 1)),
            custom_msg=greet_cfg.get("message"),
            banner_url=greet_cfg.get("banner_url"),
        )
        sent = 0
        for cid in ch_ids:
            ch = guild.get_channel(int(cid))
            if ch:
                try:
                    await ch.send(content=f"🧪 **[Dashboard Welcome Preview]**\n{content}", embed=embed)
                    sent += 1
                except Exception:
                    pass
        if not sent:
            return web.json_response({"error": "Could not send test welcome card to configured channels."}, status=500)
        return web.json_response({"ok": True, "sent_channels": sent})

    # --------------------------------------------------------------------------
    # API: LEVELING
    # --------------------------------------------------------------------------
    async def api_leveling_update(request: web.Request):
        uid, guild, err = await get_authorized_guild(request, owner_only=True)
        if err:
            return err
        body = await request.json()
        action = body.get("action", "save")
        lvl_cfg = ctx["get_leveling_config"](guild.id)

        if action == "save":
            lvl_cfg["enabled"] = bool(body.get("enabled", True))
            ch_raw = str(body.get("channel_id") or "")
            lvl_cfg["channel_id"] = int(ch_raw) if ch_raw.isdigit() else None
            ctx["set_leveling_config"](guild.id, lvl_cfg)
            return web.json_response({"ok": True})

        if action == "reset_user":
            t_uid = str(body.get("user_id") or "")
            if t_uid in lvl_cfg.get("users", {}):
                del lvl_cfg["users"][t_uid]
                ctx["set_leveling_config"](guild.id, lvl_cfg)
            return web.json_response({"ok": True})

        if action == "set_level":
            t_uid = str(body.get("user_id") or "")
            new_lvl = max(0, min(500, int(body.get("level", 1))))
            if t_uid.isdigit():
                users = lvl_cfg.setdefault("users", {})
                total_approx = sum(ctx["xp_needed_for_level"](i) for i in range(new_lvl))
                users[t_uid] = {"xp": 0, "level": new_lvl, "total_xp": total_approx}
                ctx["set_leveling_config"](guild.id, lvl_cfg)
            return web.json_response({"ok": True})

        return web.json_response({"error": "Unknown leveling action"}, status=400)

    # --------------------------------------------------------------------------
    # API: BIRTHDAYS
    # --------------------------------------------------------------------------
    async def api_birthdays_update(request: web.Request):
        uid, guild, err = await get_authorized_guild(request, owner_only=True)
        if err:
            return err
        body = await request.json()
        action = body.get("action", "save")
        bday_cfg = ctx["get_birthday_config"](guild.id)

        if action == "save":
            bday_cfg["enabled"] = bool(body.get("enabled", True))
            ch_raw = str(body.get("channel_id") or "")
            in_raw = str(body.get("input_channel_id") or "")
            bday_cfg["channel_id"] = int(ch_raw) if ch_raw.isdigit() else None
            bday_cfg["input_channel_id"] = int(in_raw) if in_raw.isdigit() else None
            ctx["set_birthday_config"](guild.id, bday_cfg)
            return web.json_response({"ok": True})

        if action == "post_panel":
            ch_raw = str(body.get("channel_id") or bday_cfg.get("input_channel_id") or "")
            if not ch_raw.isdigit():
                return web.json_response({"error": "Select a Birthday Input/Panel Channel first."}, status=400)
            ch = guild.get_channel(int(ch_raw))
            if not ch:
                return web.json_response({"error": "Target channel not found."}, status=404)
            embed = ctx["build_birthday_panel_embed"](guild)
            view = ctx["BirthdayPanelView"]()
            msg = await ch.send(embed=embed, view=view)
            return web.json_response({"ok": True, "jump_url": msg.jump_url})

        if action == "remove_user":
            t_uid = str(body.get("user_id") or "")
            if t_uid in bday_cfg.get("users", {}):
                del bday_cfg["users"][t_uid]
                ctx["set_birthday_config"](guild.id, bday_cfg)
            return web.json_response({"ok": True})

        return web.json_response({"error": "Unknown birthday action"}, status=400)

    # --------------------------------------------------------------------------
    # API: VOICE 24/7 & AUTO-BUMP
    # --------------------------------------------------------------------------
    async def api_voice_bump_update(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err
        body = await request.json()
        section = body.get("section")

        if section == "voice":
            action = body.get("action")
            if action == "connect":
                vc_raw = str(body.get("channel_id") or "")
                if not vc_raw.isdigit():
                    return web.json_response({"error": "Select a voice channel first."}, status=400)
                vc_ch = guild.get_channel(int(vc_raw))
                if not isinstance(vc_ch, (discord.VoiceChannel, discord.StageChannel)):
                    return web.json_response({"error": "Voice channel not found."}, status=404)
                stay_en = bool(body.get("stay_enabled", True))
                ctx["set_stay_vc_config"](guild.id, vc_ch.id, enabled=stay_en)
                ok = await ctx["safe_voice_connect"](guild, vc_ch, reason="Dashboard Connect")
                return web.json_response({"ok": ok, "error": None if ok else "Voice connection timed out or busy."})

            if action == "disconnect":
                ctx["disable_stay_vc"](guild.id)
                if guild.voice_client:
                    try:
                        await guild.voice_client.disconnect(force=True)
                    except Exception:
                        pass
                return web.json_response({"ok": True})

            if action == "toggle_follow":
                if not _guild_is_owner_tier(ctx, guild, uid):
                    return web.json_response({"error": "Owner clearance required to toggle Follow Mode."}, status=403)
                cfg = ctx["load_follow_config"]()
                cfg["enabled"] = bool(body.get("enabled", True))
                ctx["save_follow_config"](cfg)
                return web.json_response({"ok": True, "enabled": cfg["enabled"]})

        if section == "bump":
            enabled = bool(body.get("enabled", False))
            if not enabled:
                ctx["disable_bump_config"](guild.id)
                return web.json_response({"ok": True})
            ch_raw = str(body.get("channel_id") or "")
            if not ch_raw.isdigit():
                return web.json_response({"error": "Select a bump notification channel."}, status=400)
            interval = max(1, min(1440, int(body.get("interval_minutes", 120))))
            bump_text = (body.get("bump_text") or "/bump").strip()[:300]
            ping_raw = str(body.get("ping_role_id") or "")
            existing = ctx["get_bump_config"](guild.id)
            next_ts = existing.get("next_bump_timestamp") or (time.time() + interval * 60)
            ctx["save_bump_config"](guild.id, {
                "enabled": True,
                "channel_id": int(ch_raw),
                "interval_minutes": interval,
                "bump_text": bump_text,
                "ping_role_id": int(ping_raw) if ping_raw.isdigit() else None,
                "next_bump_timestamp": next_ts,
            })
            return web.json_response({"ok": True})

        return web.json_response({"error": "Invalid section"}, status=400)

    # --------------------------------------------------------------------------
    # API: CHECKLISTS (LIVE 2-WAY SYNC WITH DISCORD!)
    # --------------------------------------------------------------------------
    async def api_checklist_create(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err
        body = await request.json()
        ch_raw = str(body.get("channel_id") or "")
        title = (body.get("title") or "My Checklist").strip()[:120]
        raw_tasks = body.get("tasks") or ""
        shared = bool(body.get("shared", False))

        if not ch_raw.isdigit():
            return web.json_response({"error": "Select a target channel."}, status=400)
        ch = guild.get_channel(int(ch_raw))
        if not isinstance(ch, discord.TextChannel):
            return web.json_response({"error": "Text channel not found."}, status=404)

        parsed = ctx["parse_checklist_tasks"](raw_tasks)
        if not parsed:
            return web.json_response({"error": "Enter at least 1 task."}, status=400)

        data = {
            "channel_id": ch.id,
            "owner_id": uid,
            "title": title,
            "shared": shared,
            "tasks": [{"text": t, "done": False} for t in parsed],
        }
        msg = await ch.send(embed=ctx["build_checklist_embed"](data), view=ctx["build_checklist_view"](data))
        all_cl = ctx["get_checklists_config"](guild.id)
        all_cl[str(msg.id)] = data
        ctx["set_checklists_config"](guild.id, all_cl)
        return web.json_response({"ok": True, "message_id": str(msg.id), "jump_url": msg.jump_url})

    async def api_checklist_action(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err
        msg_id = request.match_info.get("msg_id", "").strip()
        all_cl = ctx["get_checklists_config"](guild.id)
        data = all_cl.get(msg_id)
        if not data:
            return web.json_response({"error": "Checklist not found."}, status=404)

        body = await request.json()
        action = body.get("action")
        tasks = data.get("tasks", [])

        if action == "toggle":
            idx = int(body.get("index", -1))
            if 0 <= idx < len(tasks):
                tasks[idx]["done"] = not bool(tasks[idx].get("done"))
        elif action == "add":
            new_items = ctx["parse_checklist_tasks"](body.get("text") or "")
            for item in new_items[: max(0, 20 - len(tasks))]:
                tasks.append({"text": item, "done": False})
        elif action == "clear_done":
            tasks = [t for t in tasks if not t.get("done")]
        elif action == "delete":
            all_cl.pop(msg_id, None)
            ctx["set_checklists_config"](guild.id, all_cl)
            ch = guild.get_channel(data.get("channel_id"))
            if ch:
                try:
                    msg = await ch.fetch_message(int(msg_id))
                    await msg.delete()
                except Exception:
                    pass
            return web.json_response({"ok": True})
        else:
            return web.json_response({"error": "Unknown checklist action"}, status=400)

        data["tasks"] = tasks
        all_cl[msg_id] = data
        ctx["set_checklists_config"](guild.id, all_cl)

        # Live sync the Discord message embed & touchable buttons!
        ch = guild.get_channel(data.get("channel_id"))
        if ch:
            try:
                msg = await ch.fetch_message(int(msg_id))
                await msg.edit(embed=ctx["build_checklist_embed"](data), view=ctx["build_checklist_view"](data))
            except Exception:
                pass
        return web.json_response({"ok": True, "tasks": tasks})

    # --------------------------------------------------------------------------
    # API: EMBED BUILDER & BAN LIST / UNBAN
    # --------------------------------------------------------------------------
    async def api_send_embed(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err
        body = await request.json()
        ch_raw = str(body.get("channel_id") or "")
        if not ch_raw.isdigit():
            return web.json_response({"error": "Select a target channel."}, status=400)
        ch = guild.get_channel(int(ch_raw))
        if not isinstance(ch, discord.TextChannel):
            return web.json_response({"error": "Channel not found."}, status=404)

        title = (body.get("title") or "").strip()[:256]
        description = (body.get("description") or "").strip()[:4000]
        content_msg = (body.get("content") or "").strip()[:2000]
        image_url = (body.get("image_url") or "").strip()
        footer_text = (body.get("footer") or "").strip()[:2048]
        color_val = ctx["parse_reaction_panel_color"](body.get("color") or "purple")

        if not title and not description and not content_msg:
            return web.json_response({"error": "Enter a message or embed title/description."}, status=400)

        embed = None
        if title or description or image_url or footer_text:
            embed = discord.Embed(title=title or None, description=description or None, color=color_val)
            if image_url.startswith("http"):
                embed.set_image(url=image_url)
            if footer_text:
                embed.set_footer(text=footer_text)

        try:
            msg = await ch.send(content=content_msg or None, embed=embed)
            return web.json_response({"ok": True, "jump_url": msg.jump_url})
        except Exception as e:
            return web.json_response({"error": f"Failed to send message: {e}"}, status=500)

    async def api_bans_list(request: web.Request):
        uid, guild, err = await get_authorized_guild(request)
        if err:
            return err
        bans = []
        try:
            async for entry in guild.bans(limit=100):
                bans.append({
                    "id": str(entry.user.id),
                    "name": entry.user.name,
                    "avatar": entry.user.display_avatar.url if entry.user.display_avatar else "https://cdn.discordapp.com/embed/avatars/0.png",
                    "reason": entry.reason or "No reason recorded",
                })
        except Exception as e:
            return web.json_response({"error": f"Could not fetch bans: {e}"}, status=500)
        return web.json_response({"bans": bans})

    async def api_unban(request: web.Request):
        uid, guild, err = await get_authorized_guild(request, owner_only=True)
        if err:
            return err
        body = await request.json()
        target_raw = str(body.get("user_id") or "").strip()
        if not target_raw.isdigit():
            return web.json_response({"error": "Invalid user ID."}, status=400)
        try:
            user_obj = await bot.fetch_user(int(target_raw))
            await guild.unban(user_obj, reason=f"[Dashboard Unban] Unbanned by admin {uid}")
            return web.json_response({"ok": True})
        except Exception as e:
            return web.json_response({"error": f"Failed to unban user: {e}"}, status=500)

    # Register all routes
    app.router.add_get("/health", handle_health)
    app.router.add_get("/", handle_index)
    app.router.add_get("/login", handle_login_page)
    app.router.add_get("/auth", handle_magic_auth)
    app.router.add_post("/auth/code", handle_code_login)
    app.router.add_get("/auth/discord", handle_oauth_start)
    app.router.add_get("/auth/callback", handle_oauth_callback)
    app.router.add_post("/auth/logout", handle_logout)

    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/logs", api_logs)
    app.router.add_get("/api/guild/{gid}/full", api_guild_full)
    app.router.add_post("/api/guild/{gid}/security", api_security_update)
    app.router.add_post("/api/guild/{gid}/lockdown", api_lockdown)
    app.router.add_post("/api/guild/{gid}/reactionroles/publish", api_rr_publish)
    app.router.add_delete("/api/guild/{gid}/reactionroles/{msg_id}", api_rr_delete)
    app.router.add_post("/api/guild/{gid}/onboarding", api_onboarding_save)
    app.router.add_post("/api/guild/{gid}/greet/test", api_greet_test)
    app.router.add_post("/api/guild/{gid}/leveling", api_leveling_update)
    app.router.add_post("/api/guild/{gid}/birthdays", api_birthdays_update)
    app.router.add_post("/api/guild/{gid}/voice_bump", api_voice_bump_update)
    app.router.add_post("/api/guild/{gid}/checklists", api_checklist_create)
    app.router.add_post("/api/guild/{gid}/checklists/{msg_id}", api_checklist_action)
    app.router.add_post("/api/guild/{gid}/embed", api_send_embed)
    app.router.add_get("/api/guild/{gid}/bans", api_bans_list)
    app.router.add_post("/api/guild/{gid}/unban", api_unban)

    return app


def _render_login_html(ctx: dict, error_msg: str = "", oauth_enabled: bool = False, pw_enabled: bool = False) -> str:
    bot = ctx["bot"]
    bot_name = html.escape(bot.user.name if bot.user else "HELLFIRE CLUB")
    bot_avatar = html.escape(bot.user.display_avatar.url if bot.user else "https://cdn.discordapp.com/embed/avatars/0.png")
    err_html = f'<div class="err-box">{html.escape(error_msg)}</div>' if error_msg else ""
    oauth_btn = (
        '<a class="btn btn-discord" href="/auth/discord">🎮 Sign in with Discord OAuth2</a>'
        if oauth_enabled
        else ""
    )
    pw_hint = " or your configured Dashboard Password" if pw_enabled else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{bot_name} — Bot Control Dashboard</title>
<style>
  :root {{
    --bg: #07080d; --card: #11131f; --border: rgba(255,255,255,0.08);
    --accent: #ff2a55; --accent2: #ff6b35; --blurple: #5865F2;
    --text: #f3f4f8; --muted: #9ca3af;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: 'Segoe UI', system-ui, -apple-system, sans-serif; }}
  body {{
    min-height: 100vh; display: grid; place-items: center; padding: 24px;
    background: radial-gradient(circle at 20% 20%, rgba(255,42,85,0.16), transparent 45%),
                radial-gradient(circle at 80% 80%, rgba(88,101,242,0.16), transparent 45%), var(--bg);
    color: var(--text);
  }}
  .card {{
    width: 100%; max-width: 440px; background: var(--card); border: 1px solid var(--border);
    border-radius: 20px; padding: 34px 28px; box-shadow: 0 24px 70px rgba(0,0,0,0.65);
    backdrop-filter: blur(18px);
  }}
  .brand {{ display: flex; align-items: center; gap: 14px; margin-bottom: 22px; }}
  .brand img {{ width: 54px; height: 54px; border-radius: 14px; border: 2px solid var(--accent); object-fit: cover; }}
  .brand h1 {{ font-size: 1.28rem; font-weight: 800; letter-spacing: .02em; }}
  .brand span {{ display: inline-block; font-size: .78rem; color: #34d399; font-weight: 600; margin-top: 2px; }}
  .sub {{ font-size: .92rem; color: var(--muted); line-height: 1.5; margin-bottom: 20px; }}
  .step-box {{
    background: rgba(255,255,255,0.03); border: 1px solid var(--border); border-radius: 12px;
    padding: 14px 16px; margin-bottom: 18px; font-size: .88rem; line-height: 1.55; color: #d1d5db;
  }}
  code {{ background: rgba(255,42,85,0.16); color: #ff7a96; padding: 2px 7px; border-radius: 6px; font-weight: 700; }}
  label {{ display: block; font-size: .8rem; font-weight: 700; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; margin-bottom: 7px; }}
  input {{
    width: 100%; padding: 12px 14px; border-radius: 10px; border: 1px solid var(--border);
    background: #0a0b12; color: var(--text); font-size: 1rem; outline: none; margin-bottom: 14px;
    letter-spacing: .06em;
  }}
  input:focus {{ border-color: var(--accent); }}
  .btn {{
    width: 100%; padding: 12px 16px; border-radius: 10px; border: none; cursor: pointer;
    font-weight: 700; font-size: .95rem; transition: .18s ease; text-decoration: none;
    display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  }}
  .btn-primary {{ background: linear-gradient(135deg, var(--accent), var(--accent2)); color: #fff; }}
  .btn-primary:hover {{ filter: brightness(1.08); transform: translateY(-1px); }}
  .btn-discord {{ background: var(--blurple); color: #fff; margin-top: 12px; }}
  .err-box {{
    background: rgba(239,68,68,0.14); border: 1px solid rgba(239,68,68,0.4); color: #fca5a5;
    padding: 11px 13px; border-radius: 10px; font-size: .86rem; margin-bottom: 16px;
  }}
  #api-err {{ display: none; }}
</style>
</head>
<body>
  <div class="card">
    <div class="brand">
      <img src="{bot_avatar}" alt="Bot Avatar" />
      <div>
        <h1>{bot_name}</h1>
        <span>● Olympus × Carl-Bot Web Control Center</span>
      </div>
    </div>
    {err_html}
    <div id="api-err" class="err-box"></div>
    <p class="sub">Manage Antinuke, AutoMod, Reaction Roles, Welcome Cards, Birthdays, Leveling, Voice 24/7, Checklists, and Embeds from one live command dashboard.</p>
    <div class="step-box">
      <strong>How to sign in:</strong><br/>
      1. In Discord, type <code>/dashboard</code> and press Enter.<br/>
      2. Either click the private <strong>Open Web Dashboard</strong> link, or paste the 8-character <strong>Access Code</strong>{pw_hint} below.
    </div>
    <form id="login-form">
      <label for="code">Dashboard Access Code</label>
      <input id="code" name="code" type="text" placeholder="Enter 8-character code..." autocomplete="off" required />
      <button class="btn btn-primary" type="submit">🔥 Enter Control Center</button>
    </form>
    {oauth_btn}
  </div>
<script>
document.getElementById('login-form').addEventListener('submit', async (e) => {{
  e.preventDefault();
  const errEl = document.getElementById('api-err');
  errEl.style.display = 'none';
  const code = document.getElementById('code').value.trim();
  const res = await fetch('/auth/code', {{
    method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
    body: JSON.stringify({{ code }})
  }});
  const data = await res.json();
  if (!res.ok) {{
    errEl.textContent = data.error || 'Authentication failed';
    errEl.style.display = 'block';
    return;
  }}
  window.location.href = data.guild_id ? ('/?guild=' + data.guild_id) : '/';
}});
</script>
</body>
</html>"""


def _render_dashboard_html(ctx: dict) -> str:
    bot_name = html.escape(ctx["bot"].user.name if ctx["bot"].user else "HELLFIRE CLUB")
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{bot_name} • Bot Dashboard</title>
<style>
  :root {{
    --bg: #08090f; --sidebar: #0e1018; --card: #131622; --card2: #191d2d;
    --border: rgba(255,255,255,0.08); --accent: #ff2a55; --accent2: #ff6b35;
    --blurple: #5865F2; --green: #22c55e; --amber: #f59e0b; --red: #ef4444;
    --text: #f3f4f6; --muted: #94a3b8;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; font-family: 'Segoe UI', system-ui, -apple-system, sans-serif; }}
  body {{ background: var(--bg); color: var(--text); display: flex; min-height: 100vh; overflow-x: hidden; }}
  .sidebar {{
    width: 264px; background: var(--sidebar); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; position: fixed; inset: 0 auto 0 0; z-index: 40;
    transition: transform .22s ease;
  }}
  .sb-head {{
    padding: 18px 18px 14px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; gap: 12px;
  }}
  .sb-head img {{ width: 42px; height: 42px; border-radius: 12px; border: 2px solid var(--accent); object-fit: cover; }}
  .sb-title {{ font-weight: 800; font-size: 1rem; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .sb-status {{ font-size: .75rem; color: var(--green); font-weight: 600; }}
  .guild-pick {{ padding: 12px 14px; border-bottom: 1px solid var(--border); }}
  .guild-pick label {{ font-size: .7rem; color: var(--muted); text-transform: uppercase; letter-spacing: .07em; font-weight: 700; display: block; margin-bottom: 6px; }}
  select, input[type="text"], input[type="number"], input[type="url"], textarea {{
    width: 100%; background: #0a0c13; color: var(--text); border: 1px solid var(--border);
    border-radius: 9px; padding: 9px 11px; font-size: .9rem; outline: none;
  }}
  select:focus, input:focus, textarea:focus {{ border-color: var(--accent); }}
  .nav {{ padding: 10px; flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; }}
  .nav-btn {{
    width: 100%; text-align: left; background: transparent; border: none; color: var(--muted);
    padding: 10px 12px; border-radius: 10px; font-size: .9rem; font-weight: 600; cursor: pointer;
    display: flex; align-items: center; gap: 10px; transition: .15s;
  }}
  .nav-btn:hover {{ background: rgba(255,255,255,0.05); color: var(--text); }}
  .nav-btn.active {{ background: linear-gradient(135deg, rgba(255,42,85,0.22), rgba(255,107,53,0.12)); color: #fff; border: 1px solid rgba(255,42,85,0.35); }}
  .sb-foot {{ padding: 12px 14px; border-top: 1px solid var(--border); display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
  .user-chip {{ display: flex; align-items: center; gap: 9px; min-width: 0; }}
  .user-chip img {{ width: 32px; height: 32px; border-radius: 50%; }}
  .user-chip span {{ font-size: .84rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .main {{ margin-left: 264px; flex: 1; display: flex; flex-direction: column; min-width: 0; }}
  .topbar {{
    height: 64px; border-bottom: 1px solid var(--border); background: rgba(14,16,24,0.86);
    backdrop-filter: blur(12px); padding: 0 26px; display: flex; align-items: center; justify-content: space-between;
    position: sticky; top: 0; z-index: 25;
  }}
  .topbar-left {{ display: flex; align-items: center; gap: 12px; }}
  .menu-toggle {{ display: none; background: var(--card); border: 1px solid var(--border); color: var(--text); border-radius: 8px; padding: 6px 10px; cursor: pointer; font-size: 1.1rem; }}
  .page-heading {{ font-size: 1.1rem; font-weight: 800; }}
  .pills {{ display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }}
  .pill {{
    font-size: .78rem; padding: 5px 10px; border-radius: 999px; background: var(--card);
    border: 1px solid var(--border); color: var(--muted); font-weight: 600;
  }}
  .pill.ok {{ color: #4ade80; border-color: rgba(34,197,94,0.3); background: rgba(34,197,94,0.1); }}
  .pill.warn {{ color: #fbbf24; border-color: rgba(245,158,11,0.3); background: rgba(245,158,11,0.1); }}
  .content {{ padding: 24px 26px 60px; max-width: 1320px; width: 100%; margin: 0 auto; }}
  .tab {{ display: none; }}
  .tab.active {{ display: block; animation: fadeIn .18s ease; }}
  @keyframes fadeIn {{ from {{ opacity: 0; transform: translateY(4px); }} to {{ opacity: 1; transform: none; }} }}
  .grid-4 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 16px; margin-bottom: 20px; }}
  .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 18px; margin-bottom: 18px; }}
  .card {{
    background: var(--card); border: 1px solid var(--border); border-radius: 16px; padding: 20px;
    margin-bottom: 18px;
  }}
  .card h2 {{ font-size: 1.02rem; font-weight: 800; margin-bottom: 6px; display: flex; align-items: center; gap: 8px; }}
  .card .desc {{ font-size: .86rem; color: var(--muted); margin-bottom: 16px; line-height: 1.45; }}
  .stat-val {{ font-size: 1.75rem; font-weight: 800; margin-top: 6px; }}
  .stat-lbl {{ font-size: .78rem; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; font-weight: 700; }}
  .btn {{
    padding: 9px 15px; border-radius: 9px; border: 1px solid transparent; cursor: pointer;
    font-weight: 700; font-size: .86rem; transition: .15s; display: inline-flex; align-items: center; gap: 7px;
  }}
  .btn-primary {{ background: linear-gradient(135deg, var(--accent), var(--accent2)); color: #fff; }}
  .btn-primary:hover {{ filter: brightness(1.08); }}
  .btn-blurple {{ background: var(--blurple); color: #fff; }}
  .btn-secondary {{ background: var(--card2); border-color: var(--border); color: var(--text); }}
  .btn-secondary:hover {{ border-color: rgba(255,255,255,0.22); }}
  .btn-danger {{ background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.35); color: #fca5a5; }}
  .btn-danger:hover {{ background: rgba(239,68,68,0.28); }}
  .btn-sm {{ padding: 5px 10px; font-size: .78rem; border-radius: 7px; }}
  .row {{ display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }}
  .form-group {{ margin-bottom: 14px; }}
  .form-group label {{ display: block; font-size: .8rem; font-weight: 700; color: var(--muted); margin-bottom: 6px; }}
  .toggle-row {{
    display: flex; align-items: center; justify-content: space-between; gap: 14px;
    padding: 13px 15px; border-radius: 12px; background: var(--card2); border: 1px solid var(--border);
    margin-bottom: 10px;
  }}
  .switch {{ position: relative; width: 46px; height: 25px; flex-shrink: 0; }}
  .switch input {{ opacity: 0; width: 0; height: 0; }}
  .slider {{
    position: absolute; inset: 0; background: #334155; border-radius: 99px; cursor: pointer; transition: .2s;
  }}
  .slider:before {{
    content: ""; position: absolute; width: 19px; height: 19px; left: 3px; bottom: 3px;
    background: #fff; border-radius: 50%; transition: .2s;
  }}
  .switch input:checked + .slider {{ background: var(--green); }}
  .switch input:checked + .slider:before {{ transform: translateX(21px); }}
  .chip-list {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }}
  .user-pill {{
    display: inline-flex; align-items: center; gap: 8px; background: var(--card2); border: 1px solid var(--border);
    border-radius: 99px; padding: 5px 10px 5px 6px; font-size: .83rem;
  }}
  .user-pill img {{ width: 22px; height: 22px; border-radius: 50%; }}
  .user-pill button {{ background: none; border: none; color: #f87171; cursor: pointer; font-weight: 800; margin-left: 3px; }}
  .emoji-grid {{
    display: grid; grid-template-columns: repeat(auto-fill, minmax(46px, 1fr)); gap: 6px;
    max-height: 230px; overflow-y: auto; padding: 8px; background: #0a0c13; border: 1px solid var(--border); border-radius: 10px;
  }}
  .em-btn {{
    height: 42px; border-radius: 8px; border: 1px solid transparent; background: var(--card2);
    cursor: pointer; display: grid; place-items: center; font-size: 1.35rem; transition: .12s;
  }}
  .em-btn:hover {{ border-color: var(--accent); transform: scale(1.06); }}
  .em-btn.selected {{ border-color: var(--accent); background: rgba(255,42,85,0.22); }}
  .em-btn img {{ width: 26px; height: 26px; object-fit: contain; }}
  .discord-preview {{
    background: #2b2d31; border-left: 4px solid #8b5cf6; border-radius: 6px; padding: 14px 16px;
    font-size: .92rem; line-height: 1.5; color: #dbdee1;
  }}
  .discord-preview h3 {{ color: #fff; font-size: 1rem; margin-bottom: 6px; }}
  .role-badge {{
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 9px; border-radius: 6px;
    font-size: .82rem; font-weight: 700; background: rgba(255,255,255,0.08); margin: 2px;
  }}
  .role-dot {{ width: 9px; height: 9px; border-radius: 50%; display: inline-block; }}
  table {{ width: 100%; border-collapse: collapse; font-size: .88rem; }}
  th, td {{ text-align: left; padding: 10px 10px; border-bottom: 1px solid var(--border); }}
  th {{ font-size: .75rem; text-transform: uppercase; letter-spacing: .06em; color: var(--muted); }}
  .log-box {{
    background: #07080d; border: 1px solid var(--border); border-radius: 10px; padding: 12px;
    font-family: Consolas, monospace; font-size: .78rem; color: #cbd5e1; max-height: 290px;
    overflow-y: auto; white-space: pre-wrap; line-height: 1.45;
  }}
  .toast-wrap {{ position: fixed; right: 22px; bottom: 22px; z-index: 90; display: flex; flex-direction: column; gap: 8px; }}
  .toast {{
    padding: 12px 16px; border-radius: 10px; font-weight: 700; font-size: .88rem;
    background: #161b2e; border: 1px solid var(--border); color: #fff; box-shadow: 0 12px 30px rgba(0,0,0,0.45);
  }}
  .toast.ok {{ border-color: rgba(34,197,94,0.5); color: #86efac; }}
  .toast.err {{ border-color: rgba(239,68,68,0.5); color: #fca5a5; }}
  .multi-ch-box {{
    max-height: 210px; overflow-y: auto; background: #0a0c13; border: 1px solid var(--border);
    border-radius: 10px; padding: 10px; display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 6px;
  }}
  .ch-check {{ display: flex; align-items: center; gap: 8px; font-size: .84rem; padding: 4px 6px; border-radius: 6px; cursor: pointer; }}
  .ch-check:hover {{ background: rgba(255,255,255,0.04); }}
  @media (max-width: 900px) {{
    .sidebar {{ transform: translateX(-100%); }}
    .sidebar.open {{ transform: translateX(0); }}
    .main {{ margin-left: 0; }}
    .menu-toggle {{ display: inline-block; }}
    .grid-2 {{ grid-template-columns: 1fr; }}
  }}
</style>
</head>
<body>
  <aside class="sidebar" id="sidebar">
    <div class="sb-head">
      <img id="bot-avatar" src="https://cdn.discordapp.com/embed/avatars/0.png" alt="Bot" />
      <div style="min-width:0">
        <div class="sb-title" id="bot-name">{bot_name}</div>
        <div class="sb-status" id="bot-ping">● Connecting...</div>
      </div>
    </div>
    <div class="guild-pick">
      <label for="guild-select">Active Server</label>
      <select id="guild-select"></select>
    </div>
    <nav class="nav" id="nav-tabs">
      <button class="nav-btn active" data-tab="overview">📊 Overview & Logs</button>
      <button class="nav-btn" data-tab="security">🛡️ Security & Antinuke</button>
      <button class="nav-btn" data-tab="reactionroles">🎭 Reaction Roles Studio</button>
      <button class="nav-btn" data-tab="onboarding">🎨 Welcome & Autorole</button>
      <button class="nav-btn" data-tab="leveling">📈 Leveling & XP</button>
      <button class="nav-btn" data-tab="birthdays">🎂 Birthday System</button>
      <button class="nav-btn" data-tab="voicebump">🔊 Voice 24/7 & Bump</button>
      <button class="nav-btn" data-tab="checklists">📋 Live Checklists</button>
      <button class="nav-btn" data-tab="utilities">⚡ Embeds & Ban Manager</button>
    </nav>
    <div class="sb-foot">
      <div class="user-chip">
        <img id="user-avatar" src="https://cdn.discordapp.com/embed/avatars/0.png" alt="User" />
        <span id="user-name">Admin</span>
      </div>
      <button class="btn btn-secondary btn-sm" onclick="logout()">Logout</button>
    </div>
  </aside>

  <main class="main">
    <header class="topbar">
      <div class="topbar-left">
        <button class="menu-toggle" onclick="document.getElementById('sidebar').classList.toggle('open')">☰</button>
        <div class="page-heading" id="page-title">Server Overview</div>
      </div>
      <div class="pills" id="header-pills">
        <span class="pill" id="pill-bot-role">Bot Top Role: ...</span>
        <button class="btn btn-secondary btn-sm" onclick="loadGuild()">↻ Refresh</button>
      </div>
    </header>

    <div class="content">
      <!-- TAB: OVERVIEW -->
      <section class="tab active" id="tab-overview">
        <div class="grid-4" id="overview-stats"></div>
        <div class="grid-2">
          <div class="card">
            <h2>⚡ Quick Module Controls</h2>
            <p class="desc">Toggle core protections and automation systems live in Discord without restarting.</p>
            <div id="quick-toggles"></div>
          </div>
          <div class="card">
            <h2>📜 Live Bot Console & Error Tail</h2>
            <p class="desc">Real-time view of <code>bot.log</code> & <code>bot_error.log</code>.</p>
            <div class="row" style="margin-bottom:10px">
              <button class="btn btn-secondary btn-sm" onclick="loadLogs()">↻ Reload Logs</button>
              <span class="pill" id="err-count-pill">Errors: 0</span>
            </div>
            <div class="log-box" id="live-log-box">Loading logs...</div>
          </div>
        </div>
      </section>

      <!-- TAB: SECURITY -->
      <section class="tab" id="tab-security">
        <div class="grid-2">
          <div class="card">
            <h2>🛡️ Antinuke & AutoMod Guards</h2>
            <p class="desc">Protect your server from rogue admin raids, spam floods, and unauthorized edits.</p>
            <div class="toggle-row">
              <div><strong>Antinuke Defense Protocol</strong><div style="font-size:.8rem;color:var(--muted)">Auto-bans & reverts unauthorized channel/role/ban/kick changes</div></div>
              <label class="switch"><input type="checkbox" id="sec-antinuke" onchange="saveAntinuke(this.checked)" /><span class="slider"></span></label>
            </div>
            <div class="toggle-row">
              <div><strong>AutoMod Chat Guard</strong><div style="font-size:.8rem;color:var(--muted)">Invite filter, Nitro scam shield, spam & flood protection</div></div>
              <label class="switch"><input type="checkbox" id="sec-automod" /><span class="slider"></span></label>
            </div>
            <div class="form-group" style="margin-top:12px">
              <label>AutoMod Protected Channels (leave all unchecked for server-wide)</label>
              <div class="multi-ch-box" id="automod-ch-list"></div>
            </div>
            <button class="btn btn-primary" onclick="saveAutoMod()">💾 Save AutoMod Settings</button>
          </div>

          <div class="card">
            <h2>🚨 Emergency Lockdown Controls</h2>
            <p class="desc">Instantly lock down or restore server channels during emergencies.</p>
            <div class="row" style="margin-bottom:14px">
              <button class="btn btn-danger" onclick="runLockdown('lock_vcs')">🔒 Lock All Voice</button>
              <button class="btn btn-secondary" onclick="runLockdown('unlock_vcs')">🔓 Unlock All Voice</button>
              <button class="btn btn-danger" onclick="runLockdown('hide_all')">👁️ Hide All Channels</button>
              <button class="btn btn-secondary" onclick="runLockdown('unhide_all')">👀 Unhide All Channels</button>
            </div>
            <div class="form-group">
              <label>Server-Wide Slowmode (seconds, 0 = disable)</label>
              <div class="row">
                <input type="number" id="slowmode-secs" value="0" min="0" max="21600" style="max-width:160px" />
                <button class="btn btn-secondary" onclick="runLockdown('slowmode')">⏱️ Apply Slowmode</button>
              </div>
            </div>
          </div>
        </div>

        <div class="card">
          <h2>👑 Extra Owners, Whitelist & Bot Admins</h2>
          <p class="desc">Extra Owners have full bot rights equal to Server Owner. Whitelisted users bypass Antinuke & AutoMod.</p>
          <div class="row" style="margin-bottom:16px">
            <select id="access-member-pick" style="max-width:300px"></select>
            <button class="btn btn-primary btn-sm" onclick="addAccess('add_extraowner')">+ Extra Owner</button>
            <button class="btn btn-blurple btn-sm" onclick="addAccess('add_whitelist')">+ Whitelist</button>
            <button class="btn btn-secondary btn-sm" onclick="addAccess('add_admin')">+ Bot Admin</button>
          </div>
          <div class="grid-4" style="margin-bottom:0">
            <div><div class="stat-lbl">Extra Owners</div><div class="chip-list" id="list-extraowners"></div></div>
            <div><div class="stat-lbl">Whitelisted Users</div><div class="chip-list" id="list-whitelist"></div></div>
            <div><div class="stat-lbl">Bot Admins</div><div class="chip-list" id="list-admins"></div></div>
          </div>
        </div>
      </section>

      <!-- TAB: REACTION ROLES STUDIO -->
      <section class="tab" id="tab-reactionroles">
        <div class="grid-2">
          <div class="card">
            <h2>🎭 Visual Reaction Role Builder</h2>
            <p class="desc">Select from ALL channels, ALL real custom server emoji icons, and filtered assignable roles (divider & bot roles automatically excluded).</p>
            <div class="form-group">
              <label>Target Channel</label>
              <select id="rr-channel" onchange="renderRRPreview()"></select>
            </div>
            <div class="grid-2" style="margin-bottom:0;gap:10px">
              <div class="form-group"><label>Panel Title</label><input type="text" id="rr-title" value="GRAB YOUR ROLES" oninput="renderRRPreview()" /></div>
              <div class="form-group"><label>Embed Color</label><input type="text" id="rr-color" value="#8b5cf6" oninput="renderRRPreview()" /></div>
            </div>
            <div class="form-group">
              <label>Description</label>
              <textarea id="rr-desc" rows="2" oninput="renderRRPreview()">Click any reaction below to claim or remove your roles!</textarea>
            </div>

            <div class="card" style="background:var(--card2);padding:14px;margin-bottom:14px">
              <div class="form-group">
                <label>1. Pick Emoji (Visual Custom Server Emojis + Standard)</label>
                <input type="text" id="rr-em-search" placeholder="Search emoji name (e.g. hellgurl, fire)..." oninput="renderRREmojis()" style="margin-bottom:8px" />
                <div class="emoji-grid" id="rr-emoji-grid"></div>
              </div>
              <div class="form-group">
                <label>2. Pick Assignable Role (Filtered — No ---- Dividers!)</label>
                <select id="rr-role"></select>
              </div>
              <button class="btn btn-blurple btn-sm" onclick="addRRPair()">➕ Add Emoji ➔ Role Pair</button>
            </div>

            <div id="rr-staged-list" class="form-group"></div>
            <button class="btn btn-primary" onclick="publishRR()">🚀 Publish Reaction Role Panel to Discord</button>
          </div>

          <div>
            <div class="card">
              <h2>👀 Live Discord Panel Preview</h2>
              <p class="desc">Exactly how your panel will appear in Discord.</p>
              <div class="discord-preview" id="rr-preview"></div>
            </div>
            <div class="card">
              <h2>📜 Active Reaction Role Panels</h2>
              <p class="desc">Currently running reaction role messages in this server.</p>
              <div id="rr-active-list"></div>
            </div>
          </div>
        </div>
      </section>

      <!-- TAB: ONBOARDING (WELCOME & AUTOROLE) -->
      <section class="tab" id="tab-onboarding">
        <div class="grid-2">
          <div class="card">
            <h2>🏷️ Autorole & Join Prefix</h2>
            <p class="desc">Automatically assign roles and formatted prefixes to joining humans or bots.</p>
            <div class="form-group"><label>Human Autorole</label><select id="ob-human-role"></select></div>
            <div class="form-group"><label>Bot Autorole</label><select id="ob-bot-role"></select></div>
            <div class="form-group"><label>Auto Nickname Prefix</label><input type="text" id="ob-prefix" placeholder="e.g. HFC | " /></div>
            <button class="btn btn-primary" onclick="saveOnboarding('autorole')">💾 Save Autorole & Prefix</button>
          </div>

          <div class="card">
            <h2>🎨 Welcome Cards (Greet) & Farewell (Bye)</h2>
            <p class="desc">Send styled custom welcome banners & farewell cards.</p>
            <div class="toggle-row">
              <div><strong>Enable Welcome Cards</strong></div>
              <label class="switch"><input type="checkbox" id="ob-greet-enabled" /><span class="slider"></span></label>
            </div>
            <div class="form-group">
              <label>Welcome Template Theme</label>
              <select id="ob-greet-tmpl">
                <option value="1">Theme 1 — Cyber Crimson (Default)</option>
                <option value="2">Theme 2 — Hellfire Royal</option>
                <option value="3">Theme 3 — Neon Midnight</option>
              </select>
            </div>
            <div class="form-group">
              <label>Welcome Channels (Select up to 3)</label>
              <div class="multi-ch-box" id="ob-greet-chs"></div>
            </div>
            <div class="form-group"><label>Custom Welcome Message</label><input type="text" id="ob-greet-msg" placeholder="Welcome to the club!" /></div>
            <div class="form-group"><label>Welcome Banner GIF / Image URL</label><input type="url" id="ob-greet-banner" placeholder="https://..." /></div>
            <div class="form-group"><label>Farewell (/bye) Channel</label><select id="ob-bye-ch"></select></div>
            <div class="row">
              <button class="btn btn-primary" onclick="saveOnboarding('greet')">💾 Save Welcome & Bye</button>
              <button class="btn btn-secondary" onclick="testGreet()">🧪 Send Live Welcome Preview</button>
            </div>
          </div>
        </div>
      </section>

      <!-- TAB: LEVELING -->
      <section class="tab" id="tab-leveling">
        <div class="grid-2">
          <div class="card">
            <h2>📈 Leveling & Voice XP Settings</h2>
            <p class="desc">Members earn XP in chat and Voice Channels (Owners, Extra Owners & Admins exempt).</p>
            <div class="toggle-row">
              <div><strong>Leveling System Enabled</strong></div>
              <label class="switch"><input type="checkbox" id="lvl-enabled" /><span class="slider"></span></label>
            </div>
            <div class="form-group"><label>Level-Up Announcement Channel</label><select id="lvl-ch"></select></div>
            <button class="btn btn-primary" onclick="saveLeveling()">💾 Save Leveling Settings</button>
          </div>
          <div class="card">
            <h2>🏆 Server XP Leaderboard</h2>
            <p class="desc">Top active members across chat & VC.</p>
            <div style="max-height:420px;overflow-y:auto">
              <table><thead><tr><th>#</th><th>Member</th><th>Level</th><th>Total XP</th><th>Actions</th></tr></thead><tbody id="lvl-table"></tbody></table>
            </div>
          </div>
        </div>
      </section>

      <!-- TAB: BIRTHDAYS -->
      <section class="tab" id="tab-birthdays">
        <div class="grid-2">
          <div class="card">
            <h2>🎂 Hellfire Birthday Configuration</h2>
            <p class="desc">Post the interactive Birthday registration panel and configure daily Hellfire Blessing announcements.</p>
            <div class="toggle-row">
              <div><strong>Birthday Wishes Enabled</strong></div>
              <label class="switch"><input type="checkbox" id="bd-enabled" /><span class="slider"></span></label>
            </div>
            <div class="form-group"><label>Birthday Announcement Channel</label><select id="bd-ann-ch"></select></div>
            <div class="form-group"><label>Registration Button Panel Channel</label><select id="bd-panel-ch"></select></div>
            <div class="row">
              <button class="btn btn-primary" onclick="saveBirthdays()">💾 Save Settings</button>
              <button class="btn btn-blurple" onclick="postBirthdayPanel()">🔘 Post Birthday Button Panel</button>
            </div>
          </div>
          <div class="card">
            <h2>🎈 Registered Member Birthdays</h2>
            <p class="desc">Sorted by nearest upcoming birthday.</p>
            <div style="max-height:420px;overflow-y:auto">
              <table><thead><tr><th>Member</th><th>Date</th><th>Countdown</th><th>Action</th></tr></thead><tbody id="bd-table"></tbody></table>
            </div>
          </div>
        </div>
      </section>

      <!-- TAB: VOICE & BUMP -->
      <section class="tab" id="tab-voicebump">
        <div class="grid-2">
          <div class="card">
            <h2>🔊 24/7 Voice & Follow Engine</h2>
            <p class="desc">Manage persistent DAVE E2EE voice connections and Owner Follow Mode.</p>
            <div id="vc-live-pill" class="pill" style="margin-bottom:14px;display:inline-block">Checking VC status...</div>
            <div class="form-group"><label>Target Voice Channel</label><select id="vc-ch"></select></div>
            <div class="toggle-row">
              <div><strong>24/7 Auto-Reconnect Stay-in-VC</strong></div>
              <label class="switch"><input type="checkbox" id="vc-stay-enabled" /><span class="slider"></span></label>
            </div>
            <div class="row" style="margin-bottom:14px">
              <button class="btn btn-primary" onclick="connectVC()">🔊 Connect & Stay 24/7</button>
              <button class="btn btn-danger" onclick="disconnectVC()">🔇 Disconnect VC</button>
            </div>
            <div class="toggle-row">
              <div><strong>Auto-Follow Bot Owner Across VCs</strong></div>
              <label class="switch"><input type="checkbox" id="vc-follow-enabled" onchange="toggleFollow(this.checked)" /><span class="slider"></span></label>
            </div>
          </div>

          <div class="card">
            <h2>🚀 Auto-Bump Reminder Scheduler</h2>
            <p class="desc">Automatically remind members to run /bump on Disboard intervals.</p>
            <div class="toggle-row">
              <div><strong>Enable Auto-Bump Notifications</strong></div>
              <label class="switch"><input type="checkbox" id="bump-enabled" /><span class="slider"></span></label>
            </div>
            <div class="form-group"><label>Bump Channel</label><select id="bump-ch"></select></div>
            <div class="grid-2" style="margin-bottom:0;gap:10px">
              <div class="form-group"><label>Interval (Minutes)</label><input type="number" id="bump-interval" value="120" min="1" max="1440" /></div>
              <div class="form-group"><label>Reminder Text</label><input type="text" id="bump-text" value="/bump" /></div>
            </div>
            <div class="form-group"><label>Optional Ping Role</label><select id="bump-role"></select></div>
            <button class="btn btn-primary" onclick="saveBump()">💾 Save Bump Scheduler</button>
          </div>
        </div>
      </section>

      <!-- TAB: CHECKLISTS -->
      <section class="tab" id="tab-checklists">
        <div class="grid-2">
          <div class="card">
            <h2>➕ Create Live Touchable Checklist in Discord</h2>
            <p class="desc">Sends an interactive button checklist to Discord that syncs 2-way with this dashboard.</p>
            <div class="form-group"><label>Target Channel</label><select id="cl-ch"></select></div>
            <div class="form-group"><label>Checklist Title</label><input type="text" id="cl-title" value="Server Todo Checklist" /></div>
            <div class="form-group"><label>Tasks (one per line, max 20)</label><textarea id="cl-tasks" rows="5" placeholder="Setup reaction roles&#10;Configure birthdays&#10;Launch event"></textarea></div>
            <div class="toggle-row">
              <div><strong>Shared Mode (Anyone in server can tick)</strong></div>
              <label class="switch"><input type="checkbox" id="cl-shared" /><span class="slider"></span></label>
            </div>
            <button class="btn btn-primary" onclick="createChecklist()">📋 Send Checklist to Discord</button>
          </div>
          <div class="card">
            <h2>📋 Active Checklists (Live Synced)</h2>
            <p class="desc">Tick or untick here and Discord updates automatically!</p>
            <div id="cl-list"></div>
          </div>
        </div>
      </section>

      <!-- TAB: UTILITIES (EMBED BUILDER & BANS) -->
      <section class="tab" id="tab-utilities">
        <div class="grid-2">
          <div class="card">
            <h2>⚡ Custom Embed Announcement Sender</h2>
            <p class="desc">Send a sleek announcement or custom card directly as the bot (Carl-bot Embed Builder).</p>
            <div class="form-group"><label>Target Channel</label><select id="em-ch"></select></div>
            <div class="form-group"><label>Optional Plain Message / Ping (above embed)</label><input type="text" id="em-content" placeholder="e.g. @everyone New Announcement!" /></div>
            <div class="grid-2" style="margin-bottom:0;gap:10px">
              <div class="form-group"><label>Embed Title</label><input type="text" id="em-title" placeholder="🔥 HELLFIRE ANNOUNCEMENT" /></div>
              <div class="form-group"><label>Accent Color</label><input type="text" id="em-color" value="#ff2a55" /></div>
            </div>
            <div class="form-group"><label>Embed Description</label><textarea id="em-desc" rows="4" placeholder="Write your announcement here..."></textarea></div>
            <div class="grid-2" style="margin-bottom:0;gap:10px">
              <div class="form-group"><label>Image / Banner URL (optional)</label><input type="url" id="em-img" placeholder="https://..." /></div>
              <div class="form-group"><label>Footer Text (optional)</label><input type="text" id="em-footer" placeholder="HELLFIRE CLUB" /></div>
            </div>
            <button class="btn btn-primary" onclick="sendEmbed()">🚀 Send Embed to Discord</button>
          </div>

          <div class="card">
            <h2>🔨 Server Ban Manager</h2>
            <p class="desc">Inspect banned users and unban directly from the web dashboard.</p>
            <button class="btn btn-secondary btn-sm" onclick="loadBans()" style="margin-bottom:12px">↻ Fetch Banned Users</button>
            <div id="bans-list" style="max-height:420px;overflow-y:auto">Click "Fetch Banned Users" to inspect server bans.</div>
          </div>
        </div>
      </section>
    </div>
  </main>

  <div class="toast-wrap" id="toasts"></div>

<script>
let ME = null;
let G = null;
let CURRENT_GID = new URLSearchParams(window.location.search).get('guild') || '';
let RR_STAGED = [];
let RR_SELECTED_EMOJI = null;
const STD_EMOJIS = ['🔥','👑','⚔️','🛡️','🎮','💎','⭐','❤️','💀','🎉','♂️','♀️','🔞','💻','📱','🎂','🏆','🌟','🔔','🩸','😈','🖤','💜','✅'];

function esc(s) {{
  return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
}}

function toast(msg, isErr=false) {{
  const el = document.createElement('div');
  el.className = 'toast ' + (isErr ? 'err' : 'ok');
  el.textContent = msg;
  document.getElementById('toasts').appendChild(el);
  setTimeout(() => el.remove(), 4200);
}}

async function api(url, opts={{}}) {{
  const res = await fetch(url, {{
    headers: {{ 'Content-Type': 'application/json' }},
    ...opts
  }});
  if (res.status === 401) {{ window.location.href = '/login'; return null; }}
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
  return data;
}}

async function logout() {{
  await fetch('/auth/logout', {{ method: 'POST' }});
  window.location.href = '/login';
}}

document.querySelectorAll('.nav-btn').forEach(btn => {{
  btn.addEventListener('click', () => {{
    document.querySelectorAll('.nav-btn').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
    btn.classList.add('active');
    const tabId = btn.dataset.tab;
    document.getElementById('tab-' + tabId).classList.add('active');
    document.getElementById('page-title').textContent = btn.textContent.trim();
    document.getElementById('sidebar').classList.remove('open');
  }});
}});

function fillChannelSelect(id, includeNone=false, noneLabel='-- None --') {{
  const sel = document.getElementById(id);
  const opts = [];
  if (includeNone) opts.push(`<option value="">${{esc(noneLabel)}}</option>`);
  for (const c of G.channels) {{
    const icon = c.type === 'announcement' ? '📢' : '#';
    const warn = (!c.can_send ? ' ⚠️' : '');
    opts.push(`<option value="${{c.id}}">${{icon}} ${{esc(c.name)}} [${{esc(c.category)}}]${{warn}}</option>`);
  }}
  sel.innerHTML = opts.join('');
}}

function fillVoiceSelect(id) {{
  const sel = document.getElementById(id);
  sel.innerHTML = G.voice_channels.map(c => `<option value="${{c.id}}">🔊 ${{esc(c.name)}} [${{esc(c.category)}}]</option>`).join('') || '<option value="">No Voice Channels</option>';
}}

function fillRoleSelect(id, includeNone=false, noneLabel='-- None --', onlyAssignable=true) {{
  const sel = document.getElementById(id);
  const opts = [];
  if (includeNone) opts.push(`<option value="">${{esc(noneLabel)}}</option>`);
  const roles = G.roles.filter(r => onlyAssignable ? r.assignable : (!r.is_separator && !r.managed));
  for (const r of roles) {{
    opts.push(`<option value="${{r.id}}">@${{esc(r.name)}} (pos #${{r.position}})</option>`);
  }}
  if (!opts.length) opts.push('<option value="">No assignable roles below bot top role</option>');
  sel.innerHTML = opts.join('');
}}

async function init() {{
  try {{
    ME = await api('/api/me');
    if (!ME) return;
    document.getElementById('bot-name').textContent = ME.bot.name;
    if (ME.bot.avatar) document.getElementById('bot-avatar').src = ME.bot.avatar;
    document.getElementById('bot-ping').textContent = `● Online • ${{ME.bot.latency_ms}}ms • ${{ME.bot.command_count}} cmds`;
    document.getElementById('user-name').textContent = ME.user.name;
    document.getElementById('user-avatar').src = ME.user.avatar;

    const gSel = document.getElementById('guild-select');
    if (!ME.guilds.length) {{
      toast('No authorized servers found for your account.', true);
      return;
    }}
    gSel.innerHTML = ME.guilds.map(g => `<option value="${{g.id}}">${{esc(g.name)}} (${{g.member_count}})</option>`).join('');
    if (CURRENT_GID && ME.guilds.some(g => g.id === CURRENT_GID)) gSel.value = CURRENT_GID;
    else CURRENT_GID = ME.guilds[0].id;
    gSel.value = CURRENT_GID;
    gSel.addEventListener('change', () => {{ CURRENT_GID = gSel.value; loadGuild(); }});

    await Promise.all([loadGuild(), loadLogs()]);
  }} catch (e) {{
    toast(e.message, true);
  }}
}}

async function loadGuild() {{
  if (!CURRENT_GID) return;
  try {{
    G = await api(`/api/guild/${{CURRENT_GID}}/full`);
    if (!G) return;
    renderAll();
  }} catch (e) {{
    toast(e.message, true);
  }}
}}

async function loadLogs() {{
  try {{
    const logs = await api('/api/logs');
    if (!logs) return;
    document.getElementById('live-log-box').textContent = logs.bot_log.join('\\n') || 'No recent log output.';
    const errPill = document.getElementById('err-count-pill');
    const errs = logs.error_log.filter(Boolean).length;
    errPill.textContent = `Error Lines: ${{errs}}`;
    errPill.className = 'pill ' + (errs > 0 ? 'warn' : 'ok');
  }} catch (e) {{}}
}}

function renderAll() {{
  const g = G.guild;
  const m = G.modules;
  document.getElementById('pill-bot-role').textContent = `Bot Role: @${{g.bot_top_role}} (#${{g.bot_top_pos}})`;

  // Overview stats
  document.getElementById('overview-stats').innerHTML = `
    <div class="card"><div class="stat-lbl">Server Members</div><div class="stat-val">${{g.member_count}}</div><div style="color:var(--muted);font-size:.82rem">${{g.human_count}} humans • ${{g.bot_count}} bots</div></div>
    <div class="card"><div class="stat-lbl">Channels & Roles</div><div class="stat-val">${{g.text_channel_count}} <span style="font-size:1rem;color:var(--muted)">ch</span> / ${{G.roles.filter(r=>r.assignable).length}} <span style="font-size:1rem;color:var(--muted)">roles</span></div><div style="color:var(--muted);font-size:.82rem">${{g.emoji_count}} custom server emojis</div></div>
    <div class="card"><div class="stat-lbl">Voice Activity</div><div class="stat-val">${{g.voice_members}} <span style="font-size:1rem;color:var(--muted)">in VC</span></div><div style="color:${{m.voice.connected?'#4ade80':'var(--muted)'}};font-size:.82rem">${{m.voice.connected ? '🔊 Bot in #' + esc(m.voice.current_channel_name) : 'Bot not in VC'}}</div></div>
    <div class="card"><div class="stat-lbl">Reaction Roles & Lists</div><div class="stat-val">${{m.reaction_roles.length}} <span style="font-size:1rem;color:var(--muted)">panels</span></div><div style="color:var(--muted);font-size:.82rem">${{m.checklists.length}} checklists • ${{m.birthdays.users.length}} birthdays</div></div>
  `;

  // Quick toggles
  document.getElementById('quick-toggles').innerHTML = [
    ['Antinuke Defense', m.antinuke.enabled, `quickToggle('antinuke', this.checked)`],
    ['AutoMod Chat Filter', m.automod.enabled, `quickToggle('automod', this.checked)`],
    ['Leveling & Voice XP', m.leveling.enabled, `quickToggle('leveling', this.checked)`],
    ['Welcome Cards (Greet)', m.greet.enabled, `quickToggle('greet', this.checked)`],
    ['Birthday Wishes', m.birthdays.enabled, `quickToggle('birthdays', this.checked)`],
    ['Follow Bot Owner VC', m.voice.follow_enabled, `toggleFollow(this.checked)`],
  ].map(([label, on, fn]) => `
    <div class="toggle-row">
      <div><strong>${{label}}</strong></div>
      <label class="switch"><input type="checkbox" ${{on?'checked':''}} onchange="${{fn}}" /><span class="slider"></span></label>
    </div>
  `).join('');

  // Security tab
  document.getElementById('sec-antinuke').checked = m.antinuke.enabled;
  document.getElementById('sec-automod').checked = m.automod.enabled;
  const amSet = new Set(m.automod.channels);
  document.getElementById('automod-ch-list').innerHTML = G.channels.map(c =>
    `<label class="ch-check"><input type="checkbox" class="am-ch-cb" value="${{c.id}}" ${{amSet.has(c.id)?'checked':''}} /> #${{esc(c.name)}}</label>`
  ).join('');
  document.getElementById('access-member-pick').innerHTML = G.members.map(u =>
    `<option value="${{u.id}}">${{esc(u.display_name)}} (@${{esc(u.username)}})</option>`
  ).join('');
  renderAccessList('list-extraowners', m.access.extraowners, 'remove_extraowner');
  renderAccessList('list-whitelist', m.access.whitelist, 'remove_whitelist');
  renderAccessList('list-admins', m.access.admins, 'remove_admin');

  // Reaction roles tab
  fillChannelSelect('rr-channel');
  fillRoleSelect('rr-role', false, '', true);
  renderRREmojis();
  renderRRStaged();
  renderRRPreview();
  renderRRActive();

  // Onboarding tab
  fillRoleSelect('ob-human-role', true, '-- Disabled --', true);
  fillRoleSelect('ob-bot-role', true, '-- Disabled --', true);
  document.getElementById('ob-human-role').value = m.autorole.human_role_id || '';
  document.getElementById('ob-bot-role').value = m.autorole.bot_role_id || '';
  document.getElementById('ob-prefix').value = m.autorole.default_prefix || '';
  document.getElementById('ob-greet-enabled').checked = m.greet.enabled;
  document.getElementById('ob-greet-tmpl').value = String(m.greet.template || 1);
  document.getElementById('ob-greet-msg').value = m.greet.message || '';
  document.getElementById('ob-greet-banner').value = m.greet.banner_url || '';
  const grSet = new Set(m.greet.channel_ids);
  document.getElementById('ob-greet-chs').innerHTML = G.channels.map(c =>
    `<label class="ch-check"><input type="checkbox" class="gr-ch-cb" value="${{c.id}}" ${{grSet.has(c.id)?'checked':''}} /> #${{esc(c.name)}}</label>`
  ).join('');
  fillChannelSelect('ob-bye-ch', true, '-- Farewell Disabled --');
  document.getElementById('ob-bye-ch').value = m.greet.bye_channel_id || '';

  // Leveling tab
  document.getElementById('lvl-enabled').checked = m.leveling.enabled;
  fillChannelSelect('lvl-ch', true, 'Current Chat (Where Member Leveled Up)');
  document.getElementById('lvl-ch').value = m.leveling.channel_id || '';
  document.getElementById('lvl-table').innerHTML = m.leveling.leaderboard.map((u, i) => `
    <tr>
      <td><strong>#${{i+1}}</strong></td>
      <td><div class="row" style="gap:8px"><img src="${{u.avatar}}" width="24" height="24" style="border-radius:50%" /><span>${{esc(u.name)}}</span></div></td>
      <td><span class="pill ok">Lv.${{u.level}}</span></td>
      <td>${{u.total_xp.toLocaleString()}} XP</td>
      <td><button class="btn btn-danger btn-sm" onclick="resetXP('${{u.id}}')">Reset</button></td>
    </tr>
  `).join('') || '<tr><td colspan="5" style="color:var(--muted)">No XP tracked yet.</td></tr>';

  // Birthdays tab
  document.getElementById('bd-enabled').checked = m.birthdays.enabled;
  fillChannelSelect('bd-ann-ch', true, '-- Not Set --');
  fillChannelSelect('bd-panel-ch', true, '-- Not Set --');
  document.getElementById('bd-ann-ch').value = m.birthdays.channel_id || '';
  document.getElementById('bd-panel-ch').value = m.birthdays.input_channel_id || '';
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  document.getElementById('bd-table').innerHTML = m.birthdays.users.map(u => `
    <tr>
      <td><div class="row" style="gap:8px"><img src="${{u.avatar}}" width="24" height="24" style="border-radius:50%" /><span>${{esc(u.name)}}</span></div></td>
      <td>${{months[(u.month||1)-1]}} ${{u.day}}${{u.year ? ', ' + u.year : ''}}</td>
      <td>${{u.days_until === 0 ? '<span class="pill ok">🎉 Today!</span>' : u.days_until + ' days'}}</td>
      <td><button class="btn btn-danger btn-sm" onclick="removeBirthday('${{u.id}}')">Remove</button></td>
    </tr>
  `).join('') || '<tr><td colspan="4" style="color:var(--muted)">No birthdays registered yet.</td></tr>';

  // Voice & Bump tab
  const vcPill = document.getElementById('vc-live-pill');
  vcPill.textContent = m.voice.connected ? `🔊 Live Connected to #${{m.voice.current_channel_name}}` : '🔇 Currently Disconnected';
  vcPill.className = 'pill ' + (m.voice.connected ? 'ok' : '');
  fillVoiceSelect('vc-ch');
  if (m.voice.stay_channel_id) document.getElementById('vc-ch').value = m.voice.stay_channel_id;
  document.getElementById('vc-stay-enabled').checked = m.voice.stay_enabled;
  document.getElementById('vc-follow-enabled').checked = m.voice.follow_enabled;
  document.getElementById('bump-enabled').checked = m.bump.enabled;
  fillChannelSelect('bump-ch', true, '-- Select Bump Channel --');
  document.getElementById('bump-ch').value = m.bump.channel_id || '';
  document.getElementById('bump-interval').value = m.bump.interval_minutes || 120;
  document.getElementById('bump-text').value = m.bump.bump_text || '/bump';
  fillRoleSelect('bump-role', true, '-- No Ping Role --', false);
  document.getElementById('bump-role').value = m.bump.ping_role_id || '';

  // Checklists tab
  fillChannelSelect('cl-ch');
  renderChecklists();

  // Utilities tab
  fillChannelSelect('em-ch');
}}

function renderAccessList(elId, items, rmAction) {{
  const el = document.getElementById(elId);
  el.innerHTML = items.map(u => `
    <span class="user-pill"><img src="${{u.avatar}}" /><span>${{esc(u.name)}}</span><button title="Remove" onclick="rmAccess('${{rmAction}}','${{u.id}}')">×</button></span>
  `).join('') || '<span style="color:var(--muted);font-size:.82rem">None</span>';
}}

async function quickToggle(mod, val) {{
  try {{
    if (mod === 'antinuke') await api(`/api/guild/${{CURRENT_GID}}/security`, {{ method:'POST', body: JSON.stringify({{action:'toggle_antinuke', enabled:val}}) }});
    else if (mod === 'automod') await api(`/api/guild/${{CURRENT_GID}}/security`, {{ method:'POST', body: JSON.stringify({{action:'save_automod', enabled:val, channels:G.modules.automod.channels}}) }});
    else if (mod === 'leveling') await api(`/api/guild/${{CURRENT_GID}}/leveling`, {{ method:'POST', body: JSON.stringify({{action:'save', enabled:val, channel_id:G.modules.leveling.channel_id}}) }});
    else if (mod === 'greet') {{ const gr = G.modules.greet; await api(`/api/guild/${{CURRENT_GID}}/onboarding`, {{ method:'POST', body: JSON.stringify({{section:'greet', ...gr, enabled:val}}) }}); }}
    else if (mod === 'birthdays') {{ const bd = G.modules.birthdays; await api(`/api/guild/${{CURRENT_GID}}/birthdays`, {{ method:'POST', body: JSON.stringify({{action:'save', enabled:val, channel_id:bd.channel_id, input_channel_id:bd.input_channel_id}}) }}); }}
    toast('Updated successfully!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); await loadGuild(); }}
}}

async function saveAntinuke(val) {{ await quickToggle('antinuke', val); }}
async function saveAutoMod() {{
  try {{
    const enabled = document.getElementById('sec-automod').checked;
    const channels = [...document.querySelectorAll('.am-ch-cb:checked')].map(c => c.value);
    await api(`/api/guild/${{CURRENT_GID}}/security`, {{ method:'POST', body: JSON.stringify({{action:'save_automod', enabled, channels}}) }});
    toast('AutoMod settings saved!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function addAccess(action) {{
  const uid = document.getElementById('access-member-pick').value;
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/security`, {{ method:'POST', body: JSON.stringify({{action, user_id: uid}}) }});
    toast('Access updated!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function rmAccess(action, uid) {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/security`, {{ method:'POST', body: JSON.stringify({{action, user_id: uid}}) }});
    toast('Removed!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function runLockdown(mode) {{
  try {{
    const secs = parseInt(document.getElementById('slowmode-secs').value || '0', 10);
    const res = await api(`/api/guild/${{CURRENT_GID}}/lockdown`, {{ method:'POST', body: JSON.stringify({{mode, seconds: secs}}) }});
    toast(`Done! Updated ${{res.updated_channels}} channel(s).`);
  }} catch (e) {{ toast(e.message, true); }}
}}

function renderRREmojis() {{
  const q = (document.getElementById('rr-em-search').value || '').trim().toLowerCase();
  const grid = document.getElementById('rr-emoji-grid');
  const htmlParts = [];
  G.emojis.forEach((em, idx) => {{
    if (q && !em.name.toLowerCase().includes(q)) return;
    const sel = (RR_SELECTED_EMOJI && RR_SELECTED_EMOJI.markup === em.markup) ? 'selected' : '';
    htmlParts.push(`<button type="button" class="em-btn ${{sel}}" title=":${{esc(em.name)}}:" onclick="pickCustomEmoji(${{idx}})"><img src="${{em.url}}" alt="${{esc(em.name)}}" /></button>`);
  }});
  STD_EMOJIS.forEach((icon, idx) => {{
    const sel = (RR_SELECTED_EMOJI && RR_SELECTED_EMOJI.markup === icon) ? 'selected' : '';
    htmlParts.push(`<button type="button" class="em-btn ${{sel}}" onclick="pickStdEmoji(${{idx}})">${{icon}}</button>`);
  }});
  grid.innerHTML = htmlParts.join('');
}}

function pickCustomEmoji(idx) {{ RR_SELECTED_EMOJI = G.emojis[idx]; renderRREmojis(); }}
function pickStdEmoji(idx) {{ const icon = STD_EMOJIS[idx]; RR_SELECTED_EMOJI = {{ markup: icon, url: null, name: icon }}; renderRREmojis(); }}

function addRRPair() {{
  if (!RR_SELECTED_EMOJI) {{ toast('Select an emoji first!', true); return; }}
  const rSel = document.getElementById('rr-role');
  const roleId = rSel.value;
  if (!roleId) {{ toast('Select an assignable role!', true); return; }}
  if (RR_STAGED.length >= 20) {{ toast('Maximum 20 pairs per panel!', true); return; }}
  if (RR_STAGED.some(p => p.emoji === RR_SELECTED_EMOJI.markup)) {{ toast('Emoji already added to this panel!', true); return; }}
  const roleObj = G.roles.find(r => r.id === roleId);
  RR_STAGED.push({{
    emoji: RR_SELECTED_EMOJI.markup,
    emoji_url: RR_SELECTED_EMOJI.url,
    role_id: roleId,
    role_name: roleObj ? roleObj.name : roleId,
    role_color: roleObj ? roleObj.color : '#99aab5',
  }});
  RR_SELECTED_EMOJI = null;
  renderRREmojis();
  renderRRStaged();
  renderRRPreview();
}}

function removeStagedRR(idx) {{
  RR_STAGED.splice(idx, 1);
  renderRRStaged();
  renderRRPreview();
}}

function renderRRStaged() {{
  const el = document.getElementById('rr-staged-list');
  if (!RR_STAGED.length) {{
    el.innerHTML = '<div style="font-size:.84rem;color:var(--muted)">No pairs added yet (add 1–20 pairs above).</div>';
    return;
  }}
  el.innerHTML = RR_STAGED.map((p, i) => `
    <span class="role-badge">
      ${{p.emoji_url ? `<img src="${{p.emoji_url}}" width="18" height="18" />` : esc(p.emoji)}}
      <span>➔</span>
      <span class="role-dot" style="background:${{p.role_color}}"></span>
      <span>@${{esc(p.role_name)}}</span>
      <button style="background:none;border:none;color:#f87171;cursor:pointer;font-weight:800" onclick="removeStagedRR(${{i}})">×</button>
    </span>
  `).join('');
}}

function renderRRPreview() {{
  const title = document.getElementById('rr-title').value || 'Reaction Roles';
  const desc = document.getElementById('rr-desc').value || '';
  const color = document.getElementById('rr-color').value || '#8b5cf6';
  const prev = document.getElementById('rr-preview');
  prev.style.borderLeftColor = color;
  const lines = RR_STAGED.map(p => `<div>• ${{p.emoji_url ? `<img src="${{p.emoji_url}}" width="18" style="vertical-align:middle" />` : esc(p.emoji)}} ➔ <span style="color:#c7d2fe;background:rgba(88,101,242,0.28);padding:1px 6px;border-radius:4px">@${{esc(p.role_name)}}</span></div>`).join('') || '<div style="color:#94a3b8"><i>Add Emoji + Role pairs to preview...</i></div>';
  prev.innerHTML = `<h3>🎭 ${{esc(title)}}</h3><p style="margin-bottom:10px">${{esc(desc)}}</p><strong>React below to claim your roles:</strong><div style="margin-top:6px">${{lines}}</div>`;
}}

function renderRRActive() {{
  const el = document.getElementById('rr-active-list');
  const panels = G.modules.reaction_roles;
  if (!panels.length) {{ el.innerHTML = '<div style="color:var(--muted);font-size:.86rem">No reaction role panels configured yet.</div>'; return; }}
  el.innerHTML = panels.map(p => `
    <div style="padding:12px;background:var(--card2);border:1px solid var(--border);border-radius:12px;margin-bottom:10px">
      <div class="row" style="justify-content:space-between;margin-bottom:6px">
        <strong>🎭 ${{esc(p.title)}} <span style="color:var(--muted);font-weight:500">${{esc(p.channel_name)}}</span></strong>
        <div class="row" style="gap:6px">
          ${{p.jump_url ? `<a class="btn btn-secondary btn-sm" href="${{p.jump_url}}" target="_blank">🔗 Jump</a>` : ''}}
          <button class="btn btn-danger btn-sm" onclick="deleteRRPanel('${{p.message_id}}')">Delete</button>
        </div>
      </div>
      <div>${{p.pairs.map(x => `<span class="role-badge">${{x.emoji_url ? `<img src="${{x.emoji_url}}" width="16" height="16" />` : esc(x.emoji_raw)}} ➔ <span class="role-dot" style="background:${{x.role_color}}"></span>${{esc(x.role_name)}}</span>`).join('')}}</div>
    </div>
  `).join('');
}}

async function publishRR() {{
  try {{
    const res = await api(`/api/guild/${{CURRENT_GID}}/reactionroles/publish`, {{
      method:'POST',
      body: JSON.stringify({{
        channel_id: document.getElementById('rr-channel').value,
        title: document.getElementById('rr-title').value,
        description: document.getElementById('rr-desc').value,
        color: document.getElementById('rr-color').value,
        pairs: RR_STAGED.map(p => ({{ emoji: p.emoji, role_id: p.role_id }})),
      }})
    }});
    toast('Reaction Role panel published to Discord!');
    RR_STAGED = [];
    renderRRStaged();
    renderRRPreview();
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function deleteRRPanel(msgId) {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/reactionroles/${{msgId}}?delete_message=1`, {{ method:'DELETE' }});
    toast('Reaction Role panel deleted!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function saveOnboarding(section) {{
  try {{
    let payload;
    if (section === 'autorole') {{
      payload = {{
        section: 'autorole',
        human_role_id: document.getElementById('ob-human-role').value || null,
        bot_role_id: document.getElementById('ob-bot-role').value || null,
        default_prefix: document.getElementById('ob-prefix').value,
      }};
    }} else {{
      payload = {{
        section: 'greet',
        enabled: document.getElementById('ob-greet-enabled').checked,
        template: parseInt(document.getElementById('ob-greet-tmpl').value, 10),
        channel_ids: [...document.querySelectorAll('.gr-ch-cb:checked')].map(c => c.value).slice(0,3),
        message: document.getElementById('ob-greet-msg').value,
        banner_url: document.getElementById('ob-greet-banner').value,
        bye_channel_id: document.getElementById('ob-bye-ch').value || null,
      }};
    }}
    await api(`/api/guild/${{CURRENT_GID}}/onboarding`, {{ method:'POST', body: JSON.stringify(payload) }});
    toast('Saved successfully!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function testGreet() {{
  try {{
    const res = await api(`/api/guild/${{CURRENT_GID}}/greet/test`, {{ method:'POST', body: '{{}}' }});
    toast(`Sent welcome preview to ${{res.sent_channels}} channel(s)!`);
  }} catch (e) {{ toast(e.message, true); }}
}}

async function saveLeveling() {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/leveling`, {{
      method:'POST',
      body: JSON.stringify({{
        action: 'save',
        enabled: document.getElementById('lvl-enabled').checked,
        channel_id: document.getElementById('lvl-ch').value || null,
      }})
    }});
    toast('Leveling settings saved!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function resetXP(uid) {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/leveling`, {{ method:'POST', body: JSON.stringify({{action:'reset_user', user_id: uid}}) }});
    toast('Member XP reset!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function saveBirthdays() {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/birthdays`, {{
      method:'POST',
      body: JSON.stringify({{
        action:'save',
        enabled: document.getElementById('bd-enabled').checked,
        channel_id: document.getElementById('bd-ann-ch').value || null,
        input_channel_id: document.getElementById('bd-panel-ch').value || null,
      }})
    }});
    toast('Birthday settings saved!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function postBirthdayPanel() {{
  try {{
    const chId = document.getElementById('bd-panel-ch').value;
    await api(`/api/guild/${{CURRENT_GID}}/birthdays`, {{ method:'POST', body: JSON.stringify({{action:'post_panel', channel_id: chId}}) }});
    toast('Birthday registration button panel posted in Discord!');
  }} catch (e) {{ toast(e.message, true); }}
}}

async function removeBirthday(uid) {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/birthdays`, {{ method:'POST', body: JSON.stringify({{action:'remove_user', user_id: uid}}) }});
    toast('Birthday entry removed!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function connectVC() {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/voice_bump`, {{
      method:'POST',
      body: JSON.stringify({{
        section:'voice', action:'connect',
        channel_id: document.getElementById('vc-ch').value,
        stay_enabled: document.getElementById('vc-stay-enabled').checked,
      }})
    }});
    toast('Bot connected to voice channel!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function disconnectVC() {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/voice_bump`, {{ method:'POST', body: JSON.stringify({{section:'voice', action:'disconnect'}}) }});
    toast('Bot disconnected from voice!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function toggleFollow(val) {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/voice_bump`, {{ method:'POST', body: JSON.stringify({{section:'voice', action:'toggle_follow', enabled:val}}) }});
    toast(`Follow Mode ${{val ? 'Enabled' : 'Disabled'}}!`);
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function saveBump() {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/voice_bump`, {{
      method:'POST',
      body: JSON.stringify({{
        section:'bump',
        enabled: document.getElementById('bump-enabled').checked,
        channel_id: document.getElementById('bump-ch').value || null,
        interval_minutes: parseInt(document.getElementById('bump-interval').value || '120', 10),
        bump_text: document.getElementById('bump-text').value,
        ping_role_id: document.getElementById('bump-role').value || null,
      }})
    }});
    toast('Bump scheduler updated!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

function renderChecklists() {{
  const el = document.getElementById('cl-list');
  const lists = G.modules.checklists;
  if (!lists.length) {{ el.innerHTML = '<div style="color:var(--muted);font-size:.86rem">No active checklists. Create one on the left or run /checklist in Discord!</div>'; return; }}
  el.innerHTML = lists.map(cl => `
    <div style="padding:12px;background:var(--card2);border:1px solid var(--border);border-radius:12px;margin-bottom:10px">
      <div class="row" style="justify-content:space-between;margin-bottom:8px">
        <strong>📋 ${{esc(cl.title)}} <span style="color:var(--muted);font-weight:500">${{esc(cl.channel_name)}}</span></strong>
        <div class="row" style="gap:6px">
          ${{cl.jump_url ? `<a class="btn btn-secondary btn-sm" href="${{cl.jump_url}}" target="_blank">🔗 Jump</a>` : ''}}
          <button class="btn btn-danger btn-sm" onclick="clAct('${{cl.message_id}}','delete')">Delete</button>
        </div>
      </div>
      ${{cl.tasks.map((t, idx) => `
        <label class="ch-check" style="margin-bottom:4px">
          <input type="checkbox" ${{t.done?'checked':''}} onchange="clAct('${{cl.message_id}}','toggle',${{idx}})" />
          <span style="${{t.done?'text-decoration:line-through;color:var(--muted)':''}}">${{esc(t.text)}}</span>
        </label>
      `).join('')}}
    </div>
  `).join('');
}}

async function createChecklist() {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/checklists`, {{
      method:'POST',
      body: JSON.stringify({{
        channel_id: document.getElementById('cl-ch').value,
        title: document.getElementById('cl-title').value,
        tasks: document.getElementById('cl-tasks').value,
        shared: document.getElementById('cl-shared').checked,
      }})
    }});
    toast('Checklist sent to Discord!');
    document.getElementById('cl-tasks').value = '';
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function clAct(msgId, action, idx=0) {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/checklists/${{msgId}}`, {{ method:'POST', body: JSON.stringify({{action, index: idx}}) }});
    toast('Checklist synced with Discord!');
    await loadGuild();
  }} catch (e) {{ toast(e.message, true); }}
}}

async function sendEmbed() {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/embed`, {{
      method:'POST',
      body: JSON.stringify({{
        channel_id: document.getElementById('em-ch').value,
        content: document.getElementById('em-content').value,
        title: document.getElementById('em-title').value,
        color: document.getElementById('em-color').value,
        description: document.getElementById('em-desc').value,
        image_url: document.getElementById('em-img').value,
        footer: document.getElementById('em-footer').value,
      }})
    }});
    toast('Custom embed sent to Discord!');
  }} catch (e) {{ toast(e.message, true); }}
}}

async function loadBans() {{
  const el = document.getElementById('bans-list');
  el.textContent = 'Loading bans...';
  try {{
    const res = await api(`/api/guild/${{CURRENT_GID}}/bans`);
    if (!res.bans.length) {{ el.innerHTML = '<div style="color:var(--muted)">No banned users in this server.</div>'; return; }}
    el.innerHTML = res.bans.map(b => `
      <div class="toggle-row">
        <div class="row" style="gap:10px">
          <img src="${{b.avatar}}" width="28" height="28" style="border-radius:50%" />
          <div><strong>${{esc(b.name)}}</strong><div style="font-size:.78rem;color:var(--muted)">${{esc(b.reason)}}</div></div>
        </div>
        <button class="btn btn-secondary btn-sm" onclick="unbanUser('${{b.id}}')">🔓 Unban</button>
      </div>
    `).join('');
  }} catch (e) {{ el.innerHTML = `<div style="color:#fca5a5">${{esc(e.message)}}</div>`; }}
}}

async function unbanUser(uid) {{
  try {{
    await api(`/api/guild/${{CURRENT_GID}}/unban`, {{ method:'POST', body: JSON.stringify({{user_id: uid}}) }});
    toast('Member unbanned!');
    await loadBans();
  }} catch (e) {{ toast(e.message, true); }}
}}

init();
</script>
</body>
</html>"""
