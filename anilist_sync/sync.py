"""AniList sync: the AniList API, what an account's reading looks like here, and bringing the two in line.

- An account's login is an AniList access token from the implicit grant (no client secret on the server); it
  lasts a year. Kept in the plugin's table `anilist_sync_account`, one row per MangaVibe account.
- What was last sent to (or seen on) AniList for each series is kept in `anilist_sync_sent`, so the regular
  pass (push_changes) sends only what changed here, and never a page turn by itself: it runs every few
  minutes, and AniList's limit (90 requests a minute) is kept by MangaVibe's http module.
- sync_all pulls the account's AniList manga list and matches it to series here by their AniList id
  (SeriesExternalId "anilist"); on a difference, the account's choice wins: the newest change, AniList, or
  MangaVibe.
"""

import logging
import time
from datetime import datetime, UTC
from typing import Any

from sqlalchemy import Column, DateTime, Float, Integer, MetaData, Row, String, Table, delete, select
from sqlalchemy.orm import Session

from app import users
from app.plugins.sdk import Book, Progress, Series, SeriesExternalId, http, raise_progress, status_of

API = "https://graphql.anilist.co"
AUTH = "https://anilist.co/api/v2/oauth/authorize"
WINS = ("newest", "anilist", "mangavibe")
# MangaVibe's statuses on AniList and back ("unread" isn't sent: nothing to say yet)
TO_ANILIST = {
    "reading": "CURRENT",
    "completed": "COMPLETED",
    "on_hold": "PAUSED",
    "dropped": "DROPPED",
    "plan_to_read": "PLANNING",
}
FROM_ANILIST = {
    "CURRENT": "reading",
    "REPEATING": "reading",
    "COMPLETED": "completed",
    "PAUSED": "on_hold",
    "DROPPED": "dropped",
    "PLANNING": "plan_to_read",
}

metadata = MetaData()
accounts = Table(
    "anilist_sync_account",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("token", String, nullable=False),
    Column("expires_at", Float, nullable=False),  # unix time
    Column("anilist_id", Integer),
    Column("name", String),
    Column("wins", String, nullable=False, default="newest"),
    Column("connected_at", DateTime, nullable=False),
    Column("last_sync", String),  # the last Sync all's result, JSON (api._sync_job)
)
sent = Table(
    "anilist_sync_sent",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("series_id", Integer, primary_key=True),
    Column("status", String),  # AniList's: CURRENT, COMPLETED...
    Column("progress", Integer, nullable=False, default=0),
    Column("volumes", Integer, nullable=False, default=0),
    Column("at", Float, nullable=False),  # unix time it was sent or seen
)
seen_here = Table(
    "anilist_sync_seen",
    metadata,
    Column("user_id", Integer, primary_key=True),
    Column("series_id", Integer, primary_key=True),
    Column("status", String),  # the status here when last looked at (MangaVibe's)
    Column("changed_at", Float, nullable=False, default=0.0),  # when it was seen to change (unix)
)


class NotConnected(Exception):
    pass


def ensure_tables(db: Session) -> None:
    metadata.create_all(db.get_bind(), checkfirst=True)


def account(db: Session, user_id: int) -> Row[Any] | None:
    return db.execute(select(accounts).where(accounts.c.user_id == user_id)).first()


# ---------------------------------------------------------------- AniList


def gql(token: str, query: str, variables: dict | None = None) -> dict:
    r = http.post_json(
        API,
        {"query": query, "variables": variables or {}},
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        retries=2,
    )
    if r.get("errors"):
        raise http.ProviderError("AniList: " + "; ".join(e.get("message", "") for e in r["errors"])[:200])
    return r.get("data") or {}


def viewer(token: str) -> dict:
    return gql(token, "query { Viewer { id name } }")["Viewer"]


