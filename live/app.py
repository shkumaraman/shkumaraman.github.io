import asyncio
import hashlib
import hmac
import html
import http.client
import ipaddress
import json
import logging
import re
import socket
import time
from collections import OrderedDict, deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPHandler, HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse

logger = logging.getLogger("watchparty")

ALLOWED_ORIGINS = []

PLATFORM_DOMAINS = {
    "youtube": ("youtube.com", "youtu.be"),
    "dailymotion": ("dailymotion.com", "dai.ly"),
    "vimeo": ("vimeo.com",),
    "twitch": ("twitch.tv",),
    "kick": ("kick.com",),
    "archive": ("archive.org",),
    "drive": ("drive.google.com",),
    "spotify": ("spotify.com",),
    "instagram": ("instagram.com", "instagr.am"),
    "custom": (),
}
IFRAME_SKIP_DOMAINS = (
    "googletagmanager.com",
    "google-analytics.com",
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "facebook.com",
    "connect.facebook.net",
    "recaptcha.net",
    "hcaptcha.com",
    "challenges.cloudflare.com",
    "stripe.com",
    "accounts.google.com",
    "platform.twitter.com",
)
EMOJIS = {"😂", "❤️", "👏", "🔥", "😮", "😡", "😢"}
RTC_TYPES = {"hello", "offer", "answer", "ice", "bye", "sync", "syncreq", "change_media"}

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
PEER_RE = re.compile(r"^[A-Za-z0-9_-]{6,80}$")
CTRL_RE = re.compile(r"[\x00-\x1f\x7f\u200b\u200e\u200f\u2028-\u202e\u2066-\u2069\ufeff]")
BAD_URL_RE = re.compile(r"[\s\x00-\x1f\x7f]")

META_VIDEO_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\'](?:og:video(?::url|:secure_url)?|twitter:player)["\'][^>]+content=["\']([^"\']+)["\']',
    re.I,
)
META_VIDEO_REV_RE = re.compile(
    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\'](?:og:video(?::url|:secure_url)?|twitter:player)["\']',
    re.I,
)
IFRAME_SRC_RE = re.compile(r'<iframe[^>]+src=["\']([^"\']+)["\']', re.I)
DIRECT_MEDIA_RE = re.compile(r'["\'](https?://[^"\'\s<>]+\.(?:mp4|m3u8|webm)(?:\?[^"\'\s<>]*)?)["\']', re.I)

MAX_ROOMS = 300
MAX_ROOMS_PER_OWNER = 3
MAX_MEMBERS = 50
MAX_PEERS = 50000
MAX_MSG = 65536
EMPTY_TTL = 120
IDLE_TIMEOUT = 90
HELLO_TIMEOUT = 10
SEND_TIMEOUT = 5
MAX_CODE_FAILS = 8
MAX_ROOM_CODE_FAILS = 20
RATE_WINDOW = 5
RATE_LIMIT = 100
RTC_RATE_LIMIT = 500


@dataclass
class Member:
    name: str
    host: bool
    voice: bool = False
    muted: bool = False


@dataclass
class Room:
    id: str
    title: str
    platform: str
    site: str
    url: str
    privacy: str
    code: str
    host: str
    owner: str
    created_at: int
    members: dict = field(default_factory=dict)
    kicked: set = field(default_factory=set)
    empty_since: float = field(default_factory=time.time)


class Conn:
    __slots__ = ("ws", "peer_id", "room_id", "times", "rtc_times", "last_chat")

    def __init__(self, ws, peer_id):
        self.ws = ws
        self.peer_id = peer_id
        self.room_id = None
        self.times = deque()
        self.rtc_times = deque()
        self.last_chat = 0.0

    def allow(self, is_rtc):
        now = time.monotonic()
        bucket = self.rtc_times if is_rtc else self.times
        limit = RTC_RATE_LIMIT if is_rtc else RATE_LIMIT
        while bucket and now - bucket[0] > RATE_WINDOW:
            bucket.popleft()
        bucket.append(now)
        return len(bucket) <= limit


rooms = {}
conns = {}
secrets = OrderedDict()
code_fails = {}
room_fails = {}


def clean(value, limit):
    if not isinstance(value, str):
        return ""
    return CTRL_RE.sub("", value).strip()[:limit]


