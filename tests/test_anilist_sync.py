"""AniList sync installed in a running MangaVibe: connecting, Sync all both ways, the regular pass that sends
what changed, and each account's own login. AniList itself is replaced by fakes."""
import sys
import time

import pytest

from app.db import SessionLocal
from app.models import Book, Progress, Series, SeriesExternalId
from app.plugins import Context
from app.plugins import manager as plugins

API = "/api/plugins/anilist-sync/api"
MEDIA = 4242


def modules():
    plugin = plugins.plugins["anilist-sync"]
    pkg = sys.modules[type(plugin).__module__]
    return plugin, pkg, sys.modules[pkg.__name__ + ".sync"]


class FakeAniList:
    """The account's AniList list, and what was saved to it."""

    def __init__(self, sync, monkeypatch, entries=None):
        self.entries, self.saved = dict(entries or {}), []
        monkeypatch.setattr(sync, "viewer", lambda token: {"id": 77, "name": "Reader"})
        monkeypatch.setattr(sync, "remote_list", lambda token, uid: dict(self.entries))

        def save(token, media, status, progress, volumes):
            self.saved.append((media, status, progress, volumes))
            self.entries[media] = {"status": status, "progress": progress, "volumes": volumes, "at": time.time()}
        monkeypatch.setattr(sync, "save_entry", save)


@pytest.fixture
def hana(client):
    """Hana to Akuma (chapters 1, 3 and 52 here) matched on AniList, nothing read; put back afterwards."""
    with SessionLocal() as db:
        s = db.query(Series).filter(Series.folder_name == "Hana to Akuma").one()
        sid = s.id
        db.merge(SeriesExternalId(series_id=sid, site="anilist", value=str(MEDIA)))
        db.query(Progress).filter(Progress.book_id.in_(db.query(Book.id).filter(Book.series_id == sid))).delete(
            synchronize_session=False)
        s.reading_status = None
        db.commit()
    yield sid
    _, _, sync = modules()
    with SessionLocal() as db:
        db.query(SeriesExternalId).filter_by(series_id=sid, site="anilist").delete()
        db.query(Progress).filter(Progress.book_id.in_(db.query(Book.id).filter(Book.series_id == sid))).delete(
            synchronize_session=False)
        db.get(Series, sid).reading_status = None
        sync.disconnect(db, 1)
        db.commit()


def _wait_sync(client):
    for _ in range(100):
        st = client.get(f"{API}/state").json()
        if not st["running"]:
            return st
        time.sleep(0.05)
    raise AssertionError("the sync didn't finish")


def _books(sid):
    with SessionLocal() as db:
        return {b.eff_chapter: b.id for b in db.query(Book).filter(Book.series_id == sid, Book.hidden.is_(False))
                if b.eff_chapter is not None}


def test_the_login_page_and_state(client):
    _, plugin_pkg, _ = modules()
    page = client.get(f"{API}/callback")
    assert page.status_code == 200 and f"{API}/token" in page.text and "access_token" in page.text
    st = client.get(f"{API}/state").json()
    assert st["connected"] is False and st["client_id"] is False and st["login_url"] is None
    assert st["redirect"].endswith(f"{API}/callback")


def test_connect_then_sync_all_pulls_from_anilist(client, hana, monkeypatch):
    """After Allow, the token is kept and a first Sync all runs: AniList's Reading at chapter 3 comes here
    (chapters 1 and 3 read, Reading), chapter 52 isn't touched."""
    _, _, sync = modules()
    fake = FakeAniList(sync, monkeypatch, {MEDIA: {"status": "CURRENT", "progress": 3, "volumes": 0, "at": time.time()},
                                           999: {"status": "PLANNING", "progress": 0, "volumes": 0, "at": 1}})
    r = client.post(f"{API}/token", json={"access_token": "tok", "expires_in": 31536000})
    assert r.status_code == 200 and r.json()["name"] == "Reader"
    st = _wait_sync(client)
    assert st["connected"] and st["name"] == "Reader" and st["wins"] == "newest"
    assert st["last_sync"]["pulled"] >= 1 and st["last_sync"]["skipped"] == 1  # 999: not in the library
    books = _books(hana)
    with SessionLocal() as db:
        read = {b for (b,) in db.query(Progress.book_id).filter(Progress.completed.is_(True), Progress.user_id == 1)}
        assert books[1] in read and books[3] in read and books[52] not in read
        assert db.get(Series, hana).reading_status == "reading"
    assert fake.saved == []  # nothing to send: AniList had it


