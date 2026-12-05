"""Backup and sharing files ("packs"): Settings ▸ Backup & sharing.

A pack is one SQLite file (*.kanadepack) of one of two sorts:

* library pack: what Kanade worked out about one library (openings & endings, AMVs; more libraries can be added to
  LIBRARIES): which anime and theme each video is, song and artists, AMV descriptions, and optionally the For You
  analysis of every video. Nothing personal: no folder paths, likes, favourites, lists or liked-folder files.
  Meant to be shared: another user's Kanade fills in the videos they have too and skips the rest.
* taste pack: the user's own likes / dislikes, favourites and corrections, plus the analysis of the files in their
  liked folders, to move to another PC without analysing everything again.

Videos are matched by content, never by place: the scanner's fingerprint (size + SHA-1 of the first and last
64 KiB), else the exact file name and size. Anything in a pack that matches no video here is skipped and counted.
Imports only fill in: a correction or identification made here is never replaced (except that a person's manual
correction in a shared pack replaces an automatic guess here that was not an exact AnimeThemes file match).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path

from . import __version__, db, scanner, search
from .config import data_dir, resource_dir, settings

log = logging.getLogger("kanade.packs")

FORMAT = "kanade-pack"
VERSION = 1
EXT = ".kanadepack"
SHARED_SOURCE = "shared"          # video.match_source of identifications taken from a shared pack

PACK_SCHEMA = """
CREATE TABLE pack_meta(key TEXT PRIMARY KEY, value TEXT);
-- one row per video / file; role: library (a library video) | mine (an AMV only in liked folders) | liked (a file in
-- the liked openings folders). info: JSON, what is known about it (library packs).
CREATE TABLE item(id INTEGER PRIMARY KEY, library TEXT NOT NULL, role TEXT NOT NULL, fp TEXT, name TEXT NOT NULL,
                  size INTEGER NOT NULL, info TEXT);