def valid_url(value, platform):
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 2000 or BAD_URL_RE.search(value):
        return None
    try:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not host:
        return None
    domains = PLATFORM_DOMAINS.get(platform, ())
    if domains and not any(host == d or host.endswith("." + d) for d in domains):
        return None
    return value


def view(room, full=False):
    data = {
        "id": room.id,
        "title": room.title,
        "platform": room.platform,
        "site": room.site,
        "privacy": room.privacy,
        "host": room.host,
        "owner": room.owner,
        "createdAt": room.created_at,
        "memberCount": len(room.members),
    }
    if full or room.privacy == "public":
        data["url"] = room.url
    return data


def rooms_payload():
    ordered = sorted(rooms.values(), key=lambda r: r.created_at, reverse=True)
    return {"type": "rooms", "rooms": [view(r) for r in ordered]}


def peers_payload(room):
    return {
        "type": "peers",
        "room_id": room.id,
        "peers": [
            {"id": pid, "name": m.name, "host": m.host, "voice": m.voice, "muted": m.muted}
            for pid, m in room.members.items()
        ],
    }


def dumps(obj):
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)


async def send_raw(ws, text):
    try:
        await asyncio.wait_for(ws.send_text(text), SEND_TIMEOUT)
    except Exception:
        try:
            await ws.close(code=1001)
        except Exception:
            pass


async def send(ws, obj):
    await send_raw(ws, dumps(obj))


async def push(peer_id, obj):
    conn = conns.get(peer_id)
    if conn:
        await send(conn.ws, obj)


async def to_room(room, obj, skip=None):
    text = dumps(obj)
    targets = [conns[pid] for pid in list(room.members) if pid != skip and pid in conns]
    if targets:
        await asyncio.gather(*(send_raw(c.ws, text) for c in targets))


async def to_lobby(obj):
    text = dumps(obj)
    targets = [c for c in conns.values() if c.room_id is None]
    if targets:
        await asyncio.gather(*(send_raw(c.ws, text) for c in targets))


def member_room(conn, m):
    if not conn.room_id:
        return None
    room = rooms.get(conn.room_id)
    if not room or conn.peer_id not in room.members:
        return None
    if str(m.get("room_id", "")) != room.id:
        return None
    return room


async def remove_member(peer_id, room_id, send_list=True):
    room = rooms.get(room_id)
    conn = conns.get(peer_id)
    if conn and conn.room_id == room_id:
        conn.room_id = None
        if send_list:
            await send(conn.ws, rooms_payload())
    if not room or peer_id not in room.members:
        return
    del room.members[peer_id]
    if room.members:
        await to_room(room, peers_payload(room))
    else:
        room.empty_since = time.time()
    await to_lobby({"type": "room_count", "room_id": room.id, "count": len(room.members)})


async def join_error(conn, room_id, reason):
    await send(conn.ws, {"type": "join_error", "room_id": room_id, "reason": reason})


def fails_ok(peer_id):
    now = time.time()
    recent = [t for t in code_fails.get(peer_id, []) if now - t < 60]
    code_fails[peer_id] = recent
    return len(recent) < MAX_CODE_FAILS


def room_fails_ok(room_id):
    now = time.time()
    recent = [t for t in room_fails.get(room_id, []) if now - t < 60]
    room_fails[room_id] = recent
    return len(recent) < MAX_ROOM_CODE_FAILS


async def handle_hello(ws, m):
    peer_id = m.get("peer_id")
    secret = m.get("secret")
    if not (isinstance(peer_id, str) and PEER_RE.match(peer_id) and isinstance(secret, str) and 16 <= len(secret) <= 200):
        await ws.close(code=1008)
        return None
    digest = hashlib.sha256(secret.encode()).hexdigest()
    known = secrets.get(peer_id)
    if known is None:
        while len(secrets) >= MAX_PEERS:
            evicted = False
            for old_pid in list(secrets):
                if old_pid not in conns:
                    del secrets[old_pid]
                    evicted = True
                    break
            if not evicted:
                await ws.close(code=1008)
                return None
        secrets[peer_id] = digest
    elif not hmac.compare_digest(known, digest):
        await send(ws, {"type": "error", "reason": "bad_secret"})
        await ws.close(code=1008)
        return None
    else:
        secrets.move_to_end(peer_id)
    conn = Conn(ws, peer_id)
    old = conns.get(peer_id)
    conns[peer_id] = conn
    if old and old.ws is not ws:
        if old.room_id:
            await remove_member(peer_id, old.room_id, send_list=False)
        try:
            await old.ws.close(code=1000)
        except Exception:
            pass
    await send(ws, rooms_payload())
    return conn


