"""The plugin's API, at /api/plugins/anilist-sync/api/ (each request is the logged-in account's):

- GET  state     the account's connection: {connected, expired, name, expires_at, wins, last_sync,
                 running, client_id, redirect}
- POST login     Connect pressed: {url, nonce}. The nonce is kept by the page (this tab) and by the server
                 for LOGIN_FOR seconds; the token is only taken with it, so a link with someone else's
                 token can't connect your account to their AniList.
- GET  callback  where AniList sends the browser back after Allow: a small page that hands the token (in
                 the address's #fragment, which never reaches a server) and the nonce to POST token
- POST token     {access_token, expires_in, nonce}: keep the login, then run a first Sync all
- POST sync      run Sync all now (in the background)
- PUT  wins      {wins: newest | anilist | mangavibe}
- POST disconnect
"""

import json
import secrets
import threading
import time
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import update

from app import users
from app.plugins import Context, manager
from app.plugins.sdk import N_, t
from app.plugins.web import plugin_ctx

from . import sync

try:  # Plugin API 69: a route's return annotation is a type, not a response model FastAPI checks answers against
    from app.plugins.sdk import Route
except ImportError:  # an older MangaVibe: FastAPI's own routes, which take `-> dict` as a response model
    from fastapi.routing import APIRoute as Route

PLUGIN_ID = "anilist-sync"
LOGIN_FOR = 600  # seconds a Connect stays open for its token
router = APIRouter(route_class=Route)
running: set[int] = set()  # accounts whose Sync all runs now
_lock = threading.Lock()  # guards `running` and `logins`
logins: dict[int, tuple[str, float]] = {}  # account -> (nonce, until): a Connect waiting for AniList's token


def redirect_url(request: Request) -> str:
    """The address to give AniList as the app's redirect URL: this API's callback, as the browser reaches the
    app (the app's base address, the same ctx.web_url() uses: right behind a proxy too)."""
    base = (manager.base_url or str(request.base_url)).rstrip("/")
    return f"{base}/api/plugins/{PLUGIN_ID}/api/callback"


@router.get("/state")
def state(request: Request, ctx: Context = Depends(plugin_ctx)) -> dict:
    row = sync.account(ctx.db, users.current_id())
    expired = row is not None and row.expires_at < time.time()
    return {
        "connected": row is not None and not expired,
        "expired": expired,
        "name": row.name if row else None,
        "expires_at": row.expires_at if row else None,
        "wins": row.wins if row else "newest",
        "last_sync": json.loads(row.last_sync) if row and row.last_sync else None,
        "running": users.current_id() in running,
        "client_id": bool((ctx.setting("client_id") or "").strip()),
        "redirect": redirect_url(request),
    }


@router.post("/login")
def login(ctx: Context = Depends(plugin_ctx)) -> dict:
    client_id = (ctx.setting("client_id") or "").strip()
    if not client_id:
        raise HTTPException(
            400, N_("Not set up yet: an admin needs to add an AniList Client ID in Settings → Plugins → AniList sync.")
        )
    nonce = secrets.token_urlsafe(24)
    with _lock:
        logins[users.current_id()] = (nonce, time.time() + LOGIN_FOR)
    query = urlencode({"client_id": client_id, "response_type": "token"})
    return {"url": f"{sync.AUTH}?{query}", "nonce": nonce}


