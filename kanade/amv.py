"""AMVs (anime music videos): their own library next to the openings and endings.

Two sources, both strictly read-only:
  * the AMV folder (Settings > AMVs): every video in it is an AMV. When the folder is an amvnews.ru archive, its
    listing (txt/logs_result.txt: title, categories, anime, music, community rating, date) describes each file;
    otherwise the title comes from the file name.
  * the liked AMV folders: folders of videos the user loves. They may hold anything (openings, music videos, clips),
    so only files whose NAME marks them as an AMV / MAD / MEP / GMV... (Settings > AMVs > "Names that mark an AMV")
    are taken. They appear in the AMV library as "From my folders" and teach For You; one that is the same AMV as a
    library video (same amvnews number, or the same sound and picture: see the analysis engine) is shown once.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import unicodedata

from . import db, scanner, search
from .config import settings

log = logging.getLogger("kanade.amv")

META_V = 5                       # bump to rebuild every AMV's description
TYPES = ["AMV", "MAD", "MEP", "GMV", "MMV", "MMD"]
CATEGORY_TYPES = {"MEP": "MEP", "M@D": "MAD", "GMV": "GMV", "MMD": "MMD", "Manga (MMV)": "MMV"}
CATEGORY_NAMES = {"Comedy (Fun)": "Comedy", "Cross-Over": "Crossover"}
NOT_CATEGORIES = {"Оценочная", "Other"}           # amvnews: "for evaluation" (the exam section), not a genre
CONTEST_RE = re.compile(r"(?:19|20)\d{2}$")       # "Big Contest 2012", "Level Up 2013"...
NAME_TYPES = [("MEP", re.compile(r"(?<![a-z])mep(?![a-z])", re.I)), ("MAD", re.compile(r"(?<![a-z])(m@d|mad|otomad)(?![a-z])", re.I)),
              ("GMV", re.compile(r"(?<![a-z])gmv(?![a-z])", re.I)), ("MMD", re.compile(r"(?<![a-z])mmd(?![a-z])", re.I)),
              ("MMV", re.compile(r"(?<![a-z])mmv(?![a-z])", re.I))]
AMVNEWS_PREFIX = re.compile(r"^(\d{5})\.")


# ----------------------------------------------------------------------------- which files are AMVs

def keyword_list(text: str | None = None) -> list[str]:
    text = settings().get("amv_keywords") if text is None else text
    return [k.strip().lower() for k in re.split(r"[,\n;]+", text or "") if k.strip()]


def name_matcher(keywords: list[str] | None = None):
    """filename -> True when the name marks an AMV-like video (AMV, MAD, MEP, GMV, amvnews download...)."""
    kws = keyword_list() if keywords is None else keywords
    pats = []
    for k in kws:
        if re.fullmatch(r"[a-z0-9 _@.-]+", k):           # latin words: whole words only ("mad" is not "made")
            pats.append(r"(?<![a-z0-9])" + re.escape(k).replace(r"\ ", r"[\s_.-]+") + r"(?![a-z0-9])")
        else:                                            # other scripts: anywhere in the name
            pats.append(re.escape(k))
    rx = re.compile("|".join(pats), re.I) if pats else None

    def accept(filename: str) -> bool:
        if os.path.splitext(filename)[1].lower() not in VIDEO_EXTS:
            return False
        name = unicodedata.normalize("NFKC", filename)
        if AMVNEWS_PREFIX.match(name) and "amvnews" in name.lower():
            return True
        return bool(rx and rx.search(name))
    return accept


VIDEO_EXTS = {".webm", ".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".flv", ".mpg", ".mpeg", ".ts", ".divx", ".asf"}


# ----------------------------------------------------------------------------- the archive's own listing

def find_listing(root: str) -> str | None:
    """An amvnews.ru archive's listing (logs_result.txt), in the folder, its txt folder or one level below."""
    for p in (os.path.join(root, "txt", "logs_result.txt"), os.path.join(root, "logs_result.txt")):
        if os.path.isfile(p):
            return p
    try:
        for e in os.scandir(root):
            if e.is_dir():
                for p in (os.path.join(e.path, "txt", "logs_result.txt"), os.path.join(e.path, "logs_result.txt")):
                    if os.path.isfile(p):
                        return p
    except OSError:
        pass
    return None