CREATE TABLE anime(ref INTEGER PRIMARY KEY, info TEXT NOT NULL);
-- For You analysis (the engine's measurements) of an item
CREATE TABLE feat(item INTEGER PRIMARY KEY, model TEXT NOT NULL, audio BLOB, clap BLOB, visual BLOB, cuts REAL,
                  duration REAL, name TEXT, dsp TEXT, mood BLOB, sync TEXT);
-- taste packs: likes / dislikes and favourites, corrections of a video and of a series
CREATE TABLE mark(item INTEGER PRIMARY KEY, rating INTEGER, rating_at REAL, fav_at REAL);
CREATE TABLE fix(item INTEGER PRIMARY KEY, info TEXT NOT NULL);
CREATE TABLE anime_fix(ref INTEGER PRIMARY KEY, info TEXT NOT NULL);
"""
PACK_TABLES = ("pack_meta", "item", "anime", "feat", "mark", "fix", "anime_fix")

# the engine's results, kept as the engine writes them (features.db)
FEAT_SCHEMA = """
CREATE TABLE IF NOT EXISTS feat(kind TEXT NOT NULL, key TEXT NOT NULL, fp TEXT, model TEXT, audio BLOB, clap BLOB,
    visual BLOB, cuts REAL, duration REAL, name TEXT, at REAL, dsp TEXT, mood BLOB, PRIMARY KEY(kind, key));
CREATE TABLE IF NOT EXISTS amv_sync(key TEXT PRIMARY KEY, fp TEXT, sync TEXT, at REAL);
"""
# float16 vectors of the current models (MERT x4 layers, CLAP, SigLIP 2, AST classes); anything else is refused
BLOB_BYTES = {"audio": 3072, "clap": 1024, "visual": 1536, "mood": 1054}

ANIME_CORE = ("at_id", "at_slug", "mal_id", "anilist_id", "title_romaji", "title_english", "title_japanese",
              "synonyms", "year", "season", "format", "cover_url")
ANIME_EXTRA = ("title_mal", "genres", "tags", "content", "suggestive", "explicit", "dark", "relations")
AMV_FIELDS = ("amvnews_id", "title", "editor", "amv_type", "categories", "anime", "artist", "song", "community",
              "year", "date", "section", "contest", "page")


class PackError(Exception):
    """A pack that can't be used (not a pack, damaged, from a newer Kanade...). The message is for the user."""


# ----------------------------------------------------------------------------- libraries

class Library:
    """One library in packs. A future library (music, anime...) adds an entry to LIBRARIES with its own
    export_info / apply_info; matching, analysis and taste work the same for every library."""
    def __init__(self, key, label, feat_kind, model_file, model_var, sync=False):
        self.key, self.label, self.feat_kind, self.sync = key, label, feat_kind, sync
        self.model_file, self.model_var = model_file, model_var

    @property
    def model(self) -> str | None:
        """The engine's current model tag for this library (read from the engine's own source)."""
        return _model_tag(self.model_file, self.model_var)


LIBRARIES = {
    "theme": Library("theme", "Openings & endings", "lib", "kanade_analyzer.py", "MODEL_TAG"),
    "amv": Library("amv", "AMVs", "amv", "amv_engine.py", "AMV_MODEL_TAG", sync=True),
}
_tags: dict = {}


def _model_tag(file: str, var: str) -> str | None:
    if (file, var) not in _tags:
        try:
            src = (resource_dir() / "analyzer" / file).read_text(encoding="utf-8")
            m = re.search(rf'^{var}\s*=\s*"([^"]+)"', src, re.M)
            _tags[(file, var)] = m.group(1) if m else None
        except OSError:
            _tags[(file, var)] = None
    return _tags[(file, var)]


def library_counts() -> list[dict]:
    """The libraries that can be exported, with their size (for Settings)."""
    out = []
    for lib in LIBRARIES.values():
        n = db.q1("SELECT COUNT(*) n FROM video v LEFT JOIN amv_meta m ON m.video_id=v.id WHERE v.kind=? AND "
                  "v.missing=0 AND v.duplicate_of IS NULL AND COALESCE(m.origin,'library')='library'", (lib.key,))["n"]
        out.append({"key": lib.key, "label": lib.label, "videos": n})
    return out


# ----------------------------------------------------------------------------- small helpers

def _features_path() -> Path:
    return data_dir() / "features.db"


def _feat_db(create=False):
    p = _features_path()
    if not p.exists() and not create:
        return None
    c = sqlite3.connect(p, timeout=60)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=60000")
    if create:
        c.executescript(FEAT_SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(feat)")}
        for col, typ in (("clap", "BLOB"), ("dsp", "TEXT"), ("mood", "BLOB")):
            if col not in cols:
                c.execute(f"ALTER TABLE feat ADD COLUMN {col} {typ}")
        c.commit()
    return c


def _fp(size, mtime) -> str:
    return f"{size}:{int(mtime or 0)}"


def _jl(text, default):
    try:
        v = json.loads(text) if isinstance(text, str) else default
    except ValueError:
        return default
    return v if isinstance(v, type(default)) else default


def _int(x):
    return x if isinstance(x, int) and not isinstance(x, bool) and -2**53 < x < 2**53 else None


def _num(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 1e12 else None


def _text(x, limit=2000):
    return x[:limit] if isinstance(x, str) and x.strip() else None


def _new_pack(path: Path) -> tuple[sqlite3.Connection, Path]:
    tmp = path.with_name(path.name + ".part")
    try:
        tmp.unlink()
    except OSError:
        pass
    c = sqlite3.connect(tmp)
    c.execute("PRAGMA journal_mode=OFF")
    c.execute("PRAGMA synchronous=OFF")
    c.executescript(PACK_SCHEMA)
    return c, tmp


def _finish_pack(c, tmp: Path, path: Path, meta: dict):
    c.executemany("INSERT INTO pack_meta(key, value) VALUES(?,?)",
                  [(k, v if isinstance(v, str) else json.dumps(v)) for k, v in meta.items()])
    c.commit()
    c.execute("VACUUM")
    c.close()
    os.replace(tmp, path)


def _out_path(path: str) -> Path:
    p = Path(str(path or "").strip())
    if not p.name or not p.is_absolute():
        raise PackError("Choose where to save the file.")
    if p.suffix.lower() != EXT:
        p = p.with_name(p.name + EXT)
    if not p.parent.is_dir():
        raise PackError("That folder doesn't exist.")
    return p


def _anime_info(row) -> dict:
    d = {k: row[k] for k in ANIME_CORE + ANIME_EXTRA}
    for k in ("synonyms", "genres", "tags"):
        d[k] = _jl(d[k], [])
    for k in ("content", "relations"):
        d[k] = _jl(d[k], {})
    return d


def _export_anime(c, refs: set[int]):
    for i in range(0, len(refs), 500):
        chunk = sorted(refs)[i:i + 500]
        for r in db.q(f"SELECT * FROM anime WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            c.execute("INSERT INTO anime(ref, info) VALUES(?,?)", (r["id"], json.dumps(_anime_info(r), ensure_ascii=False)))


def _export_feats(c, lib: Library, items: dict[int, tuple]):
    """items: pack item id -> (engine key, local size:mtime). Only finished analysis by the current model, of the
    file as it is now."""
    fdb = _feat_db()
    if fdb is None or not lib.model or not items:
        return 0
    keys = {k: (iid, fp) for iid, (k, fp) in items.items()}
    sync = {}
    if lib.sync:
        try:
            sync = {k: (fp, s) for k, fp, s in fdb.execute("SELECT key, fp, sync FROM amv_sync")}
        except sqlite3.Error:
            sync = {}
    n = 0
    try:
        for key, fp, audio, clap, visual, cuts, dur, name, dsp, mood in fdb.execute(
                "SELECT key, fp, audio, clap, visual, cuts, duration, name, dsp, mood FROM feat WHERE kind=? AND model=? "
                "AND audio IS NOT NULL AND clap IS NOT NULL AND visual IS NOT NULL", (lib.feat_kind, lib.model)):
            hit = keys.get(key)
            if not hit or hit[1] != fp:
                continue
            s = None
            if lib.sync:
                if key not in sync or sync[key][0] != fp:
                    continue                 # an AMV counts as analysed only with its editing measurements
                s = sync[key][1]
            c.execute("INSERT INTO feat(item, model, audio, clap, visual, cuts, duration, name, dsp, mood, sync) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?)", (hit[0], lib.model, audio, clap, visual, cuts, dur, name, dsp, mood, s))
            n += 1
    finally:
        fdb.close()
    return n


# ----------------------------------------------------------------------------- export

def export_library(library: str, path: str, analysis: bool = True) -> dict:
    lib = LIBRARIES.get(library)
    if lib is None:
        raise PackError("Unknown library.")
    out = _out_path(path)
    c, tmp = _new_pack(out)
    try:
        refs, items, n_known = set(), {}, 0
        if library == "theme":
            rows = db.q("""SELECT v.id, v.fingerprint, v.filename, v.size, v.mtime, v.status, v.confidence, v.match_source,
                           vv.anime_id, vv.type, vv.number, vv.part, vv.version, vv.song_title, vv.artists, vv.episodes,
                           (o.anime_id IS NOT NULL) AS fixed
                           FROM video v JOIN v_video vv ON vv.id=v.id LEFT JOIN user_override o ON o.video_id=v.id
                           WHERE v.kind='theme' AND v.missing=0 AND v.duplicate_of IS NULL AND v.size IS NOT NULL""")
            for r in rows:
                info = None
                if r["anime_id"] and (r["status"] == "matched" or r["fixed"]):
                    info = {"anime": r["anime_id"], "type": r["type"], "number": r["number"], "part": r["part"] or "",
                            "version": r["version"], "song": r["song_title"], "artists": r["artists"],
                            "episodes": r["episodes"], "confidence": 1.0 if r["fixed"] else r["confidence"],
                            "manual": bool(r["fixed"] or r["match_source"] in ("manual", SHARED_SOURCE))}
                    refs.add(r["anime_id"])
                    n_known += 1
                iid = c.execute("INSERT INTO item(library, role, fp, name, size, info) VALUES('theme','library',?,?,?,?)",
                                (r["fingerprint"], r["filename"], r["size"],
                                 json.dumps(info, ensure_ascii=False) if info else None)).lastrowid
                items[iid] = (str(r["id"]), _fp(r["size"], r["mtime"]))
        elif library == "amv":
            rows = db.q("""SELECT v.id, v.fingerprint, v.filename, v.size, v.mtime, m.* FROM video v
                           JOIN amv_meta m ON m.video_id=v.id
                           WHERE v.kind='amv' AND v.missing=0 AND v.duplicate_of IS NULL AND m.origin='library'
                           AND v.size IS NOT NULL""")
            for r in rows:
                info = {k: r[k] for k in AMV_FIELDS}
                info["categories"] = _jl(info["categories"], [])
                info["anime"] = _jl(info["anime"], [])
                ids = [i for i in _jl(r["anime_ids"], []) if isinstance(i, int)]
                info["anime_refs"] = ids
                refs.update(ids)
                n_known += 1
                iid = c.execute("INSERT INTO item(library, role, fp, name, size, info) VALUES('amv','library',?,?,?,?)",
                                (r["fingerprint"], r["filename"], r["size"], json.dumps(info, ensure_ascii=False))).lastrowid
                items[iid] = (str(r["id"]), _fp(r["size"], r["mtime"]))
        _export_anime(c, refs)
        n_feat = _export_feats(c, lib, items) if analysis else 0
        meta = {"format": FORMAT, "version": str(VERSION), "pack": "library", "libraries": [library],
                "created_at": str(int(time.time())), "app_version": __version__,
                "models": {library: lib.model} if n_feat else {},
                "counts": {"videos": len(items), "identified": n_known, "analysed": n_feat, "series": len(refs)}}
        _finish_pack(c, tmp, out, meta)
    except BaseException:
        c.close()
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return {"path": str(out), "videos": len(items), "identified": n_known, "analysed": n_feat,
            "bytes": out.stat().st_size}


def _taste_files() -> list[tuple[str, str, int, float]]:
    """Files in the liked openings folders: (path, name, size, mtime), as the engine lists them."""
    from .tastematch import VIDEO_EXTS
    out = []
    for folder in settings().get("taste_folders") or []:
        if not isinstance(folder, str) or not os.path.isdir(folder):
            continue
        for dp, _, fs in os.walk(folder):
            for f in fs:
                if os.path.splitext(f)[1].lower() in VIDEO_EXTS:
                    p = os.path.join(dp, f)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    out.append((p, f, st.st_size, st.st_mtime))
    return out


def export_taste(path: str) -> dict:
    out = _out_path(path)
    c, tmp = _new_pack(out)
    try:
        rows = db.q("""SELECT v.id, v.kind, v.fingerprint, v.filename, v.size, v.mtime, m.origin,
                       r.value AS rating, r.at AS rating_at, f.added_at AS fav_at, (o.video_id IS NOT NULL) AS fixed
                       FROM video v LEFT JOIN amv_meta m ON m.video_id=v.id LEFT JOIN rating r ON r.video_id=v.id
                       LEFT JOIN favorite f ON f.video_id=v.id LEFT JOIN user_override o ON o.video_id=v.id
                       WHERE v.size IS NOT NULL AND (r.video_id IS NOT NULL OR f.video_id IS NOT NULL
                       OR o.video_id IS NOT NULL OR (v.kind='amv' AND m.origin='mine' AND v.missing=0))""")
        item_of, by_lib, counts = {}, {k: {} for k in LIBRARIES}, {"likes": 0, "dislikes": 0, "favourites": 0, "corrections": 0}
        for r in rows:
            if r["kind"] not in LIBRARIES:
                continue
            role = "mine" if r["origin"] == "mine" else "library"
            iid = c.execute("INSERT INTO item(library, role, fp, name, size) VALUES(?,?,?,?,?)",
                            (r["kind"], role, r["fingerprint"], r["filename"], r["size"])).lastrowid
            item_of[r["id"]] = iid
            if role == "mine":
                by_lib[r["kind"]][iid] = (str(r["id"]), _fp(r["size"], r["mtime"]))
            if r["rating"] or r["fav_at"] is not None:
                c.execute("INSERT INTO mark(item, rating, rating_at, fav_at) VALUES(?,?,?,?)",
                          (iid, r["rating"], r["rating_at"], r["fav_at"]))
                counts["likes"] += r["rating"] == 1
                counts["dislikes"] += r["rating"] == -1
                counts["favourites"] += r["fav_at"] is not None
        refs = set()
        for o in db.q("SELECT * FROM user_override"):
            if o["video_id"] in item_of:
                info = {k: o[k] for k in ("type", "number", "version", "year", "song_title", "artists")}
                info["anime"] = o["anime_id"]
                if o["anime_id"]:
                    refs.add(o["anime_id"])
                c.execute("INSERT INTO fix(item, info) VALUES(?,?)", (item_of[o["video_id"]], json.dumps(info, ensure_ascii=False)))
                counts["corrections"] += 1
        for o in db.q("SELECT * FROM anime_override"):
            info = {k: o[k] for k in ("title_romaji", "title_english", "title_japanese", "year", "season")}
            c.execute("INSERT INTO anime_fix(ref, info) VALUES(?,?)", (o["anime_id"], json.dumps(info, ensure_ascii=False)))
            refs.add(o["anime_id"])
            counts["corrections"] += 1
        _export_anime(c, refs)
        # the liked openings folders: their analysis is most of what For You learned from
        liked = {}
        theme = LIBRARIES["theme"]
        fdb = _feat_db()
        done = {}
        if fdb is not None and theme.model:
            try:
                done = {k: fp for k, fp in fdb.execute("SELECT key, fp FROM feat WHERE kind='taste' AND model=? AND audio "
                                                       "IS NOT NULL AND clap IS NOT NULL AND visual IS NOT NULL", (theme.model,))}
            finally:
                fdb.close()
        for p, name, size, mtime in _taste_files():
            if done.get(p) != _fp(size, mtime):
                continue
            try:
                fp = scanner.fingerprint(p, size)
            except OSError:
                continue
            iid = c.execute("INSERT INTO item(library, role, fp, name, size) VALUES('theme','liked',?,?,?)",
                            (fp, name, size)).lastrowid
            liked[iid] = (p, _fp(size, mtime))
        n_feat = _export_feats(c, _TasteKind(theme), liked)
        for key, lib in LIBRARIES.items():
            n_feat += _export_feats(c, lib, by_lib[key])
        counts["analysed"] = n_feat
        meta = {"format": FORMAT, "version": str(VERSION), "pack": "taste", "libraries": list(LIBRARIES),
                "created_at": str(int(time.time())), "app_version": __version__,
                "models": {k: lib.model for k, lib in LIBRARIES.items()}, "counts": counts}
        _finish_pack(c, tmp, out, meta)
    except BaseException:
        c.close()
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return {"path": str(out), **counts, "bytes": out.stat().st_size}


class _TasteKind:
    """The liked openings files: analysed by the openings model, stored by the engine under kind 'taste'."""
    def __init__(self, lib: Library):
        self.key, self.feat_kind, self.sync, self.model = lib.key, "taste", False, lib.model


# ----------------------------------------------------------------------------- reading a pack

def _open_pack(path: str) -> tuple[sqlite3.Connection, dict]:
    p = Path(str(path or "").strip())
    if not p.is_file():
        raise PackError("File not found.")
    try:
        c = sqlite3.connect(f"{p.as_uri()}?mode=ro", uri=True)
        c.execute("PRAGMA trusted_schema=OFF")
        c.execute("PRAGMA query_only=ON")
        kinds = {n: t for n, t in c.execute("SELECT name, type FROM sqlite_master")}
    except sqlite3.Error:
        raise PackError("This isn't a Kanade backup or library file.")
    if any(kinds.get(t) != "table" for t in PACK_TABLES):
        c.close()
        raise PackError("This isn't a Kanade backup or library file.")
    try:
        meta = {k: v for k, v in c.execute("SELECT key, value FROM pack_meta") if isinstance(k, str)}
    except sqlite3.Error:
        c.close()
        raise PackError("The file is damaged.")
    if meta.get("format") != FORMAT:
        c.close()
        raise PackError("This isn't a Kanade backup or library file.")
    try:
        ver = int(meta.get("version") or 0)
    except ValueError:
        ver = 0
    if ver > VERSION:
        c.close()
        raise PackError("This file was made by a newer version of Kanade. Update Kanade to import it.")
    if ver < 1 or meta.get("pack") not in ("library", "taste"):
        c.close()
        raise PackError("The file is damaged.")
    for k in ("libraries", "models", "counts"):
        meta[k] = _jl(meta.get(k), [] if k == "libraries" else {})
    return c, meta


class _Matcher:
    """Finds this PC's videos for pack items: same content (fingerprint), else the same file name and size."""
    def __init__(self):
        self.by_fp, self.by_name = {}, {}
        for r in db.q("SELECT id, kind, fingerprint, filename, size FROM video WHERE missing=0"):
            if r["fingerprint"]:
                self.by_fp.setdefault((r["kind"], r["fingerprint"]), []).append(r["id"])
            self.by_name.setdefault((r["kind"], (r["filename"] or "").lower(), r["size"]), []).append(r["id"])
        self._liked = None

    def videos(self, library, fp, name, size) -> list[int]:
        if isinstance(fp, str) and (library, fp) in self.by_fp:
            return self.by_fp[(library, fp)]
        if isinstance(name, str) and isinstance(size, int):
            return self.by_name.get((library, name.lower(), size), [])
        return []

    def liked(self, fp, name, size):
        """A file in this PC's liked openings folders: (path, size:mtime) or None."""
        if self._liked is None:
            self._liked = {}
            for p, n, s, m in _taste_files():
                self._liked.setdefault(s, []).append((p, n, m))
        cands = self._liked.get(size) if isinstance(size, int) else None
        if not cands:
            return None
        same = [c for c in cands if isinstance(name, str) and c[1].lower() == name.lower()]
        if len(same) == 1:
            return same[0][0], _fp(size, same[0][2])
        for p, _, m in cands:                       # renamed here: compare the content
            try:
                if isinstance(fp, str) and scanner.fingerprint(p, size) == fp:
                    return p, _fp(size, m)
            except OSError:
                continue
        return None


def inspect(path: str) -> dict:
    """What a pack holds and how much of it matches this PC (shown before importing)."""
    c, meta = _open_pack(path)
    try:
        m = _Matcher()
        found = total = liked_found = liked_total = 0
        for library, role, fp, name, size in c.execute("SELECT library, role, fp, name, size FROM item"):
            if role == "liked":
                liked_total += 1
                continue
            if library not in LIBRARIES:
                continue
            total += 1
            found += bool(m.videos(library, fp, name, size))
        n_feat = c.execute("SELECT COUNT(*) FROM feat").fetchone()[0]
        if meta["pack"] == "taste" and liked_total:
            for fp, name, size in c.execute("SELECT fp, name, size FROM item WHERE role='liked'"):
                liked_found += m.liked(fp, name, size) is not None
        unknown = [x for x in meta["libraries"] if x not in LIBRARIES]
        return {"pack": meta["pack"], "libraries": [x for x in meta["libraries"] if x in LIBRARIES],
                "labels": [LIBRARIES[x].label for x in meta["libraries"] if x in LIBRARIES],
                "unknown_libraries": unknown, "created_at": _int(_jl(meta.get("created_at"), 0)) or 0,
                "app_version": str(meta.get("app_version") or "")[:20], "counts": meta["counts"],
                "videos": total, "found": found, "liked": liked_total, "liked_found": liked_found, "analysis": n_feat,
                "analysis_usable": n_feat and all(LIBRARIES[k].model == v for k, v in meta["models"].items()
                                                  if k in LIBRARIES)}
    finally:
        c.close()


# ----------------------------------------------------------------------------- import

def _anime_target(c, info: dict) -> int | None:
    """This PC's anime row for a pack anime (found by AnimeThemes / MyAnimeList / AniList id, else created)."""
    from .matcher import upsert_anime
    s = {k: info.get(k) for k in ANIME_CORE}
    for k in ("at_id", "mal_id", "anilist_id", "year"):
        s[k] = _int(s[k])
    for k in ("at_slug", "title_romaji", "title_english", "title_japanese", "season", "format", "cover_url"):
        s[k] = _text(s[k], 500)
    if s["cover_url"] and not s["cover_url"].startswith("https://"):
        s["cover_url"] = None
    s["synonyms"] = [x[:300] for x in (s["synonyms"] if isinstance(s["synonyms"], list) else []) if isinstance(x, str)][:50]
    if not s["title_romaji"]:
        return None
    if not (s["at_id"] or s["mal_id"] or s["anilist_id"]):
        # a series added by hand (a game, a visual novel...): the same title, else a new entry
        r = c.execute("SELECT id FROM anime WHERE at_id IS NULL AND mal_id IS NULL AND anilist_id IS NULL AND "
                      "title_romaji=? COLLATE NOCASE", (s["title_romaji"],)).fetchone()
        aid = r[0] if r else upsert_anime(c, s, "manual")
    else:
        aid = upsert_anime(c, s, "animethemes" if s["at_id"] else "anilist" if s["anilist_id"] else "jikan")
    # fill in what this PC doesn't have yet (genres, content notes, relations, MyAnimeList title)
    a = c.execute("SELECT title_mal, genres, tags, content, relations FROM anime WHERE id=?", (aid,)).fetchone()
    now = time.time()
    if not a["title_mal"] and _text(info.get("title_mal"), 500):
        c.execute("UPDATE anime SET title_mal=? WHERE id=?", (info["title_mal"][:500], aid))
    g, t = info.get("genres"), info.get("tags")
    if a["genres"] in (None, "[]") and isinstance(g, list) and g:
        c.execute("UPDATE anime SET genres=?, tags=?, genres_at=? WHERE id=?",
                  (json.dumps([x for x in g if isinstance(x, str)][:100], ensure_ascii=False),
                   json.dumps([x for x in (t if isinstance(t, list) else []) if isinstance(x, (str, dict))][:300], ensure_ascii=False),
                   now, aid))
    if a["content"] in (None, "{}") and isinstance(info.get("content"), dict) and info["content"]:
        c.execute("UPDATE anime SET content=?, suggestive=?, explicit=?, dark=?, content_at=? WHERE id=?",
                  (json.dumps(info["content"], ensure_ascii=False)[:20000], 1 if info.get("suggestive") else 0,
                   1 if info.get("explicit") else 0, 1 if info.get("dark") else 0, now, aid))
    if a["relations"] in (None, "{}") and isinstance(info.get("relations"), dict) and info["relations"]:
        c.execute("UPDATE anime SET relations=?, relations_at=? WHERE id=?",
                  (json.dumps(info["relations"], ensure_ascii=False)[:50000], now, aid))
    return aid


def _existing_anime(c, info: dict) -> int | None:
    for col in ("at_id", "mal_id", "anilist_id"):
        v = _int(info.get(col))
        if v:
            r = c.execute(f"SELECT id FROM anime WHERE {col}=?", (v,)).fetchone()
            if r:
                return r[0]
    title = _text(info.get("title_romaji"), 500)
    if title and not any(_int(info.get(k)) for k in ("at_id", "mal_id", "anilist_id")):
        r = c.execute("SELECT id FROM anime WHERE at_id IS NULL AND mal_id IS NULL AND anilist_id IS NULL AND "
                      "title_romaji=? COLLATE NOCASE", (title,)).fetchone()
        if r:
            return r[0]
    return None


def _valid_feat(row) -> bool:
    _, _, audio, clap, visual, cuts, dur, name, dsp, mood, sync = row
    for col, val in (("audio", audio), ("clap", clap), ("visual", visual)):
        if not isinstance(val, bytes) or len(val) != BLOB_BYTES[col]:
            return False
    if mood is not None and (not isinstance(mood, bytes) or len(mood) != BLOB_BYTES["mood"]):
        return False
    if cuts is not None and _num(cuts) is None or dur is not None and _num(dur) is None:
        return False
    for js in (dsp, sync):
        if js is not None:
            d = _jl(js, {})
            if not d or len(js) > 4000 or not all(isinstance(v, (int, float)) for v in d.values()):
                return False
    return True


def import_pack(path: str, engine=None) -> dict:
    """Import a pack. engine: the For You engine runner (paused while analysis is written)."""
    c, meta = _open_pack(path)
    try:
        return _import(c, meta, engine)
    finally:
        c.close()


def _import(pc, meta, engine) -> dict:
    taste = meta["pack"] == "taste"
    m = _Matcher()
    res = {"pack": meta["pack"], "videos": 0, "found": 0, "skipped": 0, "identified": 0, "described": 0,
           "likes": 0, "favourites": 0, "corrections": 0, "analysis": 0, "liked_found": 0, "liked": 0, "bad": 0}
    targets: dict[int, list[int]] = {}        # pack item -> this PC's video ids
    liked: dict[int, tuple] = {}              # pack item -> (liked file path, size:mtime)
    lib_of: dict[int, str] = {}
    changed: set[int] = set()
    anime_rows = {}
    for ref, info in pc.execute("SELECT ref, info FROM anime"):
        d = _jl(info, {})
        if _int(ref) is not None and d:
            anime_rows[ref] = d
    anime_map: dict[int, int | None] = {}

    def anime_for(c, ref, create=True):
        if ref not in anime_rows:
            return None
        if ref not in anime_map or (anime_map[ref] is None and create):
            try:
                anime_map[ref] = _anime_target(c, anime_rows[ref]) if create else _existing_anime(c, anime_rows[ref])
            except (sqlite3.Error, TypeError, ValueError, KeyError) as e:
                log.info("pack anime %s skipped: %s", ref, e)
                anime_map[ref] = None
        return anime_map[ref]

    from .matcher import get_or_create_theme
    from . import amv as amv_mod
    with db.tx() as c:
        for iid, library, role, fp, name, size, info in pc.execute(
                "SELECT id, library, role, fp, name, size, info FROM item"):
            if role == "liked":
                res["liked"] += 1
                hit = m.liked(fp, name, size) if taste else None
                if hit:
                    liked[iid] = hit
                    res["liked_found"] += 1
                continue
            res["videos"] += 1
            if library not in LIBRARIES:
                res["skipped"] += 1
                continue
            ids = m.videos(library, fp, name, size)
            if not ids:
                res["skipped"] += 1
                continue
            res["found"] += 1
            targets[iid], lib_of[iid] = ids, library
            d = _jl(info, {}) if info else {}
            if taste or not d:
                continue
            try:
                if library == "theme":
                    res["identified"] += _apply_theme(c, ids, d, anime_for, get_or_create_theme, changed)
                elif library == "amv":
                    res["described"] += _apply_amv(c, ids, d, anime_for, amv_mod.META_V, changed)
            except (sqlite3.Error, TypeError, ValueError, KeyError) as e:
                res["bad"] += 1
                log.info("pack item %s skipped: %s", iid, e)
        if taste:
            _apply_taste(pc, c, targets, anime_for, res, changed)
    # the analysis (features.db, written by the engine: paused meanwhile)
    if pc.execute("SELECT 1 FROM feat LIMIT 1").fetchone() and (targets or liked):
        res["analysis"] = _import_feats(pc, meta, targets, lib_of, liked, engine, res)
    if changed:
        try:
            search.reindex(sorted(changed))
        except Exception:
            log.exception("search index update after import failed")
    return res


def _apply_theme(c, ids, d, anime_for, get_or_create_theme, changed) -> int:
    ref = _int(d.get("anime"))
    typ = d.get("type") if d.get("type") in ("OP", "ED") else None
    if ref is None or typ is None:
        return 0
    n = 0
    for vid in ids:
        v = c.execute("SELECT v.status, v.match_source, (o.anime_id IS NOT NULL) AS fixed FROM video v "
                      "LEFT JOIN user_override o ON o.video_id=v.id WHERE v.id=?", (vid,)).fetchone()
        if v is None or v["fixed"]:
            continue                              # the user's own correction here always wins
        if v["status"] == "matched" and not (d.get("manual") and v["match_source"] not in ("animethemes", "manual")):
            continue                              # identified here already (a person's correction beats a guess)
        aid = anime_for(c, ref)
        if not aid:
            continue
        num = _int(d.get("number")) or 1
        ver = _int(d.get("version")) or 1
        part = d.get("part") if isinstance(d.get("part"), str) and len(d.get("part")) <= 3 else ""
        tid = get_or_create_theme(c, aid, typ, num, part, ver, _text(d.get("song"), 500), _text(d.get("artists"), 1000),
                                  _text(d.get("episodes"), 200))
        conf = _num(d.get("confidence"))
        c.execute("UPDATE video SET anime_id=?, theme_id=?, match_source=?, confidence=?, status='matched', suggestion=NULL "
                  "WHERE id=?", (aid, tid, SHARED_SOURCE, min(1.0, max(0.0, conf)) if conf is not None else 0.9, vid))
        changed.add(vid)
        n += 1
    return n


def _apply_amv(c, ids, d, anime_for, meta_v, changed) -> int:
    """An AMV description, for AMVs that have none from an amvnews listing here."""
    n = 0
    for vid in ids:
        r = c.execute("SELECT amvnews_id FROM amv_meta WHERE video_id=?", (vid,)).fetchone()
        if r is None or r["amvnews_id"] is not None or _int(d.get("amvnews_id")) is None:
            continue
        cats = [x[:60] for x in d.get("categories") or [] if isinstance(x, str)][:30] if isinstance(d.get("categories"), list) else []
        names = [x[:300] for x in d.get("anime") or [] if isinstance(x, str)][:60] if isinstance(d.get("anime"), list) else []
        refs = d.get("anime_refs") if isinstance(d.get("anime_refs"), list) else []
        aids = [a for a in (anime_for(c, _int(x), create=False) for x in refs[:60]) if a]
        typ = d.get("amv_type") if isinstance(d.get("amv_type"), str) and len(d.get("amv_type")) <= 8 else "AMV"
        c.execute("""UPDATE amv_meta SET amvnews_id=?, title=COALESCE(?, title), editor=COALESCE(?, editor), amv_type=?,
                     categories=?, anime=?, anime_ids=?, artist=COALESCE(?, artist), song=COALESCE(?, song), community=?,
                     year=COALESCE(?, year), date=?, section=COALESCE(?, section), contest=?, page=?, meta_v=? WHERE video_id=?""",
                  (_int(d["amvnews_id"]), _text(d.get("title"), 500), _text(d.get("editor"), 300), typ,
                   json.dumps(cats, ensure_ascii=False), json.dumps(names, ensure_ascii=False), json.dumps(aids),
                   _text(d.get("artist"), 1000), _text(d.get("song"), 1000), _num(d.get("community")), _int(d.get("year")),
                   _text(d.get("date"), 40), _text(d.get("section"), 40), _text(d.get("contest"), 300),
                   _text(d.get("page"), 500) if str(d.get("page") or "").startswith("https://") else None, meta_v, vid))
        changed.add(vid)
        n += 1
    return n


def _apply_taste(pc, c, targets, anime_for, res, changed):
    for iid, rating, rating_at, fav_at in pc.execute("SELECT item, rating, rating_at, fav_at FROM mark"):
        for vid in targets.get(iid, []):
            if rating in (1, -1):
                at = _num(rating_at) or time.time()
                cur = c.execute("SELECT at FROM rating WHERE video_id=?", (vid,)).fetchone()
                if cur is None or cur[0] < at:          # the newer opinion wins
                    c.execute("INSERT INTO rating(video_id, value, at) VALUES(?,?,?) ON CONFLICT(video_id) DO UPDATE "
                              "SET value=excluded.value, at=excluded.at", (vid, rating, at))
                    res["likes"] += 1
            if fav_at is not None:
                if c.execute("INSERT OR IGNORE INTO favorite(video_id, added_at) VALUES(?,?)",
                             (vid, _num(fav_at) or time.time())).rowcount:
                    res["favourites"] += 1
    for iid, info in pc.execute("SELECT item, info FROM fix"):
        d = _jl(info, {})
        for vid in targets.get(iid, []):
            if not d or c.execute("SELECT 1 FROM user_override WHERE video_id=?", (vid,)).fetchone():
                continue                                # a correction made here stays
            ref = _int(d.get("anime"))
            aid = anime_for(c, ref) if ref is not None else None
            if ref is not None and not aid:
                continue
            typ = d.get("type") if d.get("type") in ("OP", "ED") else None
            c.execute("INSERT INTO user_override(video_id, anime_id, type, number, version, year, song_title, artists, "
                      "updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                      (vid, aid, typ, _int(d.get("number")), _int(d.get("version")), _int(d.get("year")),
                       _text(d.get("song_title"), 500), _text(d.get("artists"), 1000), time.time()))
            changed.add(vid)
            res["corrections"] += 1
    for ref, info in pc.execute("SELECT ref, info FROM anime_fix"):
        d = _jl(info, {})
        aid = anime_for(c, _int(ref), create=False)
        if not d or not aid or c.execute("SELECT 1 FROM anime_override WHERE anime_id=?", (aid,)).fetchone():
            continue
        c.execute("INSERT INTO anime_override(anime_id, title_romaji, title_english, title_japanese, year, season, "
                  "updated_at) VALUES(?,?,?,?,?,?,?)",
                  (aid, _text(d.get("title_romaji"), 500), _text(d.get("title_english"), 500),
                   _text(d.get("title_japanese"), 500), _int(d.get("year")), _text(d.get("season"), 20), time.time()))
        changed.update(r[0] for r in c.execute("SELECT id FROM video WHERE anime_id=?", (aid,)))
        res["corrections"] += 1


def _import_feats(pc, meta, targets, lib_of, liked, engine, res) -> int:
    models = meta["models"] if isinstance(meta["models"], dict) else {}
    usable = {k for k, lib in LIBRARIES.items() if lib.model and models.get(k) == lib.model}
    if not usable:
        res["analysis_note"] = "made with other AI models, so it was skipped (your videos are analysed as usual)"
        return 0
    # this PC's files: engine key and size:mtime
    vids = {v for ids in targets.values() for v in ids}
    local = {}
    for i in range(0, len(vids), 500):
        chunk = sorted(vids)[i:i + 500]
        for r in db.q(f"SELECT id, size, mtime FROM video WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            local[r["id"]] = _fp(r["size"], r["mtime"])
    if engine is not None and not engine.pause():
        res["analysis_note"] = "the For You engine was busy, so the analysis was not imported; import again later"
        return 0
    n = 0
    try:
        fdb = _feat_db(create=True)
        try:
            have = {(k, key): fp for k, key, fp in fdb.execute(
                "SELECT kind, key, fp FROM feat WHERE audio IS NOT NULL AND clap IS NOT NULL AND visual IS NOT NULL AND "
                "model IN (%s)" % ",".join("?" * len(usable)), [LIBRARIES[k].model for k in usable])}
            now = time.time()
            for row in pc.execute("SELECT item, model, audio, clap, visual, cuts, duration, name, dsp, mood, sync FROM feat"):
                iid = row[0]
                if not _valid_feat(row):
                    res["bad"] += 1
                    continue
                writes = []
                if iid in liked and "theme" in usable and row[1] == LIBRARIES["theme"].model:
                    writes.append(("taste", liked[iid][0], liked[iid][1], False))
                elif iid in targets and lib_of.get(iid) in usable and row[1] == LIBRARIES[lib_of[iid]].model:
                    lib = LIBRARIES[lib_of[iid]]
                    if lib.sync and not row[10]:
                        continue
                    writes += [(lib.feat_kind, str(v), local[v], lib.sync) for v in targets[iid] if v in local]
                for kind, key, fp, sync in writes:
                    if have.get((kind, key)) == fp:
                        continue                         # analysed here already
                    name = _text(row[7], 300)
                    fdb.execute("INSERT INTO feat(kind,key,fp,model,audio,clap,visual,cuts,duration,name,at,dsp,mood) "
                                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET fp=excluded.fp, "
                                "model=excluded.model, audio=excluded.audio, clap=excluded.clap, visual=excluded.visual, "
                                "cuts=excluded.cuts, duration=excluded.duration, name=excluded.name, at=excluded.at, "
                                "dsp=excluded.dsp, mood=excluded.mood",
                                (kind, key, fp, row[1], row[2], row[3], row[4], row[5], row[6], name, now, row[8], row[9]))
                    if sync:
                        fdb.execute("INSERT INTO amv_sync(key, fp, sync, at) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE "
                                    "SET fp=excluded.fp, sync=excluded.sync, at=excluded.at", (key, fp, row[10], now))
                    n += 1
            fdb.commit()
        finally:
            fdb.close()
    finally:
        if engine is not None:
            engine.resume()
    return n
