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
        self.entries, self.saved, self.refuse = dict(entries or {}), [], set()
        monkeypatch.setattr(sync, "viewer", lambda token: {"id": 77, "name": "Reader"})
        monkeypatch.setattr(sync, "remote_list", lambda token, uid: {k: dict(v) for k, v in self.entries.items()})

        def save(token, media, status, progress, volumes):
            if media in self.refuse:
                raise sync.http.ProviderError("AniList: no such media")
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
            synchronize_session=False
        )
        s.reading_status = None
        db.commit()
    yield sid
    _, _, sync = modules()
    with SessionLocal() as db:
        db.query(SeriesExternalId).filter_by(series_id=sid, site="anilist").delete()
        db.query(Progress).filter(Progress.book_id.in_(db.query(Book.id).filter(Book.series_id == sid))).delete(
            synchronize_session=False
        )
        db.get_one(Series, sid).reading_status = None
        sync.disconnect(db, 1)
        db.commit()


def _connect(client, token="tok"):
    """Connect pressed, then AniList's token handed back with the login's nonce (as the callback page does)."""
    client.put("/api/plugins/anilist-sync/settings", json={"client_id": "12345"})
    nonce = client.post(f"{API}/login").json()["nonce"]
    return client.post(f"{API}/token", json={"access_token": token, "expires_in": 31536000, "nonce": nonce})


def _wait_sync(client):
    for _ in range(100):
        st = client.get(f"{API}/state").json()
        if not st["running"]:
            return st
        time.sleep(0.05)
    raise AssertionError("the sync didn't finish")


def _books(sid):
    with SessionLocal() as db:
        return {
            b.eff_chapter: b.id
            for b in db.query(Book).filter(Book.series_id == sid, Book.hidden.is_(False))
            if b.eff_chapter is not None
        }


def _pass():
    plugin, pkg, _ = modules()
    with SessionLocal() as db:
        return pkg.push_pass(Context(plugin, db))


def test_the_login_page_and_state(client):
    client.put("/api/plugins/anilist-sync/settings", json={"client_id": ""})
    page = client.get(f"{API}/callback")
    assert page.status_code == 200 and f"{API}/token" in page.text and "anilist-login" in page.text
    st = client.get(f"{API}/state").json()
    assert st["connected"] is False and st["expired"] is False and st["client_id"] is False
    assert st["redirect"].endswith(f"{API}/callback")
    assert client.post(f"{API}/login").status_code == 400  # no Client ID yet
    client.put("/api/plugins/anilist-sync/settings", json={"client_id": "12345"})
    r = client.post(f"{API}/login").json()
    assert r["url"] == "https://anilist.co/api/v2/oauth/authorize?client_id=12345&response_type=token" and r["nonce"]


def test_a_token_without_this_accounts_login_is_refused(client, hana, monkeypatch):
    """Someone else's token in a link (login CSRF): no Connect was pressed here, or the nonce is wrong."""
    _, _, sync = modules()
    FakeAniList(sync, monkeypatch)
    assert client.post(f"{API}/token", json={"access_token": "theirs"}).status_code == 400
    client.post(f"{API}/login")
    assert client.post(f"{API}/token", json={"access_token": "theirs", "nonce": "guess"}).status_code == 400
    assert client.get(f"{API}/state").json()["connected"] is False


def test_connect_then_sync_all_pulls_from_anilist(client, hana, monkeypatch):
    """After Allow, the token is kept and a first Sync all runs: AniList's Reading at chapter 3 comes here
    (chapters 1 and 3 read, Reading), chapter 52 isn't touched."""
    _, _, sync = modules()
    fake = FakeAniList(
        sync,
        monkeypatch,
        {
            MEDIA: {"status": "CURRENT", "progress": 3, "volumes": 0, "at": time.time()},
            999: {"status": "PLANNING", "progress": 0, "volumes": 0, "at": 1},
        },
    )
    r = _connect(client)
    assert r.status_code == 200 and r.json()["name"] == "Reader"
    st = _wait_sync(client)
    assert st["connected"] and st["name"] == "Reader" and st["wins"] == "newest"
    assert st["last_sync"]["pulled"] >= 1 and st["last_sync"]["skipped"] == 1  # 999: not in the library
    books = _books(hana)
    with SessionLocal() as db:
        read = {b for (b,) in db.query(Progress.book_id).filter(Progress.completed.is_(True), Progress.user_id == 1)}
        assert books[1] in read and books[3] in read and books[52] not in read
        assert db.get_one(Series, hana).reading_status == "reading"
    assert fake.saved == []  # nothing to send: AniList had it
    assert _pass() == 0  # and the regular pass has nothing new either