CALLBACK = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>AniList</title><body style="font:16px system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem">
<p id=msg>%(wait)s</p><script>
(async () => {
  const msg = document.getElementById("msg");
  const q = new URLSearchParams(location.hash.slice(1));
  history.replaceState(null, "", location.pathname);  // the token doesn't stay in the address bar
  let nonce = null;
  try { nonce = sessionStorage.getItem("anilist-login"); sessionStorage.removeItem("anilist-login"); } catch {}
  if (!q.get("access_token") || !nonce) { msg.textContent = %(none)s; return; }
  const r = await fetch("%(post)s", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ access_token: q.get("access_token"), expires_in: +q.get("expires_in") || 0, nonce }) });
  if (r.ok) { location.replace("/#/settings/anilist"); return; }
  let detail = "";
  try { detail = (await r.json()).detail || ""; } catch {}
  msg.textContent = %(failed)s + (detail ? " (" + detail + ")" : "");
})();
</script></body>"""


@router.get("/callback", response_class=HTMLResponse)
def callback() -> HTMLResponse:
    return HTMLResponse(
        CALLBACK
        % {
            "wait": t("Connecting AniList…"),
            "post": f"/api/plugins/{PLUGIN_ID}/api/token",
            "none": json.dumps(t("AniList didn't send a login. Go back to MangaVibe and press Connect AniList again.")),
            "failed": json.dumps(t("The AniList login couldn't be kept")),
        }
    )


class Token(BaseModel):
    access_token: str
    expires_in: int = 0
    nonce: str = ""


def _sync_job(ctx: Context, user_id: int) -> None:
    """Sync all in a thread; its result is kept as JSON ({at, pulled, pushed, skipped, failed} or {at, error})
    and worded by the page in the reader's language. Saved before the page hears it's done."""
    try:
        try:
            result = {"at": time.time(), **sync.sync_all(ctx.db, user_id, ctx.log)}
        except sync.NotConnected as e:
            result = {"at": time.time(), "error": str(e)}
        except Exception as e:  # noqa: BLE001 - AniList down, a bad token: said on the page
            ctx.db.rollback()
            ctx.log.warning("AniList sync failed for account %s: %s", user_id, e)
            result = {"at": time.time(), "error": str(e)[:200]}
        ctx.db.execute(
            update(sync.accounts).where(sync.accounts.c.user_id == user_id).values(last_sync=json.dumps(result))
        )
        ctx.db.commit()
    finally:
        with _lock:
            running.discard(user_id)


def _start_sync(ctx: Context, user_id: int) -> None:
    with _lock:
        if user_id in running:
            return
        running.add(user_id)
    ctx.run_in_thread(_sync_job, user_id)


@router.post("/token")
def token(body: Token, ctx: Context = Depends(plugin_ctx)) -> dict:
    uid = users.current_id()
    with _lock:
        nonce, until = logins.get(uid, (None, 0))
        ok = (
            bool(body.nonce)
            and nonce is not None
            and until >= time.time()
            and secrets.compare_digest(body.nonce, nonce)
        )
        if ok:
            logins.pop(uid, None)
    if not ok:  # not from a Connect pressed in this account (and tab) in the last minutes
        raise HTTPException(
            400, N_("AniList didn't send a login. Go back to MangaVibe and press Connect AniList again.")
        )
    try:
        who = sync.connect(ctx.db, uid, body.access_token.strip(), body.expires_in)
    except Exception as e:  # AniList said no (a wrong or old token) or is down
        ctx.db.rollback()
        raise HTTPException(400, N_("AniList didn't accept the login")) from e
    ctx.db.commit()
    _start_sync(ctx, uid)  # the first Sync all: what's on AniList and what's here, in line
    return {"name": who.get("name")}


@router.post("/sync")
def run_sync(ctx: Context = Depends(plugin_ctx)) -> dict:
    uid = users.current_id()
    if sync.account(ctx.db, uid) is None:
        raise HTTPException(400, N_("Connect AniList first"))
    _start_sync(ctx, uid)
    return {"running": True}


class Wins(BaseModel):
    wins: str


@router.put("/wins")
def set_wins(body: Wins, ctx: Context = Depends(plugin_ctx)) -> dict:
    if body.wins not in sync.WINS:
        raise HTTPException(400, N_("Unknown choice"))
    ctx.db.execute(update(sync.accounts).where(sync.accounts.c.user_id == users.current_id()).values(wins=body.wins))
    ctx.db.commit()
    return {"wins": body.wins}


@router.post("/disconnect")
def disconnect(ctx: Context = Depends(plugin_ctx)) -> dict:
    sync.disconnect(ctx.db, users.current_id())
    ctx.db.commit()
    return {"ok": True}