async def on_create(conn, m):
    data = m.get("room")
    if not isinstance(data, dict):
        return
    room_id = str(data.get("id", ""))
    if not ID_RE.match(room_id) or room_id in rooms:
        await send(conn.ws, {"type": "create_error", "room_id": room_id, "reason": "invalid_id"})
        return
    title = clean(data.get("title"), 80)
    platform = data.get("platform")
    privacy = data.get("privacy")
    if not title or platform not in PLATFORM_DOMAINS or privacy not in ("public", "private"):
        await send(conn.ws, {"type": "create_error", "room_id": room_id, "reason": "invalid_room"})
        return
    url = valid_url(data.get("url"), platform)
    if not url:
        await send(conn.ws, {"type": "create_error", "room_id": room_id, "reason": "invalid_url"})
        return
    code = clean(data.get("code"), 20) if privacy == "private" else ""
    if privacy == "private" and not code:
        await send(conn.ws, {"type": "create_error", "room_id": room_id, "reason": "code_required"})
        return
    owned = sum(1 for r in rooms.values() if r.owner == conn.peer_id)
    if len(rooms) >= MAX_ROOMS or owned >= MAX_ROOMS_PER_OWNER:
        await send(conn.ws, {"type": "create_error", "room_id": room_id, "reason": "limit"})
        return
    site = (clean(data.get("site"), 30) or "Custom") if platform == "custom" else ""
    rooms[room_id] = Room(
        id=room_id,
        title=title,
        platform=platform,
        site=site,
        url=url,
        privacy=privacy,
        code=code,
        host=clean(data.get("host"), 24) or "Host",
        owner=conn.peer_id,
        created_at=int(time.time() * 1000),
    )
    await to_lobby(rooms_payload())


async def on_update(conn, m):
    room = member_room(conn, m)
    if not room or conn.peer_id != room.owner:
        return
    platform = m.get("platform")
    if platform not in PLATFORM_DOMAINS:
        return
    url = valid_url(m.get("url"), platform)
    if not url:
        return
    room.url = url
    room.platform = platform
    await to_room(room, {"type": "room_updated", "room": view(room, True)})
    await to_lobby(rooms_payload())


async def on_join(conn, m):
    room_id = str(m.get("room_id", ""))
    room = rooms.get(room_id)
    if not room:
        await join_error(conn, room_id, "not_found")
        return
    peer_id = conn.peer_id
    if peer_id in room.kicked:
        await join_error(conn, room_id, "kicked")
        return
    is_owner = peer_id == room.owner
    if room.privacy == "private" and not is_owner:
        if not fails_ok(peer_id) or not room_fails_ok(room_id):
            await join_error(conn, room_id, "too_many_attempts")
            return
        code = clean(m.get("code"), 50)
        if not hmac.compare_digest(code.encode(), room.code.encode()):
            now = time.time()
            code_fails.setdefault(peer_id, []).append(now)
            room_fails.setdefault(room_id, []).append(now)
            await join_error(conn, room_id, "wrong_code")
            return
    if peer_id not in room.members and len(room.members) >= MAX_MEMBERS:
        await join_error(conn, room_id, "full")
        return
    if conn.room_id and conn.room_id != room_id:
        await remove_member(peer_id, conn.room_id, send_list=False)
    prev = room.members.get(peer_id)
    room.members[peer_id] = Member(
        name=clean(m.get("name"), 24) or "Guest",
        host=is_owner,
        voice=prev.voice if prev else False,
        muted=prev.muted if prev else False,
    )
    conn.room_id = room_id
    await send(conn.ws, {"type": "joined", "room": view(room, True)})
    await to_room(room, peers_payload(room))
    await to_lobby({"type": "room_count", "room_id": room.id, "count": len(room.members)})


async def on_leave(conn, m):
    room = member_room(conn, m)
    if room:
        await remove_member(conn.peer_id, room.id)


async def on_delete(conn, m):
    room = rooms.get(str(m.get("room_id", "")))
    if not room or room.owner != conn.peer_id:
        return
    del rooms[room.id]
    room_fails.pop(room.id, None)
    members = list(room.members)
    await to_room(room, {"type": "room_deleted", "room_id": room.id})
    for pid in members:
        c = conns.get(pid)
        if c and c.room_id == room.id:
            c.room_id = None
    await to_lobby(rooms_payload())


