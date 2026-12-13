# AniList sync for MangaVibe

A [MangaVibe](https://github.com/ivokolarov0/manga-vibe) plugin that keeps your AniList manga list in
step with what you read: your **reading status** and the **chapters** (and volumes) you've read go to
AniList, and **Sync all** brings what you changed on AniList back. With Accounts on, everyone connects
their own AniList.

## What it does

**While you read**, every few minutes, whatever changed in MangaVibe is sent to AniList (a page turn
alone sends nothing until then):

| In MangaVibe | On AniList |
|---|---|
| Reading | **Reading**, with the furthest chapter you finished as progress |
| Completed, and the series has **ended** (or you set Completed by hand) | **Completed** |
| finished every book you have, but the series is **still coming out** | stays **Reading** |
| On hold / Dropped / Plan to read | **Paused** / **Dropped** / **Planning** |
| Unread | nothing is sent |

Progress on AniList never goes back: reading an earlier chapter again doesn't lower it, and a series
that's Completed on AniList isn't set back to Reading by itself.

**Sync all** (Settings → AniList, and right after you connect) reads your whole AniList manga list and
matches it to your series by their AniList id. For a series that differs, **When they differ** decides:

- **Newest change** (the default): whichever side changed last.
- **AniList**: AniList's status and progress come here: the chapters up to its progress are marked read
  (never unread), and the status is set.
- **MangaVibe**: what you have here is sent.

Series need an AniList id: they get one when MangaVibe matches their metadata with AniList (most are).
Entries on AniList that aren't in your library are counted in the result and left alone.

## Set up (once, by the owner)

1. Install the plugin (below) and open **Settings → Plugins → AniList sync**. It shows the
   **redirect URL**, e.g. `https://manga.example.com/api/plugins/anilist-sync/api/callback`.
2. On [anilist.co/settings/developer](https://anilist.co/settings/developer), press **Create new client**:
   any name, and that redirect URL. Save.
3. Copy the client's **ID** (a number) into the plugin's **AniList Client ID** setting. No secret is
   needed: AniList gives the browser the login directly.

MangaVibe has to be opened at the address in the redirect URL (the one you use in the browser).

## Connect (each person)

**Settings → AniList → Connect AniList**, then **Authorize** on AniList. You come back to the same page,
connected, and a first Sync all runs. The login lasts a year; the page says until when. **Disconnect**
stops the sync; your AniList list and your reading here stay as they are.

## Install

The plugin is the `anilist_sync/` folder. Copy it into MangaVibe's data folder as `plugins/anilist_sync/`:

1. Download this repo (**Code → Download ZIP**, or the newest release's source zip) and unpack it.
2. Copy the `anilist_sync` folder into the `plugins` folder of your data folder:
   `docker/mangavibe/plugins/anilist_sync` on a Synology, or `plugins/anilist_sync` inside the folder
   you mounted as `/data` (create `plugins` if it isn't there).
3. In MangaVibe: **Settings → Plugins → Reload plugins** (or restart the app).

Needs MangaVibe with **Plugin API 62** or newer. It speaks English, Bulgarian, German and Japanese.

**Updating:** MangaVibe offers a new version in **Settings → Plugins** when one is released. Or copy the
`anilist_sync/` folder from the newest release's source zip. Your logins are kept.

- **To publish a version:** raise `version` in `anilist_sync/__init__.py`, push it, then create a release
  tagged `v<version>` (e.g. `gh release create v1.1.0 --generate-notes`).

## Tests

With a MangaVibe checkout next to this repo (`../manga-vibe`, or set `MANGAVIBE_DIR`):

    ..\manga-vibe\.venv\Scripts\python -m pytest        (Windows)
    ../manga-vibe/.venv/bin/python -m pytest              (Linux/macOS)

AniList is replaced by fakes in the tests; nothing is sent to it.

## What it keeps

Each account's AniList login (a token), its choice for **When they differ**, the last sync's result,
and for each series what was last sent to or seen on AniList (so only changes are sent), in two tables
of its own in MangaVibe's database. Disconnecting removes them; so does removing the account.

## Licence

MIT. AniList is a trademark of its owners; this plugin isn't made or endorsed by AniList.