def remote_list(token: str, anilist_user: int) -> dict:
    """{media id: {status, progress, volumes, at}} of the account's AniList manga list."""
    data = gql(
        token,
        """query ($u: Int) { MediaListCollection(userId: $u, type: MANGA) {
        lists { entries { mediaId status progress progressVolumes updatedAt } } } }""",
        {"u": anilist_user},
    )
    out = {}
    for lst in (data.get("MediaListCollection") or {}).get("lists") or []:
        for e in lst.get("entries") or []:
            out[e["mediaId"]] = {
                "status": e.get("status"),
                "progress": e.get("progress") or 0,
                "volumes": e.get("progressVolumes") or 0,
                "at": e.get("updatedAt") or 0,
            }
    return out


def save_entry(token: str, media_id: int, status: str | None, progress: int, volumes: int) -> None:
    gql(
        token,
        """mutation ($m: Int, $s: MediaListStatus, $p: Int, $v: Int) {
        SaveMediaListEntry(mediaId: $m, status: $s, progress: $p, progressVolumes: $v) { id } }""",
        {"m": media_id, "s": status, "p": progress, "v": volumes},
    )


def client_token(db: Session, user_id: int) -> tuple[str, Row[Any]]:
    """(token, account row) of a connected account whose login hasn't run out, else NotConnected."""
    row = account(db, user_id)
    if row is None:
        raise NotConnected("AniList isn't connected")
    if row.expires_at < time.time():
        raise NotConnected("The AniList login ran out: connect again")
    return row.token, row


# ---------------------------------------------------------------- what an account's reading is here


def anilist_ids(db: Session) -> dict[int, int]:
    """{series id: AniList media id} of the series here that are matched on AniList."""
    out = {}
    for sid, value in (
        db.query(SeriesExternalId.series_id, SeriesExternalId.value)
        .join(Series, Series.id == SeriesExternalId.series_id)
        .filter(SeriesExternalId.site == "anilist", Series.missing_since.is_(None))
    ):
        try:
            out[sid] = int(value)
        except (TypeError, ValueError):
            pass
    return out


def _read_books(db: Session, user_id: int, series_id: int) -> list[Book]:
    return (
        db.query(Book)
        .join(Progress, Progress.book_id == Book.id)
        .filter(
            Book.series_id == series_id,
            Progress.user_id == user_id,
            Progress.completed.is_(True),
            Book.hidden.is_(False),
        )
        .all()
    )


def local(db: Session, user_id: int, series: Series) -> dict:
    """{status, progress, volumes, at, status_at} of the account's reading of a series here, in AniList's
    terms: status None (unread: nothing to send); progress the furthest whole chapter read, volumes the
    furthest whole volume read; at the last change here (reading in it, or its status: unix); status_at
    when its status last changed (note_local)."""
    with users.acting_as(users.User(user_id)):
        status = status_of(db, series)
    books = _read_books(db, user_id, series.id)
    chapters = [
        b.eff_chapter_end if b.eff_chapter_end is not None else b.eff_chapter
        for b in books
        if b.eff_chapter is not None and not b.eff_extra
    ]
    # whole volumes: books numbered by volume only (a "v01 ch03" file is a chapter, not volume 1 read)
    volumes = [b.eff_volume for b in books if b.eff_volume is not None and b.eff_chapter is None and not b.eff_extra]
    last = (
        db.query(Progress.updated_at)
        .join(Book, Book.id == Progress.book_id)
        .filter(Book.series_id == series.id, Progress.user_id == user_id)
        .order_by(Progress.updated_at.desc())
        .first()
    )
    at = 0.0
    if last and last[0]:
        at = (last[0] if last[0].tzinfo else last[0].replace(tzinfo=UTC)).timestamp()
    status_at = note_local(db, user_id, series.id, status)
    wanted = TO_ANILIST.get(status)
    # finished every book here, but the story goes on: still Reading there (the MAL plugin does the same)
    if status == "completed" and series.publication_status != "FINISHED":
        with users.acting_as(users.User(user_id)):
            manual = series.reading_status
        if manual != "completed":
            wanted = "CURRENT"
    return {
        "status": wanted,
        "progress": int(max(chapters, default=0)),
        "volumes": int(max(volumes, default=0)),
        "at": max(at, status_at),
        "status_at": status_at,
    }


