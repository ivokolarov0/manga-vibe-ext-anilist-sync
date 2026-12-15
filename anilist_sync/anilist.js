/* AniList sync (see __init__.py): Settings → AniList (#/settings/anilist, each account's own): connect,
   Sync all, which side wins, disconnect. Uses window.MangaVibe; the words: MV.t(). */
MangaVibe.onStart(() => {
  const MV = MangaVibe, ID = "anilist-sync", API = "/api/plugins/anilist-sync/api";

  Alpine.data("anilistPage", () => ({
    st: null, busy: false, timer: null,
    init() {
      this.$watch("section", (v) => (v === "anilist" ? this.load() : clearTimeout(this.timer)));
      if (this.section === "anilist") this.load();
    },
    async load() {
      clearTimeout(this.timer);
      try {
        this.st = await MV.api(`${API}/state`);
      } catch (e) {
        MV.toast(e.message, 5000, "error");
        return;
      }
      // while a sync runs, look again in a moment
      if (this.st.running && this.section === "anilist") this.timer = setTimeout(() => this.load(), 3000);
    },
    // Connect: the server opens a login for this account; this tab keeps its nonce for the way back
    async connect() {
      try {
        const r = await MV.api(`${API}/login`, { method: "POST" });
        try { sessionStorage.setItem("anilist-login", r.nonce); } catch {}
        location.href = r.url;
      } catch (e) {
        MV.toast(e.message, 5000, "error");
      }
    },
    async syncNow() {
      this.busy = true;
      try {
        await MV.api(`${API}/sync`, { method: "POST" });
        MV.toast(MV.t("Sync started"));
      } catch (e) {
        MV.toast(e.message, 5000, "error");
      }
      this.busy = false;
      this.load();
    },
    async setWins(v) {
      try {
        await MV.api(`${API}/wins`, { method: "PUT", body: { wins: v } });
        this.st.wins = v;
      } catch (e) {
        MV.toast(e.message, 5000, "error");
      }
    },
    async disconnect() {
      const ok = await MV.confirm({ title: MV.t("Disconnect AniList?"),
        text: MV.t("Nothing is sent to AniList any more. Your list there and your reading here stay as they are."),
        confirm: MV.t("Disconnect"), danger: true });
      if (!ok) return;
      await MV.api(`${API}/disconnect`, { method: "POST" });
      this.load();
    },
    get expires() {
      if (!this.st?.expires_at) return "";
      return new Date(this.st.expires_at * 1000).toLocaleDateString(document.documentElement.lang || undefined,
        { day: "numeric", month: "long", year: "numeric" });
    },
    get lastSync() {
      const r = this.st?.last_sync;
      if (!r) return "";
      const when = new Date(r.at * 1000).toLocaleString(document.documentElement.lang || undefined,
        { dateStyle: "medium", timeStyle: "short" });
      if (r.error) return MV.t("Last sync {when} failed: {error}", { when, error: MV.t(r.error) });
      const text = MV.t("Last sync {when}: {pulled} changed here, {pushed} sent to AniList, {skipped} on AniList but not in the library",
        { when, pulled: MV.fmtNum(r.pulled), pushed: MV.fmtNum(r.pushed), skipped: MV.fmtNum(r.skipped) });
      return r.failed ? `${text} · ${MV.t("{n} not synced (AniList refused them)", { n: MV.fmtNum(r.failed) })}` : text;
    },
  }));

  MV.on(ID, "start", () => {
    const nav = Alpine.store("app").settingsNav, reader = nav.findIndex(([k]) => k === "reader");
    // Settings → My reading (Plugin API 64: a page's category; an older MangaVibe ignores it, Plugins there)
    MV.settingsPage(ID, "anilist", MV.t("AniList"), "refresh", reader < 0 ? Infinity : reader + 1,
      { personal: true, category: "reading" });
  });
});
