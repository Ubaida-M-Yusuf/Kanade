"""End-to-end smoke test that runs without a window or network, on Windows, Linux and macOS.

    python tests/smoke_test.py

Creates a throw-away data folder and a tiny archive with a generated video (needs FFmpeg on PATH), then checks:
scanning, probing and thumbnails, the per-user data folder, the local server and its API, the single-instance
lock, and the For You engine's process helpers (engine lock, parent watch).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="kanade-smoke-"))
HOME = TMP / "home"
ARCHIVE = TMP / "archive"
os.environ["KANADE_HOME"] = str(HOME)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "kanade" / "analyzer"))
failures = []


def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""), flush=True)
    if not ok:
        failures.append(name)


def make_video(path: Path, seconds=12):
    path.parent.mkdir(parents=True, exist_ok=True)
    ff = shutil.which("ffmpeg")
    subprocess.run([ff, "-v", "error", "-y", "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=640x360:rate=24",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}", "-c:v", "libvpx-vp9", "-b:v", "300k",
                    "-deadline", "realtime", "-cpu-used", "8", "-c:a", "libopus", "-shortest", str(path)], check=True)


def main():
    from kanade import config, db, media, osutil, scanner
    check("FFmpeg found", bool(media.ffmpeg() and media.ffprobe()), str(media.ffmpeg()))
    check("data folder override", config.data_dir() == HOME, str(config.data_dir()))
    check("per-user data root", osutil.user_data_root().is_absolute(), str(osutil.user_data_root()))
    video = ARCHIVE / "2015" / "Spring" / "ShingekiNoKyojin-OP1.webm"
    make_video(video)
    db.init()
    res = scanner.scan(str(ARCHIVE))
    rows = db.q("SELECT id, path, folder, folder_season, p_type, p_number FROM video")
    check("scan finds the video", len(rows) == 1, json.dumps(res, default=str)[:200])
    r = rows[0]
    check("folder and filename parsed", (r["folder"], r["folder_season"], r["p_type"], r["p_number"]) == ("2015", "Spring", "OP", 1),
          str(dict(r)))
    info = media.probe(r["path"])
    check("probe duration", bool(info) and 11 < (info["duration"] or 0) < 13, str(info))
    thumb = media.make_thumbnail(r["id"], r["path"], info and info["duration"])
    check("thumbnail written", bool(thumb) and os.path.getsize(thumb) > 1000, str(thumb))
    check("background command", osutil.background(["ffmpeg"])[-1] == "ffmpeg")

    # AMV library: every video in the library folder; only AMV-named files from a mixed liked folder
    from kanade import amv
    acc = amv.name_matcher(amv.keyword_list())
    check("AMV names recognised", acc("Editor - Song [AMV].mp4") and acc("Kimi no Na wa MAD.mkv") and acc("12345.Ed-Song.amvnews.ru.mp4"),
          "AMV / MAD / amvnews")
    check("other names skipped", not acc("Some vlog 2019.mp4") and not acc("Madagascar trailer.mp4") and not acc("Gamvideo.mp4"))
    amv_root, liked = TMP / "amvlib", TMP / "liked"
    (amv_root / "2016").mkdir(parents=True)
    shutil.copy(video, amv_root / "2016" / "Someone-Song.mp4")
    liked.mkdir()
    shutil.copy(video, liked / "Editor - Song [AMV].mp4")
    shutil.copy(video, liked / "holiday clip.mp4")
    config.settings().update({"amv_root": str(amv_root), "amv_taste_folders": [str(liked)]})
    st = amv.scan(None)
    kinds = {k: n for k, n in db.q("SELECT kind, COUNT(*) FROM video GROUP BY kind")}
    check("AMV scan: library + AMV-named liked file only", kinds.get("amv") == 2 and kinds.get("theme") == 1, str(kinds))
    rows = amv.list_amvs()
    check("AMV list has origin and year", sorted((r[amv.AMV_COLS.index("origin")], r[amv.AMV_COLS.index("year")]) for r in rows)
          == [("library", 2016), ("mine", None)], str(rows)[:300])
    # a liked AMV moved to another liked folder and renamed: the same record (and its favourite) follows it
    mine = db.q1("SELECT v.id FROM video v JOIN amv_meta m ON m.video_id=v.id WHERE m.origin='mine'")["id"]
    with db.tx() as c:
        c.execute("INSERT INTO favorite(video_id, added_at) VALUES(?, 0)", (mine,))
    liked2 = TMP / "liked2"
    liked2.mkdir()
    shutil.move(str(liked / "Editor - Song [AMV].mp4"), str(liked2 / "Editor - Other Song [AMV].mp4"))
    config.settings().update({"amv_taste_folders": [str(liked), str(liked2)]})
    st = amv.scan(None)
    moved = db.q1("SELECT v.id, v.path, v.missing, m.title FROM video v JOIN amv_meta m ON m.video_id=v.id "
                  "WHERE v.path LIKE '%Other Song%'")
    check("AMV moved between folders keeps its record",
          moved is not None and moved["id"] == mine and moved["missing"] == 0 and st.get("moved") == 1
          and db.q1("SELECT 1 FROM favorite WHERE video_id=?", (mine,)) is not None
          and db.q1("SELECT COUNT(*) n FROM video WHERE kind='amv'")["n"] == 2,
          json.dumps({**(dict(moved) if moved else {}), **{k: v for k, v in st.items() if k != "touched"}}, default=str)[:300])
    check("renamed AMV gets its new title", moved is not None and "Other Song" in (moved["title"] or ""), str(moved and moved["title"]))
    again = scanner.scan(str(ARCHIVE))
    check("openings rescan leaves AMVs alone", db.q1("SELECT COUNT(*) n FROM video WHERE kind='amv' AND missing=0")["n"] == 2,
          json.dumps(again, default=str)[:200])

    # a renamed opening keeps its record; it is identified again, but a weaker result never replaces a match
    from kanade import matcher
    op = db.q1("SELECT id FROM video WHERE kind='theme'")["id"]
    shutil.move(str(video), str(video.with_name("ShingekiNoKyojin-OP2.webm")))
    ren = scanner.scan(str(ARCHIVE))
    check("renamed opening keeps its record", ren.get("renamed") == [op] and ren.get("new") == 0
          and db.q1("SELECT filename FROM video WHERE id=?", (op,))["filename"] == "ShingekiNoKyojin-OP2.webm",
          json.dumps({k: v for k, v in ren.items() if k != "touched"}, default=str))
    real_match_one = matcher.match_one
    matcher.match_one = lambda v, online=True: {"kind": "none", "source": None, "confidence": 0.0, "status": "review",
                                                "suggestion": None}
    try:
        with db.tx() as c:
            c.execute("UPDATE video SET status='matched', confidence=0.97 WHERE id=?", (op,))
        kept = matcher.rematch_renamed([op])
        check("weak re-match keeps the old identification", kept == 0 and
              db.q1("SELECT status FROM video WHERE id=?", (op,))["status"] == "matched")
        with db.tx() as c:
            c.execute("UPDATE video SET status='review' WHERE id=?", (op,))
        check("unidentified renamed opening is identified again", matcher.rematch_renamed([op]) == 1)
    finally:
        matcher.match_one = real_match_one

    pack_checks(op)

    # local server, API and single instance
    port = 8799
    env = dict(os.environ, KANADE_HOME=str(TMP / "home2"))
    app = subprocess.Popen([sys.executable, str(ROOT / "app.py"), "--headless", "--no-scan", "--port", str(port)], env=env,
                           cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        html = None
        for _ in range(60):
            try:
                html = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2).read().decode()
                break
            except Exception:
                time.sleep(0.5)
        check("server starts", bool(html))
        tok = re.search(r'name="kanade-token" content="([^"]+)"', html or "")
        check("page has a session token", bool(tok))

        def get(path):
            req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"X-Kanade-Token": tok.group(1)})
            return json.loads(urllib.request.urlopen(req, timeout=20).read())
        for path in ("/api/bootstrap", "/api/status", "/api/engine/info", "/api/videos", "/api/foryou", "/api/foryou?kind=amv",
                     "/api/foryou/history?kind=amv", "/api/pack/libraries"):
            try:
                get(path)
                check("GET " + path, True)
            except Exception as e:
                check("GET " + path, False, str(e))
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status", timeout=5)
            check("API refuses requests without the token", False)
        except urllib.error.HTTPError as e:
            check("API refuses requests without the token", e.code == 403, str(e.code))
        second = subprocess.run([sys.executable, str(ROOT / "app.py"), "--headless", "--no-scan", "--port", str(port + 1)],
                                env=env, cwd=str(ROOT), capture_output=True, text=True, timeout=60)
        check("second instance refuses to start", "already running" in (second.stdout + second.stderr).lower(),
              (second.stdout + second.stderr)[-200:])
    finally:
        app.terminate()
        try:
            app.wait(timeout=20)
        except subprocess.TimeoutExpired:
            app.kill()

    # For You engine helpers (the engine itself needs PyTorch and is not run here)
    try:
        import numpy  # noqa: F401  (the engine module needs it; the app itself doesn't)
    except ImportError:
        print("SKIP engine helpers (numpy not installed in this environment)")
    else:
        engine_checks()
    shutil.rmtree(TMP, ignore_errors=True)
    print()
    print("ALL PASSED" if not failures else "FAILED: " + ", ".join(failures), flush=True)
    sys.exit(1 if failures else 0)


def pack_checks(op):
    """Settings > Backup & sharing: a library file and a taste file restore what was lost; bad files are refused."""
    from kanade import db, matcher, packs
    with db.tx() as c:
        aid = matcher.upsert_anime(c, {"at_id": 1, "mal_id": 16498, "title_romaji": "Shingeki no Kyojin"}, "animethemes")
        tid = matcher.get_or_create_theme(c, aid, "OP", 2, "", 1, "Jiyuu no Tsubasa", "Linked Horizon")
        c.execute("UPDATE video SET anime_id=?, theme_id=?, status='matched', match_source='animethemes', confidence=1 "
                  "WHERE id=?", (aid, tid, op))
        c.execute("INSERT OR REPLACE INTO rating(video_id, value, at) VALUES(?, 1, 5)", (op,))
    lib_file, taste_file = TMP / "openings.kanadepack", TMP / "taste.kanadepack"
    ex = packs.export_library("theme", str(lib_file))
    packs.export_taste(str(taste_file))
    check("library file exported", lib_file.is_file() and ex["identified"] == 1, json.dumps(ex, default=str)[:200])
    raw = lib_file.read_bytes()
    check("library file has no folder paths", str(ARCHIVE).encode() not in raw and str(TMP).encode() not in raw)
    with db.tx() as c:                       # another PC: the same file, not identified, no likes
        c.execute("UPDATE video SET anime_id=NULL, theme_id=NULL, status='review', match_source=NULL WHERE id=?", (op,))
        c.execute("DELETE FROM rating")
    r1 = packs.import_pack(str(lib_file))
    v = db.q1("SELECT title, song_title, status FROM v_video WHERE id=?", (op,))
    check("library file identifies the video", r1["identified"] == 1 and v["status"] == "matched"
          and v["title"] == "Shingeki no Kyojin" and v["song_title"] == "Jiyuu no Tsubasa", json.dumps(r1))
    r2 = packs.import_pack(str(taste_file))
    check("taste file restores likes", r2["likes"] == 1 and db.q1("SELECT value FROM rating WHERE video_id=?", (op,))["value"] == 1,
          json.dumps(r2))
    again = packs.import_pack(str(lib_file))
    check("importing again changes nothing", again["identified"] == 0 and db.q1("SELECT COUNT(*) n FROM anime")["n"] == 1,
          json.dumps(again))
    bad = TMP / "bad.kanadepack"
    bad.write_bytes(b"not a database" * 100)
    try:
        packs.import_pack(str(bad))
        check("a damaged file is refused", False)
    except packs.PackError:
        check("a damaged file is refused", True)


def engine_checks():
    import kanade_analyzer as ka
    lock = ka.single_engine_lock(TMP, wait_s=1)
    check("engine lock taken", bool(lock))
    child = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import kanade_analyzer as ka, "
                            "pathlib; print(ka.single_engine_lock(pathlib.Path(sys.argv[2]), wait_s=1) is None)",
                            str(ROOT / "kanade" / "analyzer"), str(TMP)], capture_output=True, text=True, timeout=60)
    check("second engine is refused", child.stdout.strip() == "True", (child.stdout + child.stderr)[-200:])
    # a child watching its parent (this process), the way the engine watches the app
    watch = subprocess.run([sys.executable, "-c", "import os, sys; sys.path.insert(0, sys.argv[1]); import kanade_analyzer as ka; "
                            "h = ka._open_process(os.getppid()); print(h is not None and not ka._process_exited(h))",
                            str(ROOT / "kanade" / "analyzer")], capture_output=True, text=True, timeout=60)
    check("engine sees the app running", watch.stdout.strip() == "True", (watch.stdout + watch.stderr)[-200:])
    lock.close()


if __name__ == "__main__":
    main()