def _sent(db: Session, user_id: int, series_id: int) -> Row[Any] | None:
    return db.execute(select(sent).where(sent.c.user_id == user_id, sent.c.series_id == series_id)).first()


def _remember(db: Session, user_id: int, series_id: int, status: str | None, progress: int, volumes: int) -> None:
    db.execute(delete(sent).where(sent.c.user_id == user_id, sent.c.series_id == series_id))
    db.execute(
        sent.insert().values(
            user_id=user_id, series_id=series_id, status=status, progress=progress, volumes=volumes, at=time.time()
        )
    )


def note_local(db: Session, user_id: int, series_id: int, status: str) -> float:
    """When the status here last changed (unix; 0 when it's the first time it's seen): a status set by hand
    leaves no time of its own, so the plugin notes when it sees a new one."""
    row = db.execute(
        select(seen_here).where(seen_here.c.user_id == user_id, seen_here.c.series_id == series_id)
    ).first()
    if row is None:
        db.execute(seen_here.insert().values(user_id=user_id, series_id=series_id, status=status, changed_at=0.0))
        return 0.0
    if row.status != status:
        now = time.time()
        db.execute(
            seen_here.update()
            .where(seen_here.c.user_id == user_id, seen_here.c.series_id == series_id)
            .values(status=status, changed_at=now)
        )
        return now
    return row.changed_at


def _push(
    db: Session,
    token: str,
    user_id: int,
    series_id: int,
    media_id: int,
    here: dict,
    there: dict | None,
    was: Row[Any] | None = None,
) -> bool:
    """Send the reading here. `there` is AniList's entry as it is now (None: not on the list), `was` what was
    last sent or seen. Progress never goes back; AniList's Completed and Rereading stay while you read here;
    a status changed on AniList since it was last seen stays unless the status here changed after that.
    True when something was sent."""
    there = there or {}
    progress = max(here["progress"], there.get("progress") or 0)
    volumes = max(here["volumes"], there.get("volumes") or 0)
    status, theirs = here["status"], there.get("status")
    if theirs in ("COMPLETED", "REPEATING") and status == "CURRENT":
        status = theirs  # finished there, or reading it again: not set back to plain Reading by itself
    elif theirs and was is not None and theirs != was.status and here["status_at"] <= was.at:
        status = theirs  # changed on AniList since; nothing changed the status here after that
    if theirs and (theirs, there.get("progress"), there.get("volumes")) == (status, progress, volumes):
        _remember(db, user_id, series_id, status, progress, volumes)
        return False
    save_entry(token, media_id, status, progress, volumes)
    _remember(db, user_id, series_id, status, progress, volumes)
    return True


def _pull(db: Session, user_id: int, series: Series, there: dict) -> bool:
    """Take AniList's status and progress here (progress only forward). True when something changed."""
    changed = False
    status = FROM_ANILIST.get(there.get("status") or "")
    with users.acting_as(users.User(user_id)):
        if status and status_of(db, series) != status:
            series.reading_status = status
            changed = True
    for b in db.query(Book).filter(Book.series_id == series.id, Book.hidden.is_(False)).all():
        if b.eff_extra:
            continue
        if b.eff_chapter is not None:
            end = b.eff_chapter_end if b.eff_chapter_end is not None else b.eff_chapter
            done = there.get("progress") and end <= there["progress"]
        elif b.eff_volume is not None:
            done = there.get("volumes") and b.eff_volume <= there["volumes"]
        else:
            done = False
        if done and raise_progress(db, user_id, b, completed=True):
            changed = True
    with users.acting_as(users.User(user_id)):
        now_here = status_of(db, series)
    db.execute(
        seen_here.update()
        .where(seen_here.c.user_id == user_id, seen_here.c.series_id == series.id)
        .values(status=now_here)
    )  # taken from AniList: not a change made here
    _remember(db, user_id, series.id, there.get("status"), there.get("progress") or 0, there.get("volumes") or 0)
    return changed


# ---------------------------------------------------------------- the two ways