def split_names(text: str) -> list[str]:
    """'A (TV, manga), B, C' -> ['A (TV, manga)', 'B', 'C'] (commas inside brackets don't split)."""
    out, cur, depth = [], "", 0
    for ch in text or "":
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        if ch == "," and depth == 0:
            if cur.strip():
                out.append(cur.strip())
            cur = ""
        else:
            cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def parse_listing(path: str) -> dict:
    """{'by_name': {lower basename: [record]}, 'by_id': {amvnews id: record}}."""
    by_name: dict = {}
    by_id: dict = {}
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        text = f.read()
    for block in text.split("####"):
        if "Title:" not in block:
            continue
        d = {}
        for line in block.strip().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                d[k.strip()] = v.strip()
        m = re.search(r"[?&]id=(\d+)", d.get("Page", ""))
        rec = {"id": int(m.group(1)) if m else None, "title": d.get("Title") or None,
               "categories": [c.strip() for c in (d.get("Categories") or "").split(",") if c.strip()],
               "anime": split_names(d.get("Anime", "")),
               "sources": split_names(", ".join(d[k] for k in ("Game", "Video", "Фильм", "Мультфильм", "Манга") if d.get(k))),
               "music": d.get("Music") or "", "rating": _float(d.get("Rating")), "date": d.get("Date") or "",
               "page": d.get("Page") or "", "path": d.get("File_name_path") or ""}
        if rec["path"]:
            by_name.setdefault(os.path.basename(rec["path"]).lower(), []).append(rec)
        if rec["id"] and rec["id"] not in by_id:
            by_id[rec["id"]] = rec
    return {"by_name": by_name, "by_id": by_id}