async def on_kick(conn, m):
    room = member_room(conn, m)
    if not room or room.owner != conn.peer_id:
        return
    target = str(m.get("target_id", ""))
    if target == room.owner or target not in room.members:
        return
    room.kicked.add(target)
    await push(target, {"type": "kicked", "room_id": room.id})
    await remove_member(target, room.id)


async def on_chat(conn, m):
    room = member_room(conn, m)
    if not room:
        return
    now = time.monotonic()
    if now - conn.last_chat < 0.4:
        return
    conn.last_chat = now
    text = clean(m.get("text"), 300)
    if not text:
        return
    member = room.members[conn.peer_id]
    await to_room(room, {"type": "chat", "room_id": room.id, "from": conn.peer_id, "name": member.name, "text": text}, skip=conn.peer_id)


async def on_react(conn, m):
    room = member_room(conn, m)
    emoji = m.get("e")
    if not room or emoji not in EMOJIS:
        return
    await to_room(room, {"type": "react", "room_id": room.id, "from": conn.peer_id, "e": emoji}, skip=conn.peer_id)


async def on_presence(conn, m):
    room = member_room(conn, m)
    if not room:
        return
    member = room.members[conn.peer_id]
    if "voice" in m:
        member.voice = bool(m["voice"])
    if "muted" in m:
        member.muted = bool(m["muted"])
    await to_room(room, peers_payload(room))


async def on_rtc(conn, m):
    room = member_room(conn, m)
    data = m.get("data")
    if not room or not isinstance(data, dict) or data.get("t") not in RTC_TYPES:
        return
    if data["t"] in ("sync", "change_media") and conn.peer_id != room.owner:
        return
    payload = {"type": "rtc", "room_id": room.id, "from": conn.peer_id, "data": data}
    target = m.get("to")
    if target == "*":
        await to_room(room, payload, skip=conn.peer_id)
    elif isinstance(target, str) and target != conn.peer_id and target in room.members:
        await push(target, payload)


async def on_ping(conn, m):
    return


ACTIONS = {
    "create": on_create,
    "update_room": on_update,
    "join_room": on_join,
    "leave_room": on_leave,
    "delete_room": on_delete,
    "kick_member": on_kick,
    "chat": on_chat,
    "react": on_react,
    "presence": on_presence,
    "rtc": on_rtc,
    "ping": on_ping,
}


async def cleanup(conn):
    if conns.get(conn.peer_id) is not conn:
        return
    del conns[conn.peer_id]
    if conn.room_id:
        await remove_member(conn.peer_id, conn.room_id, send_list=False)


async def janitor():
    while True:
        await asyncio.sleep(15)
        try:
            now = time.time()
            dead = [r.id for r in rooms.values() if not r.members and now - r.empty_since > EMPTY_TTL]
            for room_id in dead:
                rooms.pop(room_id, None)
            for pid in list(code_fails):
                code_fails[pid] = [t for t in code_fails[pid] if now - t < 60]
                if not code_fails[pid]:
                    del code_fails[pid]
            for rid in list(room_fails):
                if rid not in rooms:
                    del room_fails[rid]
                    continue
                room_fails[rid] = [t for t in room_fails[rid] if now - t < 60]
                if not room_fails[rid]:
                    del room_fails[rid]
            if dead:
                await to_lobby(rooms_payload())
        except Exception:
            logger.exception("janitor error")


@asynccontextmanager
async def lifespan(app):
    task = asyncio.create_task(janitor())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS or ["*"],
    allow_methods=["GET", "HEAD", "OPTIONS"],
    allow_headers=["*"],
)


@app.api_route("/", methods=["GET", "HEAD"])
@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return PlainTextResponse("ok")


def resolve_public_ip(u):
    try:
        p = urlparse(u)
        if p.scheme not in ("http", "https") or p.port not in (None, 80, 443):
            return None
        host = (p.hostname or "").lower()
        if not host:
            return None
        infos = socket.getaddrinfo(host, None)
    except (ValueError, socket.gaierror, UnicodeError):
        return None
    if not infos:
        return None
    chosen = None
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
        except ValueError:
            return None
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped:
            ip = mapped
        if not ip.is_global:
            return None
        if chosen is None:
            chosen = str(ip)
    return chosen