def _known(db: Session, user_id: int) -> dict[int, Row[Any]]:
    return {r.series_id: r for r in db.execute(select(sent).where(sent.c.user_id == user_id)).all()}


def sync_all(db: Session, user_id: int, log: logging.Logger | None = None) -> dict:
    """Bring the account's AniList list and its reading here in line. Committed as it goes; a series AniList
    refuses is left out (counted in `failed`), the rest go on. {pulled, pushed, skipped, failed}: series
    changed here, sent there, AniList entries with no series here, and the ones that failed."""
    token, row = client_token(db, user_id)
    there_all = remote_list(token, row.anilist_id)
    ids, known = anilist_ids(db), _known(db, user_id)
    by_media = {m: sid for sid, m in ids.items()}
    pulled = pushed = failed = 0
    for sid, media in ids.items():
        try:
            series = db.get(Series, sid)
            if series is None:
                continue  # deleted since anilist_ids()
            there = there_all.get(media)
            here = local(db, user_id, series)
            if there is None:
                if row.wins != "anilist" and here["status"]:
                    pushed += _push(db, token, user_id, sid, media, here, None)
            else:
                take = (
                    row.wins == "anilist" or (row.wins == "newest" and there["at"] >= here["at"]) or not here["status"]
                )
                if take:
                    pulled += _pull(db, user_id, series, there)
                else:
                    pushed += _push(db, token, user_id, sid, media, here, there, known.get(sid))
            db.commit()
        except http.ProviderError as e:
            db.rollback()
            failed += 1
            if log:
                log.info("AniList: series %s not synced (%s)", sid, e)
    skipped = sum(1 for m in there_all if m not in by_media)
    return {"pulled": pulled, "pushed": pushed, "skipped": skipped, "failed": failed}


def push_changes(db: Session, user_id: int, log: logging.Logger | None = None) -> int:
    """Send what changed here since it was last sent or seen (the regular pass), compared with AniList as it
    is now (its list is asked once, only when something changed). How many were sent."""
    try:
        token, row = client_token(db, user_id)
    except NotConnected:
        return 0
    known, since = _known(db, user_id), row.connected_at.replace(tzinfo=UTC).timestamp()
    todo = []
    for sid, media in anilist_ids(db).items():
        series = db.get(Series, sid)
        if series is None:
            continue  # deleted since anilist_ids()
        here = local(db, user_id, series)
        was = known.get(sid)
        if not here["status"] or here["at"] <= (was.at if was is not None else since):
            continue  # unread, or nothing new here since it was last sent or seen (or since connecting)
        todo.append((sid, media, here, was))
    db.commit()  # the statuses noted by local()
    if not todo:
        return 0
    there_all = remote_list(token, row.anilist_id)
    count = 0
    for sid, media, here, was in todo:
        try:
            count += _push(db, token, user_id, sid, media, here, there_all.get(media), was)
            db.commit()
        except http.ProviderError as e:  # e.g. a media AniList removed: the others still go
            db.rollback()
            if log:
                log.info("AniList: series %s not sent (%s)", sid, e)
    return count


def connect(db: Session, user_id: int, token: str, expires_in: int) -> dict:
    """Keep a new login (after AniList sent the browser back with its token): who it is on AniList."""
    who = viewer(token)
    db.execute(delete(accounts).where(accounts.c.user_id == user_id))
    db.execute(
        accounts.insert().values(
            user_id=user_id,
            token=token,
            expires_at=time.time() + max(60, int(expires_in or 31536000)),
            anilist_id=who["id"],
            name=who.get("name"),
            wins="newest",
            connected_at=datetime.now(UTC).replace(tzinfo=None),
        )
    )
    db.execute(delete(sent).where(sent.c.user_id == user_id))
    return who


def disconnect(db: Session, user_id: int) -> None:
    db.execute(delete(accounts).where(accounts.c.user_id == user_id))
    db.execute(delete(sent).where(sent.c.user_id == user_id))
    db.execute(delete(seen_here).where(seen_here.c.user_id == user_id))