def _float(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ----------------------------------------------------------------------------- describing one file

def _year_of(date: str):
    """The first plausible year in a date or name; digits inside longer numbers (amvnews ids like 12028) don't count."""
    for m in re.finditer(r"(?<!\d)((?:19|20)\d{2})(?!\d)", date or ""):
        y = int(m.group(1))
        if 1980 <= y <= time.localtime().tm_year + 1:
            return y
    return None


def split_music(music: str):
    """'Marilyn Manson - Sezure of Power' -> ('Marilyn Manson', 'Sezure of Power')."""
    music = (music or "").strip()
    if not music:
        return None, None
    m = re.match(r"(.+?)\s+(?:-{1,3}|[–—])\s+(.+)", music)
    if m:
        return m.group(1).strip() or None, m.group(2).strip() or None
    return None, music


_CONTEST_TAG = re.compile(r"^(?:AMVNews\.)?(?:BC|FZ|LU|MC|Big\.Contest|Mix\.Con|Level\.Up|Higan|Fast\.Start|Collab\.Con|Natsuno\.Con|"
                          r"Free\.Zone|Fun\.Con|Team\.Battle|Upbeat\.Party|First\.Impact|Anti\.AMV|Alt\.Opening)\.?\d{4}[.\-]", re.I)


def editor_from_name(filename: str, title: str | None) -> str | None:
    """amvnews file names: '01234.Some.Editor-Song.Title.amvnews.ru.mp4' -> 'Some Editor' (dots stand for spaces)."""
    stem = os.path.splitext(filename)[0]
    stem = AMVNEWS_PREFIX.sub("", stem)
    stem = re.sub(r"\.(a\d+|hd|sd|hq|new|orig|std|alt|random\d*)?\.?amvnews\.ru$", "", stem, flags=re.I)
    stem = re.sub(r"\.amvnews\.ru$", "", stem, flags=re.I)
    for _ in range(3):
        stem = _CONTEST_TAG.sub("", stem)
    if "-" not in stem:
        return None
    if title:
        t = re.sub(r"[^0-9a-z]+", "", title.lower())
        for i in [m.start() for m in re.finditer("-", stem)]:
            if re.sub(r"[^0-9a-z]+", "", stem[i + 1:].lower()).startswith(t[: max(4, len(t) // 2)]):
                ed = stem[:i]
                break
        else:
            ed = stem.split("-", 1)[0]
    else:
        ed = stem.split("-", 1)[0]
    ed = re.sub(r"\.and\.", " & ", ed, flags=re.I).replace(".", " ").replace("_", " ").strip(" -")
    if ed.upper() in {"AMV", "MAD", "MEP", "GMV", "MMV", "MMD", "M@D"}:      # a type tag, not a name (team projects)
        return None
    return ed or None


_NOISE = re.compile(r"\s*[-_]\s*youtube\b.*$|\byoutube\b|_hd$|\b(720|1080|360|480)p\b|\[\s*(hd|hq)\s*\]|"
                    r"(?<![a-z])(hd|hq|full\s*hd)(?![a-z])|bestamvsofalltime|bestmadsofalltime|√|▪|ᴴᴰ|♫|♪|"
                    r"_\d$|\s-\s?copy$|\(\d\)$", re.I)


def title_from_name(filename: str) -> str:
    t = unicodedata.normalize("NFKC", os.path.splitext(filename)[0])
    t = AMVNEWS_PREFIX.sub("", t)
    t = re.sub(r"\.amvnews\.ru$", "", t, flags=re.I)
    for _ in range(2):
        t = _NOISE.sub(" ", t)
    if t.count(".") >= 2 and " " not in t:
        t = t.replace(".", " ")
    t = re.sub(r"[_]+", " ", t)
    # the kind of video is shown as its own badge: drop "[AMV]", "【MAD】", "AMV - ", "... AMV", "- Anime MV"
    tag = r"(?:anime\s*)?(?:amv|mad|mep|gmv|mmv|mmd|mv)(?:\s*full)?"
    t = re.sub(r"[\[【「(（]\s*(?:anime\s*[▪·]?\s*)?" + tag + r"\s*[\]】」)）]", " ", t, flags=re.I)
    for _ in range(2):
        t = re.sub(r"^\s*[-–]*\s*" + tag + r"\s*(?:[】」\]]\s*[-–:|]?|[-–:|])\s*", "", t, flags=re.I)
        t = re.sub(r"\s*[-–|]?\s*" + tag + r"\s*[-–]?\s*$", "", t, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip(" -_.·|】」")
    return t or os.path.splitext(filename)[0]


def type_from(categories: list[str], filename: str) -> str:
    for c in categories:
        if c in CATEGORY_TYPES:
            return CATEGORY_TYPES[c]
    for t, rx in NAME_TYPES:
        if rx.search(filename):
            return t
    return "AMV"


def section_from(rel: str) -> tuple[str, str | None]:
    parts = [p.lower() for p in re.split(r"[\\/]", rel)]
    if "competitions" in parts:
        i = parts.index("competitions")
        orig = re.split(r"[\\/]", rel)
        return "contest", orig[i + 1] if i + 1 < len(orig) - 1 else None
    if "exam section" in parts:
        return "exam", None
    if "amv" in parts[:-1] and any(p == "amvnews.ru" for p in parts):
        return "main", None
    return "other", None


def describe(row, listing: dict | None, origin: str) -> dict:
    """amv_meta values for one video row (path, rel_path, filename, mtime)."""
    fn = row["filename"]
    rec = None
    if listing:
        cands = listing["by_name"].get(fn.lower()) or []
        if len(cands) > 1:
            tail = "/".join(re.split(r"[\\/]", row["path"])[-3:]).lower()
            cands = [c for c in cands if c["path"].lower().endswith(tail)] or cands
        rec = cands[0] if cands else None
        if rec is None:
            m = AMVNEWS_PREFIX.match(fn)
            if m:
                rec = listing["by_id"].get(int(m.group(1)))
    m = AMVNEWS_PREFIX.match(fn)
    nid = (rec or {}).get("id") or (int(m.group(1)) if m and "amvnews" in fn.lower() else None)
    if origin == "mine":
        section, contest = "mine", None
    elif rec is not None:
        section, contest = section_from(row["rel_path"] or rec["path"])
    else:
        section, contest = "other", None
    cats, contests = [], []
    for c in (rec or {}).get("categories", []):
        if c in NOT_CATEGORIES or c in CATEGORY_TYPES:
            continue
        if CONTEST_RE.search(c):
            contests.append(c)
            continue
        cats.append(CATEGORY_NAMES.get(c, c))
    if not contest and contests:
        contest = contests[0]
    if contest and section == "other":
        section = "contest"
    artist, song = split_music((rec or {}).get("music", ""))
    title = (rec or {}).get("title") or title_from_name(fn)
    year = _year_of((rec or {}).get("date", "")) or _year_of(row["rel_path"] or "")
    if not year and origin != "mine":
        y = re.search(r"[\\/]((?:19|20)\d{2})[\\/]", row["path"] or "")
        year = int(y.group(1)) if y else None
    return {"amvnews_id": nid, "title": title, "editor": editor_from_name(fn, title) if (rec or nid) else None,
            "amv_type": type_from((rec or {}).get("categories", []), fn),
            "categories": json.dumps(cats, ensure_ascii=False),
            "anime": json.dumps(((rec or {}).get("anime") or []) + ((rec or {}).get("sources") or []), ensure_ascii=False),
            "artist": artist, "song": song, "community": (rec or {}).get("rating"), "year": year,
            "date": (rec or {}).get("date") or None, "section": section, "contest": contest,
            "page": (rec or {}).get("page") or None, "origin": origin}


# ----------------------------------------------------------------------------- anime used -> library series

def _norm_title(t: str) -> str:
    t = unicodedata.normalize("NFKC", t or "").lower()
    t = re.sub(r"\((?:tv|ova|ona|movie|film|special|manga|tv & ova|tv, manga|\d{4})[^)]*\)", " ", t)
    t = re.sub(r"[^0-9a-z぀-ヿ一-鿿]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


GENERIC_NAMES = {"mix", "various", "multi", "many", "anime mix", "multi anime", "other", "others", "original",
                 "разное", "микс", "другое", "много", "unknown"}


def anime_index() -> dict:
    idx: dict = {}
    years: dict = {}
    for r in db.q("SELECT id, title_romaji, title_mal, title_english, synonyms, year FROM anime"):
        years[r["id"]] = r["year"] or 9999
        names = [r["title_romaji"], r["title_mal"], r["title_english"]]
        try:
            names += json.loads(r["synonyms"] or "[]")
        except ValueError:
            pass
        for n in names:
            k = _norm_title(n or "")
            if len(k) >= 3:
                idx.setdefault(k, set()).add(r["id"])
    idx["__years__"] = years
    idx["__keys__"] = sorted(k for k in idx if not k.startswith("__"))
    return idx


def _prefix_match(k: str, idx: dict):
    """'code geass' -> the first-aired series whose title starts with 'code geass ' (the franchise's main entry)."""
    import bisect
    keys = idx["__keys__"]
    i = bisect.bisect_left(keys, k + " ")
    found = set()
    while i < len(keys) and keys[i].startswith(k + " "):
        found |= idx[keys[i]]
        i += 1
    if not found:
        return None
    return {min(found, key=lambda a: (idx["__years__"].get(a, 9999), a))}


def link_anime(names: list[str], idx: dict) -> list[int]:
    """Library series for the anime an AMV uses: exact title (any spelling) first, else the part before ':'."""
    out: list[int] = []
    for n in names:
        k = _norm_title(n)
        if not k or k in GENERIC_NAMES:
            continue
        ids = idx.get(k)
        if not ids and ":" in n:
            ids = idx.get(_norm_title(n.split(":", 1)[0]))
        if not ids and (len(k) >= 8 or " " in k):
            ids = _prefix_match(k, idx)
        for i in sorted(ids or []):
            if i not in out:
                out.append(i)
    return out[:40]


# ----------------------------------------------------------------------------- scanning + describing

def folders() -> tuple[str, list[str]]:
    root = (settings().get("amv_root") or "").strip()
    liked = [f for f in (settings().get("amv_taste_folders") or []) if isinstance(f, str) and f.strip()]
    return root, liked


def scan(progress=None, workers: int = 4, stop_event=None) -> dict:
    """Scan the AMV folder and the liked AMV folders, then describe new files. Returns stats with 'touched' ids."""
    root, liked = folders()
    touched: list[int] = []
    stats = {"total": 0, "new": 0, "missing": 0}
    scopes = []
    last_id = (db.q1("SELECT MAX(id) m FROM video") or {"m": 0})["m"] or 0
    if root and os.path.isdir(root):
        s = scanner.scan(root, progress, workers=workers, stop_event=stop_event, kind="amv", only_scope=True)
        scopes.append(root)
        touched += s.get("touched", [])
        for k in stats:
            stats[k] += s.get(k, 0)
    accept = name_matcher()
    for f in liked:
        if not os.path.isdir(f):
            continue
        s = scanner.scan(f, progress, workers=workers, stop_event=stop_event, kind="amv", only_scope=True, accept=accept)
        scopes.append(f)
        touched += s.get("touched", [])
        for k in stats:
            stats[k] += s.get(k, 0)
    # AMVs of folders that were removed from Settings (or files that no longer pass the name check) are gone
    gone = [r["id"] for r in db.q("SELECT id, path FROM video WHERE kind='amv' AND missing=0")
            if not any(scanner._under(r["path"], s) for s in scopes)]
    if gone:
        with db.tx() as c:
            c.executemany("UPDATE video SET missing=1 WHERE id=?", [(i,) for i in gone])
        stats["missing"] += len(gone)
    joined = join_moves(last_id)
    if joined:
        stats["new"] -= len(joined)
        stats["missing"] -= len(joined)
        stats["moved"] = len(joined)
        touched = [i for i in touched if i not in joined.values()] + list(joined)
    # renamed or moved files: describe them again (a title read from the file name, from my folders or not)
    if touched:
        with db.tx() as c:
            c.executemany("UPDATE amv_meta SET meta_v=0 WHERE video_id=?", [(i,) for i in touched])
    n = describe_all(root, liked)
    touched = sorted(set(touched) | set(n))
    if touched or gone:
        db.bump_library_version()
    stats["touched"] = touched
    return stats


_PLACE = ("path", "rel_path", "filename", "folder", "folder_year", "folder_season", "size", "mtime", "p_prefix",
          "p_title", "p_type", "p_number", "p_part", "p_version", "p_tags")


def join_moves(last_id: int) -> dict[int, int]:
    """Each AMV folder is scanned on its own, so a file moved from one to another (between liked folders, or between
    the AMV folder and a liked folder) first looks like a file that went missing plus a new one. Join them: the old
    record (likes, favourites, plays, its analysis) moves to the new place and the new record goes.
    last_id: highest video id before this scan. Returns {old id: removed new id}."""
    rows = db.q("""SELECT n.id AS new_id, (SELECT o.id FROM video o WHERE o.kind='amv' AND o.missing=1
                   AND o.fingerprint=n.fingerprint ORDER BY o.id DESC LIMIT 1) AS old_id
                   FROM video n WHERE n.kind='amv' AND n.missing=0 AND n.id>? AND n.fingerprint IS NOT NULL
                   ORDER BY n.id""", (last_id,))
    joined: dict[int, int] = {}
    with db.tx() as c:
        for r in rows:
            old, new = r["old_id"], r["new_id"]
            if old is None or old in joined:
                continue
            place = c.execute(f"SELECT {', '.join(_PLACE)} FROM video WHERE id=?", (new,)).fetchone()
            c.execute("DELETE FROM video WHERE id=?", (new,))          # first: the path is unique
            c.execute(f"UPDATE video SET {', '.join(k + '=?' for k in _PLACE)}, missing=0 WHERE id=?",
                      (*tuple(place), old))
            joined[old] = new
            log.info("moved: %s -> %s", old, place[0])
        if joined:
            scanner.mark_duplicates(c, "amv")
    return joined


def _origin(path: str, root: str, liked: list[str]) -> str:
    for f in liked:
        if scanner._under(path, f):
            return "mine"
    return "library"


def describe_all(root: str, liked: list[str]) -> list[int]:
    """(Re)build amv_meta for AMV rows that have none or an older version; re-link the anime used when the
    library's series changed; link liked files to the library video with the same amvnews number."""
    rows = db.q("SELECT v.id, v.path, v.rel_path, v.filename, v.mtime, m.meta_v, m.origin FROM video v "
                "LEFT JOIN amv_meta m ON m.video_id=v.id WHERE v.kind='amv'")
    todo = [r for r in rows if r["meta_v"] is None or r["meta_v"] < META_V
            or r["origin"] != _origin(r["path"], root, liked)]
    nanime = db.q1("SELECT COUNT(*) n, MAX(id) m FROM anime")
    anime_sig = f"{nanime['n']}:{nanime['m']}"
    relink = db.meta_get("amv_anime_sig") != anime_sig
    if not todo and not relink:
        return []
    listing = None
    if root and todo:
        lp = find_listing(root)
        if lp:
            t0 = time.time()
            listing = parse_listing(lp)
            log.info("AMV listing %s: %s files (%.1fs)", lp, sum(len(v) for v in listing["by_name"].values()),
                     time.time() - t0)
    idx = anime_index()
    changed: list[int] = []
    with db.tx() as c:
        for r in todo:
            d = describe(r, listing, _origin(r["path"], root, liked))
            d["anime_ids"] = json.dumps(link_anime(json.loads(d["anime"]), idx))
            c.execute("""INSERT INTO amv_meta(video_id, amvnews_id, title, editor, amv_type, categories, anime, anime_ids,
                         artist, song, community, year, date, section, contest, page, origin, meta_v)
                         VALUES(:id,:amvnews_id,:title,:editor,:amv_type,:categories,:anime,:anime_ids,:artist,:song,
                         :community,:year,:date,:section,:contest,:page,:origin,:v)
                         ON CONFLICT(video_id) DO UPDATE SET amvnews_id=excluded.amvnews_id, title=excluded.title,
                         editor=excluded.editor, amv_type=excluded.amv_type, categories=excluded.categories,
                         anime=excluded.anime, anime_ids=excluded.anime_ids, artist=excluded.artist, song=excluded.song,
                         community=excluded.community, year=excluded.year, date=excluded.date, section=excluded.section,
                         contest=excluded.contest, page=excluded.page, origin=excluded.origin, meta_v=excluded.meta_v""",
                      {**d, "id": r["id"], "v": META_V})
            changed.append(r["id"])
        if relink:
            done = {r["id"] for r in todo}
            for r in c.execute("SELECT video_id, anime FROM amv_meta").fetchall():
                if r[0] in done:
                    continue
                ids = json.dumps(link_anime(json.loads(r[1] or "[]"), idx))
                c.execute("UPDATE amv_meta SET anime_ids=? WHERE video_id=? AND anime_ids<>?", (ids, r[0], ids))
        # liked files that are a library AMV (same amvnews number): shown once, as the library video
        c.execute("""UPDATE amv_meta SET twin_of=(SELECT l.video_id FROM amv_meta l JOIN video lv ON lv.id=l.video_id
                     WHERE l.origin='library' AND lv.missing=0 AND l.amvnews_id=amv_meta.amvnews_id LIMIT 1)
                     WHERE origin='mine' AND amvnews_id IS NOT NULL""")
    db.meta_set("amv_anime_sig", anime_sig)
    if changed:
        search.reindex(changed)
    return changed


def set_sound_twins(pairs: list[tuple[int, int]]):
    """Liked files the analysis found to be a library AMV (same sound and picture): shown once."""
    if not pairs:
        return 0
    n = 0
    with db.tx() as c:
        for mine, lib in pairs:
            n += c.execute("UPDATE amv_meta SET twin_of=? WHERE video_id=? AND origin='mine' AND "
                           "(twin_of IS NULL OR twin_of<>?) AND amvnews_id IS NULL", (lib, mine, lib)).rowcount
    if n:
        db.bump_library_version()
    return n


# ----------------------------------------------------------------------------- the list the UI shows

AMV_COLS = ["id", "title", "type", "song", "artists", "year", "fav", "thumb", "added", "duration", "width", "height",
            "tv", "rating", "rating_at", "fav_at", "editor", "cats", "anime", "anime_ids", "community", "section",
            "contest", "origin", "twin", "nid", "folder", "mtime"]


def list_amvs() -> list[list]:
    rows = db.q("""SELECT v.id, v.title, v.type, v.song_title, v.artists, v.year, v.fav, v.thumb_state, v.date_added,
                   v.duration, v.width, v.height, v.media_at, v.rating, v.rating_at, v.fav_at, v.amv_editor,
                   v.amv_categories, v.amv_anime, v.amv_anime_ids, v.amv_community, v.amv_section, v.amv_contest,
                   v.amv_origin, v.amv_twin, v.amv_id, v.folder, v.mtime
                   FROM v_video v WHERE v.kind='amv' AND v.missing=0""")
    return [list(r) for r in rows]


def counts() -> dict:
    r = db.q1("""SELECT COUNT(*) total, SUM(fav) favs, SUM(amv_origin='mine' AND amv_twin IS NULL) mine
                 FROM v_video WHERE kind='amv' AND missing=0""")
    return {k: (r[k] or 0) for k in ("total", "favs", "mine")}