def test_what_changes_here_is_sent_by_the_regular_pass(client, hana, monkeypatch):
    _, _, sync = modules()
    fake = FakeAniList(sync, monkeypatch, {MEDIA: {"status": "CURRENT", "progress": 3, "volumes": 0, "at": 1}})
    _connect(client)
    _wait_sync(client)
    assert _pass() == 0  # nothing changed since
    # chapter 52 read here: the next pass sends progress 52
    client.put(f"/api/books/{_books(hana)[52]}/progress", json={"page": 0, "completed": True})
    assert _pass() == 1
    assert fake.saved[-1][0] == MEDIA and fake.saved[-1][2] == 52
    # dropped by hand here: sent, progress kept (never back)
    client.patch(f"/api/series/{hana}", json={"reading_status": "dropped"})
    assert _pass() == 1
    assert fake.saved[-1] == (MEDIA, "DROPPED", 52, 0)
    assert _pass() == 0


def test_the_pass_goes_by_anilist_as_it_is_now(client, hana, monkeypatch):
    """Read further on AniList (another app) and set Rereading there: reading an earlier chapter here neither
    lowers AniList's progress nor turns Rereading into Reading."""
    _, _, sync = modules()
    fake = FakeAniList(sync, monkeypatch, {MEDIA: {"status": "CURRENT", "progress": 1, "volumes": 0, "at": 1}})
    _connect(client)
    _wait_sync(client)
    fake.entries[MEDIA] = {"status": "REPEATING", "progress": 80, "volumes": 0, "at": time.time()}
    time.sleep(0.01)
    client.put(f"/api/books/{_books(hana)[3]}/progress", json={"page": 0, "completed": True})
    _pass()
    assert fake.entries[MEDIA]["status"] == "REPEATING" and fake.entries[MEDIA]["progress"] == 80
    # dropped on AniList since; only reading here after that: Dropped stays
    fake.entries[MEDIA] = {"status": "DROPPED", "progress": 80, "volumes": 0, "at": time.time()}
    time.sleep(0.01)
    client.put(f"/api/books/{_books(hana)[52]}/progress", json={"page": 0, "completed": True})
    _pass()
    assert fake.entries[MEDIA]["status"] == "DROPPED"


def test_a_series_never_synced_isnt_sent_blind(client, hana, monkeypatch):
    """The first Sync all failed: reading here later is compared with AniList as it is (Completed at 50),
    so nothing goes back."""
    _, _, sync = modules()
    fake = FakeAniList(sync, monkeypatch, {MEDIA: {"status": "COMPLETED", "progress": 50, "volumes": 0, "at": 1}})
    real = sync.remote_list
    monkeypatch.setattr(sync, "remote_list", lambda token, uid: (_ for _ in ()).throw(sync.http.ProviderError("down")))
    _connect(client)
    assert "error" in _wait_sync(client)["last_sync"]
    monkeypatch.setattr(sync, "remote_list", real)
    time.sleep(0.01)
    client.put(f"/api/books/{_books(hana)[3]}/progress", json={"page": 0, "completed": True})
    _pass()
    assert fake.entries[MEDIA]["status"] == "COMPLETED" and fake.entries[MEDIA]["progress"] == 50


def test_one_refused_series_doesnt_stop_the_others(client, hana, monkeypatch):
    _, _, sync = modules()
    fake = FakeAniList(sync, monkeypatch)
    fake.refuse.add(MEDIA)
    client.put(f"/api/books/{_books(hana)[1]}/progress", json={"page": 0, "completed": True})
    with SessionLocal() as db:  # a second series, matched and read too
        other = db.query(Series).filter(Series.folder_name != "Hana to Akuma", Series.missing_since.is_(None)).first()
        assert other is not None
        db.merge(SeriesExternalId(series_id=other.id, site="anilist", value="5151"))
        book = db.query(Book).filter(Book.series_id == other.id).first()
        assert book is not None
        db.commit()
        other_id, book_id = other.id, book.id
    try:
        client.put(f"/api/books/{book_id}/progress", json={"page": 0, "completed": True})
        _connect(client)
        st = _wait_sync(client)
        assert st["last_sync"]["failed"] == 1 and 5151 in fake.entries
    finally:
        client.put(f"/api/books/{book_id}/progress", json={"page": 0, "completed": False})
        with SessionLocal() as db:
            db.query(SeriesExternalId).filter_by(series_id=other_id, site="anilist").delete()
            db.commit()


