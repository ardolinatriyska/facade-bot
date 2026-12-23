"""Official Suno MCP transport. No cookies, web automation or unofficial gateways."""
import asyncio
import json
import os
import time
import webbrowser
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import requests

SERVER = "https://api.suno.com/mcp"
ISSUER = "https://studio-api-prod.suno.com/api/v2/external/oauth"
REQUIRED = {
    "account-usage": set(),
    "audio-create": {"title", "lyrics", "style", "idempotency_key"},
    "audio-retrieve": {"id"},
    "audio-download": {"id", "format"},
}


class MusicError(Exception):
    """Only operator-safe messages: no API responses, credentials or signed URLs."""


def save_json(path, data):
    temp = path.with_suffix(".tmp")
    with open(temp, "w", encoding="utf-8", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    temp.replace(path)


class LoginStore:
    def __init__(self, directory):
        self.file = directory / "suno-login.json"
        self.data = json.loads(self.file.read_text()) if self.file.exists() else {}

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull
        if self.data.get("client"):
            return OAuthClientInformationFull.model_validate(self.data["client"])

    async def set_client_info(self, info):
        self.data = {"client": info.model_dump(mode="json", exclude_none=True)}
        save_json(self.file, self.data)

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken
        if self.data.get("token"):
            return OAuthToken.model_validate(self.data["token"])

    async def set_tokens(self, tokens):
        self.data.update(token=tokens.model_dump(mode="json", exclude_none=True),
                         expires=time.time() + (tokens.expires_in or 3600))
        save_json(self.file, self.data)

    async def bearer(self):
        from mcp.shared.auth import OAuthToken
        if os.getenv("SUNO_MCP_TOKEN"):
            return os.environ["SUNO_MCP_TOKEN"]
        token = await self.get_tokens()
        client = await self.get_client_info()
        if not client or not token:
            raise MusicError("Suno не підключено. Спочатку виконайте login.")
        if self.data["expires"] < time.time() + 900:
            if not token.refresh_token:
                raise MusicError("Повторіть вхід у Suno.")
            response = requests.post(ISSUER + "/token/", data={
                "grant_type": "refresh_token", "client_id": client.client_id,
                "refresh_token": token.refresh_token, "resource": SERVER,
            }, timeout=25, allow_redirects=False)
            if response.status_code != 200:
                raise MusicError("Не вдалося оновити доступ Suno. Повторіть вхід.")
            data = response.json()
            data.setdefault("refresh_token", token.refresh_token)
            token = OAuthToken.model_validate(data)
            await self.set_tokens(token)
        return token.access_token


@asynccontextmanager
async def login_provider(store):
    from mcp.client.auth import OAuthClientProvider
    from mcp.shared.auth import OAuthClientMetadata

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path != "/callback":
                return self.send_error(404)
            args = parse_qs(url.query)
            self.server.result = (args.get("code", [""])[0], args.get("state", [None])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write("Поверніться до Рахуй для перевірки входу.".encode())

    async def redirect(url):
        if not url.startswith(ISSUER + "/authorize/") or not webbrowser.open(url):
            raise MusicError("Не вдалося відкрити вхід через Suno.")

    async def receive():
        until = time.monotonic() + 240
        while not server.result and time.monotonic() < until:
            await asyncio.to_thread(server.handle_request)
        if not server.result or not server.result[0]:
            raise MusicError("Вхід у Suno не підтверджено.")
        return server.result

    with HTTPServer(("127.0.0.1", 0), Callback) as server:
        server.result = None
        server.timeout = 1
        meta = OAuthClientMetadata(
            client_name="RAHUY Weekly Music", token_endpoint_auth_method="none",
            redirect_uris=[f"http://127.0.0.1:{server.server_port}/callback"],
            scope="api:v0 credits:spend download library:read library:write offline_access",
        )
        yield OAuthClientProvider(SERVER, meta, store, redirect, receive)


@asynccontextmanager
async def connect(directory, *, login=False):
    from contextlib import AsyncExitStack
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with AsyncExitStack() as stack:
        store = LoginStore(directory)
        if login:
            # Dynamic loopback port: register a fresh redirect only on explicit login.
            store.data = {}
            options = {"auth": await stack.enter_async_context(login_provider(store))}
        else:
            options = {"headers": {"Authorization": "Bearer " + await store.bearer()}}
        client = await stack.enter_async_context(httpx.AsyncClient(**options, timeout=300 if login else 90))
        read, write, _ = await stack.enter_async_context(streamable_http_client(SERVER, http_client=client))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        tools, cursor = {}, None
        while True:
            page = await session.list_tools(cursor=cursor)
            tools.update({tool.name: tool.inputSchema for tool in page.tools})
            cursor = page.nextCursor
            if not cursor:
                break
        for name, fields in REQUIRED.items():
            if name not in tools or not fields.issubset(tools[name].get("properties", {})):
                raise MusicError("В акаунті немає очікуваного інструмента Suno: " + name)
        yield session


async def call(session, name, **fields):
    result = await session.call_tool(name, arguments=fields)
    if result.isError:
        raise MusicError(f"Suno не виконав {name}. Перевірте доступ і кредити.")
    if isinstance(result.structuredContent, dict) and result.structuredContent:
        return result.structuredContent
    for item in result.content:
        if item.type == "text":
            try:
                value = json.loads(item.text)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise MusicError("Незнайома відповідь Suno: " + name)


async def preflight(session, *, required_downloads=0, require_generation=True):
    """Check access; a low export balance only changes the delivery format."""
    usage = await call(session, "account-usage")
    if "audio.download" not in usage.get("features", []):
        raise MusicError("Suno не підтвердив дозвіл на експорт музики.")
    account = usage.get("suno_account") or {}
    if require_generation and account.get("credits_remaining", 0) <= 0:
        raise MusicError("Suno не підтвердив наявність кредитів на генерацію.")
    remaining = account.get("download_credits_remaining")
    if required_downloads and (type(remaining) is not int or remaining < 0):
        raise MusicError("Suno не підтвердив залишок завантажень.")
    return not required_downloads or remaining >= required_downloads


def song_link(job):
    # Only permanent song pages, never a signed audio-download URL.
    clip = job.get("selected")
    try:
        if not isinstance(clip, str) or clip not in job.get("clips", []) or str(UUID(clip)) != clip:
            raise ValueError
    except ValueError:
        raise MusicError("Непідтверджений ідентифікатор треку Suno.") from None
    return "https://suno.com/song/" + clip


async def render(session, job, save, *, confirm_download=False, links_only=False, required_downloads=0):
    """Persist a completed selection. Return None instead of a paid export for links."""
    # Keep the request identical after interruption. Never issue a new pair on timeout.
    if not job.get("clips"):
        if not job.get("submitted"):
            job["submitted"] = time.time()
            save()
        if time.time() - job["submitted"] >= 23 * 3600:
            raise MusicError("Невідомий стан генерації. Перевірте бібліотеку Suno перед повтором.")
        result = await call(session, "audio-create", **job["request"])
        ids = result.get("clip_ids") or [result.get("id")]
        if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
            raise MusicError("Suno не підтвердив створення треку.")
        job["clips"] = ids
        save()
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        if not job.get("selected"):
            pending = False
            for clip in job["clips"]:
                track = await call(session, "audio-retrieve", id=clip)
                if track.get("status") == "complete":
                    job["selected"] = clip
                    save()
                    break
                if track.get("status") not in {"error", "failed", "cancelled"}:
                    pending = True
            if not job.get("selected"):
                if not pending:
                    raise MusicError("Suno не створив жодного придатного варіанта.")
                await asyncio.sleep(10)
                continue
        if links_only:
            return None
        params = {"id": job["selected"], "format": "mp3"}
        download = await call(session, "audio-download", **params)
        if download.get("status") == "requires_credit":
            # The balance can change while Suno is rendering the two songs.
            remaining = download.get("credits_remaining")
            if required_downloads and type(remaining) is int and remaining < required_downloads:
                return None
            if not confirm_download:
                raise MusicError("Suno вимагає окремого кредиту для завантаження. Потрібне підтвердження.")
            if job.get("credit_requested"):
                raise MusicError("Експорт уже підтверджували. Повторне списання заблоковано.")
            # If the request times out, only poll the same song without spending again.
            job["credit_requested"] = job["selected"]
            save()
            download = await call(session, "audio-download", **params, confirm=True)
        if download.get("status") == "processing":
            await asyncio.sleep(5)
            continue
        if not download.get("url"):
            raise MusicError("Suno не повернув MP3.")
        return download["url"]
    raise MusicError("Suno ще генерує. Наступний запуск перевірить ті самі треки.")


def download_mp3(url, path):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    trusted = host == "suno-data-uploads.s3.amazonaws.com" or any(
        host == d or host.endswith("." + d) for d in ("suno.com", "suno.ai")
    )
    if (parsed.scheme != "https" or parsed.port not in (None, 443) or parsed.username is not None
            or not trusted):
        raise MusicError("Непідтверджена адреса завантаження Suno.")
    with requests.get(url, stream=True, timeout=(8, 60), allow_redirects=False) as response:
        if response.status_code != 200:
            raise MusicError("MP3 тимчасово недоступний.")
        temp = path.with_suffix(".part")
        try:
            with temp.open("wb") as audio:
                for chunk in response.iter_content(65536):
                    if audio.tell() + len(chunk) > 49_000_000:
                        raise MusicError("Трек завеликий для Telegram. Аудіо не обрізано.")
                    audio.write(chunk)
            with temp.open("rb") as audio:
                header = audio.read(3)
            if not (header == b"ID3" or (len(header) == 3 and header[0] == 255 and header[1] >= 224)):
                raise MusicError("Suno не повернув коректний MP3.")
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)