def test_what_changes_here_is_sent_by_the_regular_pass(client, hana, monkeypatch):
    plugin, pkg, sync = modules()
    fake = FakeAniList(sync, monkeypatch, {MEDIA: {"status": "CURRENT", "progress": 3, "volumes": 0, "at": 1}})
    client.post(f"{API}/token", json={"access_token": "tok", "expires_in": 31536000})
    _wait_sync(client)
    with SessionLocal() as db:
        assert pkg.push_pass(Context(plugin, db)) == 0  # nothing changed since
    # chapter 52 read here: the next pass sends progress 52
    client.put(f"/api/books/{_books(hana)[52]}/progress", json={"page": 0, "completed": True})
    with SessionLocal() as db:
        assert pkg.push_pass(Context(plugin, db)) == 1
    assert fake.saved[-1] == (MEDIA, "CURRENT", 52, 0) or fake.saved[-1][:3] == (MEDIA, "COMPLETED", 52)
    # dropped by hand here: sent, progress kept (never back)
    client.patch(f"/api/series/{hana}", json={"reading_status": "dropped"})
    with SessionLocal() as db:
        assert pkg.push_pass(Context(plugin, db)) == 1
    assert fake.saved[-1] == (MEDIA, "DROPPED", 52, 0)
    with SessionLocal() as db:
        assert pkg.push_pass(Context(plugin, db)) == 0


def test_mangavibe_wins_sends_instead(client, hana, monkeypatch):
    _, _, sync = modules()
    fake = FakeAniList(sync, monkeypatch, {MEDIA: {"status": "PLANNING", "progress": 0, "volumes": 0, "at": time.time() + 99}})
    client.put(f"/api/books/{_books(hana)[1]}/progress", json={"page": 0, "completed": True})
    client.post(f"{API}/token", json={"access_token": "tok", "expires_in": 31536000})
    _wait_sync(client)  # newest wins: AniList's change is newer, so Planning comes here
    with SessionLocal() as db:
        assert db.get(Series, hana).reading_status == "plan_to_read"
    assert client.put(f"{API}/wins", json={"wins": "mangavibe"}).json()["wins"] == "mangavibe"
    assert client.put(f"{API}/wins", json={"wins": "both"}).status_code == 400
    client.patch(f"/api/series/{hana}", json={"reading_status": "reading"})
    client.post(f"{API}/sync")
    st = _wait_sync(client)
    assert st["last_sync"]["pushed"] == 1 and fake.saved[-1] == (MEDIA, "CURRENT", 1, 0)


def test_a_wrong_token_and_disconnect(client, hana, monkeypatch):
    _, _, sync = modules()

    def refuse(token):
        raise sync.http.ProviderError("graphql.anilist.co answered 401", 401)
    monkeypatch.setattr(sync, "viewer", refuse)
    r = client.post(f"{API}/token", json={"access_token": "bad"})
    assert r.status_code == 400 and client.get(f"{API}/state").json()["connected"] is False
    assert client.post(f"{API}/sync").status_code == 400
    FakeAniList(sync, monkeypatch)
    client.post(f"{API}/token", json={"access_token": "tok"})
    _wait_sync(client)
    client.post(f"{API}/disconnect")
    assert client.get(f"{API}/state").json()["connected"] is False
