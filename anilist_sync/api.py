"""The plugin's API, at /api/plugins/anilist-sync/api/ (each request is the logged-in account's):

- GET  state     the account's connection: {connected, name, expires_at, wins, last_sync, running,
                 login_url, client_id, redirect}
- GET  callback  where AniList sends the browser back after Allow: a small page that hands the token (in
                 the address's #fragment, which never reaches a server) to POST token, then opens Settings
- POST token     {access_token, expires_in}: keep the login, then run a first Sync all
- POST sync      run Sync all now (in the background)
- PUT  wins      {wins: newest | anilist | mangavibe}
- POST disconnect
"""
import json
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

PLUGIN_ID = "anilist-sync"
router = APIRouter()
running: set = set()  # accounts whose Sync all runs now


def redirect_url(request: Request) -> str:
    """The address to give AniList as the app's redirect URL: this API's callback, as the browser reaches the
    app (the app's base address, the same ctx.web_url() uses: right behind a proxy too)."""
    base = (manager.base_url or str(request.base_url)).rstrip("/")
    return f"{base}/api/plugins/{PLUGIN_ID}/api/callback"


@router.get("/state")
def state(request: Request, ctx: Context = Depends(plugin_ctx)):
    row = sync.account(ctx.db, users.current_id())
    client_id = (ctx.setting("client_id") or "").strip()
    return {
        "connected": row is not None, "name": row.name if row else None,
        "expires_at": row.expires_at if row else None, "wins": row.wins if row else "newest",
        "last_sync": json.loads(row.last_sync) if row and row.last_sync else None,
        "running": users.current_id() in running,
        "client_id": bool(client_id), "redirect": redirect_url(request),
        "login_url": f"{sync.AUTH}?{urlencode({'client_id': client_id, 'response_type': 'token'})}" if client_id else None,
    }


CALLBACK = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>AniList</title><body style="font:16px system-ui;max-width:32rem;margin:3rem auto;padding:0 1rem">
<p id=msg>%(wait)s</p><script>
(async () => {
  const msg = document.getElementById("msg");
  const q = new URLSearchParams(location.hash.slice(1));
  if (!q.get("access_token")) { msg.textContent = %(none)s; return; }
  history.replaceState(null, "", location.pathname);  // the token doesn't stay in the address bar
  const r = await fetch("%(post)s", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ access_token: q.get("access_token"), expires_in: +q.get("expires_in") || 0 }) });
  if (r.ok) { location.replace("/#/settings/anilist"); return; }
  let detail = "";
  try { detail = (await r.json()).detail || ""; } catch {}
  msg.textContent = %(failed)s + (detail ? " (" + detail + ")" : "");
})();
</script></body>"""


@router.get("/callback", response_class=HTMLResponse)
def callback():
    return HTMLResponse(CALLBACK % {
        "wait": t("Connecting AniList…"), "post": f"/api/plugins/{PLUGIN_ID}/api/token",
        "none": json.dumps(t("AniList didn't send a login. Go back to MangaVibe and press Connect AniList again.")),
        "failed": json.dumps(t("The AniList login couldn't be kept")),
    })


class Token(BaseModel):
    access_token: str
    expires_in: int = 0


def _sync_job(ctx, user_id):
    """Sync all in a thread; its result is kept as JSON ({at, pulled, pushed, skipped} or {at, error}) and
    worded by the page in the reader's language."""
    import time  # noqa: PLC0415
    try:
        result = {"at": time.time(), **sync.sync_all(ctx.db, user_id)}
    except sync.NotConnected as e:
        result = {"at": time.time(), "error": str(e)}
    except Exception as e:  # noqa: BLE001 - AniList down, a bad token: said on the page
        ctx.db.rollback()
        ctx.log.warning("AniList sync failed for account %s: %s", user_id, e)
        result = {"at": time.time(), "error": str(e)[:200]}
    finally:
        running.discard(user_id)
    ctx.db.execute(update(sync.accounts).where(sync.accounts.c.user_id == user_id)
                   .values(last_sync=json.dumps(result)))
    ctx.db.commit()


def _start_sync(ctx, user_id):
    if user_id in running:
        return
    running.add(user_id)
    ctx.run_in_thread(_sync_job, user_id)


@router.post("/token")
def token(body: Token, ctx: Context = Depends(plugin_ctx)):
    uid = users.current_id()
    try:
        who = sync.connect(ctx.db, uid, body.access_token.strip(), body.expires_in)
    except Exception as e:  # noqa: BLE001 - AniList said no (a wrong or old token) or is down
        ctx.db.rollback()
        raise HTTPException(400, N_("AniList didn't accept the login")) from e
    ctx.db.commit()
    _start_sync(ctx, uid)  # the first Sync all: what's on AniList and what's here, in line
    return {"name": who.get("name")}


@router.post("/sync")
def run_sync(ctx: Context = Depends(plugin_ctx)):
    uid = users.current_id()
    if sync.account(ctx.db, uid) is None:
        raise HTTPException(400, N_("Connect AniList first"))
    _start_sync(ctx, uid)
    return {"running": True}


class Wins(BaseModel):
    wins: str


@router.put("/wins")
def set_wins(body: Wins, ctx: Context = Depends(plugin_ctx)):
    if body.wins not in sync.WINS:
        raise HTTPException(400, N_("Unknown choice"))
    ctx.db.execute(update(sync.accounts).where(sync.accounts.c.user_id == users.current_id()).values(wins=body.wins))
    ctx.db.commit()
    return {"wins": body.wins}


@router.post("/disconnect")
def disconnect(ctx: Context = Depends(plugin_ctx)):
    sync.disconnect(ctx.db, users.current_id())
    ctx.db.commit()
    return {"ok": True}