class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, port=None, pinned_ip=None, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, pinned_ip=None, **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._pinned_ip = pinned_ip

    def connect(self):
        sock = socket.create_connection((self._pinned_ip, self.port), self.timeout, self.source_address)
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class PinnedHTTPHandler(HTTPHandler):
    def __init__(self, pinned):
        super().__init__()
        self._pinned = pinned

    def http_open(self, req):
        return self.do_open(
            lambda host, **kw: PinnedHTTPConnection(host, pinned_ip=self._pinned[host.split(":")[0].lower()], **kw),
            req,
        )


class PinnedHTTPSHandler(HTTPSHandler):
    def __init__(self, pinned):
        super().__init__()
        self._pinned = pinned

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: PinnedHTTPSConnection(host, pinned_ip=self._pinned[host.split(":")[0].lower()], **kw),
            req,
        )


class SafeRedirect(HTTPRedirectHandler):
    def __init__(self, pinned):
        super().__init__()
        self._pinned = pinned

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not valid_url(newurl, "custom"):
            raise HTTPError(newurl, code, "blocked redirect", headers, fp)
        ip = resolve_public_ip(newurl)
        if not ip:
            raise HTTPError(newurl, code, "blocked redirect", headers, fp)
        host = (urlparse(newurl).hostname or "").lower()
        self._pinned[host] = ip
        return super().redirect_request(req, fp, code, msg, headers, newurl)


extract_sem = asyncio.Semaphore(4)


def _is_skipped_iframe(u):
    host = (urlparse(u).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in IFRAME_SKIP_DOMAINS)


def _extract_embed_or_stream(target: str):
    ip = resolve_public_ip(target)
    if not ip:
        return None
    host = (urlparse(target).hostname or "").lower()
    pinned = {host: ip}
    opener = build_opener(PinnedHTTPHandler(pinned), PinnedHTTPSHandler(pinned), SafeRedirect(pinned))
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    req = Request(target, headers={"User-Agent": ua, "Accept": "text/html,application/xhtml+xml,*/*"})
    with opener.open(req, timeout=12) as res:
        base_url = res.geturl()
        ctype = (res.headers.get("Content-Type") or "").lower()
        if ctype.startswith(("video/", "audio/")) or "mpegurl" in ctype:
            return {"url": base_url, "kind": "direct"}
        raw = res.read(400000).decode("utf-8", errors="ignore")

    for pattern in (DIRECT_MEDIA_RE, META_VIDEO_RE, META_VIDEO_REV_RE, IFRAME_SRC_RE):
        for match in pattern.findall(raw):
            candidate = html.unescape(match).strip()
            if not candidate or candidate.startswith(("javascript:", "data:", "about:")):
                continue
            resolved = urljoin(base_url, candidate)
            if not resolved.startswith("https://") or resolved == base_url:
                continue
            if pattern is IFRAME_SRC_RE and _is_skipped_iframe(resolved):
                continue
            return {"url": resolved, "kind": "extracted"}
    return None


@app.get("/extract")
async def extract_media(url: str = Query(..., max_length=2000)):
    target = valid_url(url, "custom")
    if not target:
        raise HTTPException(status_code=400, detail="invalid_url")
    try:
        async with extract_sem:
            found = await asyncio.wait_for(asyncio.to_thread(_extract_embed_or_stream, target), 15)
    except Exception:
        return {"url": target, "kind": "fallback"}
    return found or {"url": target, "kind": "fallback"}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if ALLOWED_ORIGINS:
        origin = (ws.headers.get("origin") or "").rstrip("/")
        if origin not in ALLOWED_ORIGINS:
            await ws.close(code=1008)
            return
    await ws.accept()
    conn = None
    try:
        while True:
            timeout = IDLE_TIMEOUT if conn else HELLO_TIMEOUT
            raw = await asyncio.wait_for(ws.receive_text(), timeout=timeout)
            if len(raw) > MAX_MSG:
                await ws.close(code=1009)
                break
            try:
                m = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            action = m.get("action")
            if conn is None:
                if action != "hello":
                    continue
                conn = await handle_hello(ws, m)
                if conn is None:
                    break
                continue
            if not conn.allow(action == "rtc"):
                await ws.close(code=1008)
                break
            handler = ACTIONS.get(action)
            if handler:
                await handler(conn, m)
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    except Exception:
        logger.exception("ws handler error")
    finally:
        if conn:
            await cleanup(conn)
