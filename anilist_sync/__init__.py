"""AniList sync for MangaVibe: sends each account's reading status and chapter progress to its AniList list,
and pulls them back with Sync all. A folder plugin: this folder goes into MangaVibe's data folder as
plugins/anilist_sync/ (see the README). Needs Plugin API 62 (MangaVibe with raise_progress and status_of).

- The owner registers an AniList API client once (anilist.co/settings/developer) with this plugin's
  redirect URL and pastes its Client ID in the plugin's settings. No secret: AniList's implicit grant
  gives the browser a token directly, which lasts a year.
- Each account connects its own AniList (Settings → AniList): with Accounts on, everyone has their own.
- Every few minutes (PUSH_EVERY) what changed here is sent: status (Reading, Completed, On hold, Dropped,
  Plan to read) and the furthest chapter and volume read. A page turn alone sends nothing until then.
- Sync all (and right after connecting) pulls the AniList list: series here are matched by their AniList id;
  a difference goes the account's way (the newest change, always AniList, or always MangaVibe).
- sync.py: AniList, an account's reading here, and the two ways; api.py: the plugin's API and the login page.
"""

import time
from pathlib import Path

from sqlalchemy import select

from app.plugins import API_VERSION, Context, Plugin, SettingDef, manager
from app.plugins.sdk import N_

if API_VERSION < 62:
    raise RuntimeError("AniList sync needs a newer MangaVibe (Plugin API 62): update MangaVibe first.")

try:
    from app.plugins import Screenshot
except ImportError:  # MangaVibe before Plugin API 84: everything works, its page just shows no pictures
    Screenshot = None

from . import api, sync

HERE = Path(__file__).parent
PUSH_EVERY = 300  # seconds between the passes that send what changed
START_DELAY = 60  # seconds after the start before the first pass


def _read(name: str) -> str:
    return (HERE / name).read_text(encoding="utf-8")


def push_pass(ctx: Context) -> int:
    """Send what changed for every connected account; an account that's gone (removed) is forgotten."""
    count = 0
    for (uid,) in ctx.db.execute(select(sync.accounts.c.user_id)).all():
        if ctx.should_stop():
            break
        if manager.find_user(ctx.db, uid) is None:
            sync.disconnect(ctx.db, uid)
            ctx.db.commit()
            continue
        try:
            count += sync.push_changes(ctx.db, uid, ctx.log)
        except Exception as e:  # noqa: BLE001 - AniList down: the rest is sent next time
            ctx.db.rollback()
            ctx.log.info("AniList: not sent for account %s (%s)", uid, e)
    return count


def _loop(ctx: Context) -> None:
    ctx.http.run_in_background()  # the owner's own searches go first
    until = time.monotonic() + START_DELAY
    while not ctx.should_stop():
        if time.monotonic() >= until:
            try:
                n = push_pass(ctx)
                if n:
                    ctx.log.info("AniList: sent %d series", n)
            except Exception:  # e.g. the database is busy: next time
                ctx.db.rollback()
                ctx.log.exception("AniList: a pass failed")
            until = time.monotonic() + PUSH_EVERY
        time.sleep(1)


class AniListSync(Plugin):
    id = api.PLUGIN_ID
    name = "AniList sync"
    version = "1.0.2"  # a release tagged v<version> is offered as an update (see README)
    repo = "ivokolarov0/manga-vibe-ext-anilist-sync"
    category = "library"
    url = "https://anilist.co"
    description = (
        "Sends your reading status and chapter progress to your AniList list, and pulls them back "
        "with Sync all. Each account connects its own AniList."
    )
    permissions = [
        "Connects to anilist.co and graphql.anilist.co",
        "Keeps each account's AniList login (saved in MangaVibe's database)",
        "Changes your AniList manga list: status and progress",
        "Changes your reading status and marks books read in MangaVibe (Sync all)",
    ]
    settings_fields = [
        SettingDef(
            "client_id",
            N_("AniList Client ID"),
            help=N_("From anilist.co/settings/developer → Create new client, with the redirect URL shown above"),
        ),
    ]
    router = api.router
    js = _read("anilist.js")
    css = _read("anilist.css")
    html = {"settings": _read("settings.html")}
    # what it adds, outlined, on its page (Plugin API 84); taken with MangaVibe's demo/plugin_shots.py from
    # screenshots.json, which also gives plugins.json's entry
    screenshots = (
        [
            Screenshot(
                "shots/settings.png",
                N_("Adds AniList to Settings → My reading, for each account"),
                [{"x": 21.88, "y": 86.3, "w": 74.69, "h": 6.97}],
            ),
            Screenshot(
                "shots/connect.png",
                N_("Connect your AniList: your reading status and chapters go there every few minutes"),
                [{"x": 21.8, "y": 27.75, "w": 74.84, "h": 9.25}],
            ),
        ]
        if Screenshot
        else []
    )

    def status(self, ctx: Context, /) -> str:
        from app.plugins.sdk import t

        redirect = f"{manager.base_url}/api/plugins/{self.id}/api/callback"
        if not (ctx.setting("client_id") or "").strip():
            return t(
                "Create an AniList API client with the redirect URL {url}, then paste its Client ID below", url=redirect
            )
        n = ctx.db.execute(select(sync.accounts.c.user_id)).all()
        return t("Redirect URL: {url} · accounts connected: {n}", url=redirect, n=len(n))

    def on_start(self, ctx: Context, /) -> None:
        sync.ensure_tables(ctx.db)
        ctx.run_in_thread(_loop)