def test_mangavibe_wins_sends_instead(client, hana, monkeypatch):
    _, _, sync = modules()
    fake = FakeAniList(
        sync, monkeypatch, {MEDIA: {"status": "PLANNING", "progress": 0, "volumes": 0, "at": time.time() + 99}}
    )
    client.put(f"/api/books/{_books(hana)[1]}/progress", json={"page": 0, "completed": True})
    _connect(client)
    _wait_sync(client)  # newest wins: AniList's change is newer, so Planning comes here
    with SessionLocal() as db:
        assert db.get_one(Series, hana).reading_status == "plan_to_read"
    assert client.put(f"{API}/wins", json={"wins": "mangavibe"}).json()["wins"] == "mangavibe"
    assert client.put(f"{API}/wins", json={"wins": "both"}).status_code == 400
    client.patch(f"/api/series/{hana}", json={"reading_status": "reading"})
    client.post(f"{API}/sync")
    st = _wait_sync(client)
    assert st["last_sync"]["pushed"] == 1 and fake.saved[-1] == (MEDIA, "CURRENT", 1, 0)


def test_a_status_set_here_counts_as_the_newest_change(client, hana, monkeypatch):
    """Last read here long ago, Dropped by hand today; AniList's Reading is from last month: Dropped wins."""
    _, _, sync = modules()
    fake = FakeAniList(sync, monkeypatch, {MEDIA: {"status": "CURRENT", "progress": 1, "volumes": 0, "at": 1}})
    _connect(client)
    _wait_sync(client)
    fake.entries[MEDIA]["at"] = time.time()  # changed on AniList since (e.g. a note)
    time.sleep(0.01)
    client.patch(f"/api/series/{hana}", json={"reading_status": "dropped"})
    client.post(f"{API}/sync")
    _wait_sync(client)
    with SessionLocal() as db:
        assert db.get_one(Series, hana).reading_status == "dropped"
    assert fake.entries[MEDIA]["status"] == "DROPPED"


def test_every_text_is_translated():
    """Each text the plugin shows (t / MV.t / N_) is in bg, de and ja, none empty."""
    import re
    from pathlib import Path

    from app.i18n import parse_po

    folder = Path(__file__).resolve().parent.parent / "anilist_sync"
    found = set()
    for path in [*folder.glob("*.py"), *folder.glob("*.js"), *folder.glob("*.html")]:
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"""\b(?:t|N_)\(\s*(["'])((?:\\.|(?!\1).)+)\1""", text):
            found.add(m.group(2).replace("\\'", "'"))
    assert "Connect AniList" in found and len(found) > 25
    for lang in ("bg", "de", "ja"):
        entries = {e["id"]: e for e in parse_po((folder / "i18n" / f"{lang}.po").read_text(encoding="utf-8"))}
        missing = sorted(m for m in found if m not in entries)
        assert not missing, f"{lang}.po misses: {missing}"
        empty = [k for k, e in entries.items() if k and not any(s for s in (e.get("strs") or {}).values())]
        assert not empty, f"{lang}.po has empty: {empty}"


def test_a_wrong_token_and_disconnect(client, hana, monkeypatch):
    _, _, sync = modules()

    def refuse(token):
        raise sync.http.ProviderError("graphql.anilist.co answered 401", 401)

    monkeypatch.setattr(sync, "viewer", refuse)
    r = _connect(client, "bad")
    assert r.status_code == 400 and client.get(f"{API}/state").json()["connected"] is False
    assert client.post(f"{API}/sync").status_code == 400
    FakeAniList(sync, monkeypatch)
    _connect(client)
    _wait_sync(client)
    # a year later: the login ran out, the page offers Connect again
    with SessionLocal() as db:
        db.execute(sync.accounts.update().values(expires_at=time.time() - 1))
        db.commit()
    st = client.get(f"{API}/state").json()
    assert st["connected"] is False and st["expired"] is True
    client.post(f"{API}/disconnect")
    assert client.get(f"{API}/state").json()["expired"] is False
