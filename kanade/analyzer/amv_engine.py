"""AMV analysis and For You (run by kanade_analyzer.py after the openings / endings).

An AMV is judged on two things:
  * taste: the song (MERT music embedding, CLAP style, AudioSet song type), the look (SigLIP 2 frames), what it is
    made of (the anime used and their genres, the categories: action, drama, romance...), learned from the AMVs the
    user likes (liked AMV folders, likes, favourites) like the openings For You;
  * editing: whether the video follows the music. The whole AMV is decoded at low resolution (64x36, 24 fps) and
    compared with the song's onsets (note / drum attacks) and loudness:
      - cut_ratio   share of scene cuts that land on a musical accent, divided by what random cuts would get
      - beat_ratio  the same against the song's beat grid (tempo found from the onsets)
      - on_rank     how strong the music is at the cuts (0.5 = random)
      - xpeak       visual change and musical onsets: correlation at lag 0 against other lags (flashes, impacts,
                    motion on the beat, not only cuts)
      - struct      motion energy following the song's loudness (calm parts calm, drops busy), 2 s scale
      - dens        cut density following onset density, 4 s windows
      - cpm, shot_med, shot_cv  pace (cuts per minute, typical shot length, its variation)
    A ridge model learns from the community ratings of the AMV archive how much each of these matters.
  * quality: the amvnews community rating where there is one, else an estimate learned from the rated archive
    (editing measurements + sound + look). It is added to the personal taste score as a prior: in a held-out test
    on the archive copies of liked files it lifted them from the 89th to the 95th percentile (median).

Nothing is ever written to the AMV files: they are only read.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import threading
import time

import numpy as np

AMV_MODEL_TAG = "amv/mert95m+clap+siglip2+ast+sync/v1"
FPS = 24
VW, VH = 64, 36
MAX_SECONDS = 600                     # longer videos (compilations): the first 10 minutes are measured
WIN_POS = (0.10, 0.30, 0.50, 0.70, 0.90)
DECODE_WORKERS = 2                    # full decodes run in parallel (CPU-bound); each FFmpeg uses 3 threads
DECODE_WORKERS_GPU = 3                # ...with the graphics card decoding, the processor has room for one more
SYNC_KEYS = ["cut_ratio", "beat_ratio", "on_rank", "xpeak", "struct", "dens", "cpm", "shot_med", "shot_cv"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS amv_sync(key TEXT PRIMARY KEY, fp TEXT, sync TEXT, at REAL);
"""
REC_SCHEMA = """
DROP TABLE IF EXISTS rec_amv;
CREATE TABLE rec_amv(
    video_id INTEGER PRIMARY KEY,
    audio REAL, mix REAL,          -- 0-100 match: 'audio' = song + editing, 'mix' = everything
    why_audio TEXT, why_visual TEXT,
    ga TEXT, gm TEXT,              -- per song type: percentiles
    liked INTEGER,                 -- in a liked AMV folder: date of that file (else 0)
    quality REAL,                  -- edit quality, 0-100 (learned from community ratings)
    sync REAL                      -- how closely the video follows the music, 0-100
);
DROP TABLE IF EXISTS taste_group_amv;
CREATE TABLE taste_group_amv(id INTEGER PRIMARY KEY, name TEXT, size INTEGER, members TEXT);
DROP TABLE IF EXISTS amv_twin;
CREATE TABLE amv_twin(mine INTEGER PRIMARY KEY, lib INTEGER, audio REAL, visual REAL);
"""
HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS rec_history_amv(
    at REAL PRIMARY KEY, liked INTEGER, disliked INTEGER, sig TEXT, note TEXT,
    ids BLOB, audio BLOB, mix BLOB, since REAL
);
"""


# ----------------------------------------------------------------------------- measuring one AMV

def decode_audio_full(ka, ffmpeg, path, seconds):
    cmd = [ffmpeg, "-v", "error", "-threads", "1", "-t", f"{seconds:.0f}", "-i", path, "-vn", "-sn", "-ac", "1",
           "-ar", str(ka.SR), "-f", "f32le", "-"]
    try:
        out = ka.run_quiet(cmd, timeout=240)
    except subprocess.TimeoutExpired:
        return None
    if out.returncode != 0 or len(out.stdout) < ka.SR * 4 * 4:
        return None
    return np.frombuffer(out.stdout, dtype=np.float32)


def decode_video_small(ka, ffmpeg, path, seconds, gpu=False):
    """The video as 64x36 gray frames at 24 fps. gpu: decode on the graphics card (NVDEC). The frames are the same
    (measured: identical pixels on H.264, mean difference 0.03 of 255 on MPEG-4) and it is 2-4x faster on HD files
    when the processor is busy; only the decoding moves, the shrinking stays on the processor (same filter, same
    pixels). Files the card can't decode fall back to the processor."""
    pre = ["-hwaccel", "cuda", "-threads", "1"] if gpu else ["-threads", "3"]
    cmd = [ffmpeg, "-v", "error", *pre, "-t", f"{seconds:.0f}", "-i", path, "-an", "-sn",
           "-vf", f"fps={FPS},scale={VW}:{VH}:flags=area,format=gray", "-f", "rawvideo", "-"]
    try:
        out = ka.run_quiet(cmd, timeout=900)
    except subprocess.TimeoutExpired:
        return None
    n = len(out.stdout) // (VW * VH)
    if n < FPS * 8 or (gpu and out.returncode != 0):
        return decode_video_small(ka, ffmpeg, path, seconds) if gpu else None
    return np.frombuffer(out.stdout[: n * VW * VH], np.uint8).reshape(n, VH, VW)


def windows_at(a, sr, win_s):
    """Five 10 s windows across the song (10 % ... 90 %)."""
    n = int(win_s * sr)
    if len(a) <= n * 1.5:
        w = a[:n]
        return [w if len(w) == n else np.pad(w, (0, n - len(w)))]
    dur = len(a) / sr
    out = []
    for f in WIN_POS:
        st = int(max(0.0, min(dur * f - win_s / 2, dur - win_s)) * sr)
        out.append(a[st:st + n])
    return out


def _onsets(a, sr, n_frames):
    """Onset strength (spectral flux over log bands) and loudness on the video's 24 fps grid."""
    x = a[: len(a) // 2 * 2]
    x = (x[0::2] + x[1::2]) * 0.5                              # 48 -> 24 kHz is plenty for onsets
    sr2, hop, nfft = sr // 2, 256, 1024
    if len(x) < nfft * 8:
        return None, None
    fr = np.lib.stride_tricks.sliding_window_view(x, nfft)[::hop]
    spec = np.abs(np.fft.rfft(fr * np.hanning(nfft).astype(np.float32), axis=1)).astype(np.float32)
    edges = np.unique(np.geomspace(2, spec.shape[1] - 1, 41).astype(int))
    bands = np.add.reduceat(spec, edges, axis=1)[:, :-1]
    lb = np.log1p(bands * 10.0)
    flux = np.concatenate([[0.0], np.clip(np.diff(lb, axis=0), 0, None).sum(axis=1)]).astype(np.float32)
    rms = np.sqrt((fr ** 2).mean(axis=1)).astype(np.float32)
    t = np.arange(len(flux)) * hop / sr2
    idx = np.minimum((t * FPS).astype(int), n_frames - 1)
    on = np.zeros(n_frames, np.float32)
    np.maximum.at(on, idx, flux)
    ld = np.zeros(n_frames, np.float32)
    cnt = np.zeros(n_frames, np.float32)
    np.add.at(ld, idx, rms)
    np.add.at(cnt, idx, 1)
    ld = ld / np.maximum(cnt, 1)
    return on, ld


def _norm(x):
    x = x - x.mean()
    s = x.std()
    return x / s if s > 1e-9 else x


def _smooth(x, k):
    return np.convolve(x, np.ones(k, np.float32) / k, mode="same") if k > 1 else x


def _corr(a, b):
    if len(a) < 3 or a.std() < 1e-9 or b.std() < 1e-9:
        return 0.0
    return float(np.corrcoef(a, b)[0, 1])


def _beat_grid(on, n):
    """Beat period (frames, fractional) from the onset autocorrelation (60-180 BPM) and the best phase."""
    o = _norm(on.astype(np.float64))
    lo, hi = int(FPS * 60 / 180), int(FPS * 60 / 60) + 1
    ac = np.array([float((o[l:] * o[:-l]).mean()) for l in range(lo, hi + 1)])
    if not len(ac):
        return None
    period = lo + int(ac.argmax())
    best, phase = -1e9, 0
    for ph in range(period):
        s = on[ph::period].sum()
        if s > best:
            best, phase = s, ph
    return np.arange(phase, n, period)


def sync_features(v, a, sr):
    """How the edit follows the music (see the module docstring). v: (n, 36, 64) uint8 frames at 24 fps."""
    n = len(v)
    on, ld = _onsets(a, sr, n)
    if on is None:
        return None
    vf = v.astype(np.int16)
    diff = np.concatenate([[0.0], np.abs(np.diff(vf, axis=0)).mean(axis=(1, 2))]).astype(np.float32)
    q = (v >> 4).reshape(n, -1)
    hist = np.stack([(q == b).sum(axis=1) for b in range(16)], axis=1).astype(np.float32) / q.shape[1]
    hd = np.concatenate([[0.0], np.abs(np.diff(hist, axis=0)).sum(axis=1)]).astype(np.float32)
    pad = np.pad(hd, 12, mode="edge")
    med = np.median(np.lib.stride_tricks.sliding_window_view(pad, 25), axis=1)[:n]
    cand = np.where((hd > 0.35) & (hd > 3 * med + 0.05) & (diff > 12))[0]
    cuts = []
    for i in cand:                                     # one cut per 4 frames (fades and flashes give runs)
        if not cuts or i - cuts[-1] > 3:
            cuts.append(int(i))
    cuts = np.asarray(cuts, int)
    dur_min = n / FPS / 60.0
    # strong musical accents: local maxima (±2 frames) in the top 15 % of onset strength
    thr = np.percentile(on, 85)
    padded = np.pad(on, 2, mode="edge")
    lmax = on >= np.lib.stride_tricks.sliding_window_view(padded, 5).max(axis=1)
    peaks = np.where(lmax & (on >= thr))[0]
    near = np.zeros(n, bool)
    for p in peaks:
        near[max(0, p - 1): p + 2] = True
    chance = max(float(near.mean()), 1e-3)
    hit = float(near[cuts].mean()) if len(cuts) else 0.0
    beats = _beat_grid(on, n)
    bnear = np.zeros(n, bool)
    if beats is not None:
        for b in beats:
            bnear[max(0, b - 1): b + 2] = True
    bchance = max(float(bnear.mean()), 1e-3)
    bhit = float(bnear[cuts].mean()) if len(cuts) else 0.0
    rankpct = on.argsort().argsort() / max(1, n - 1)
    on_rank = float(np.mean([rankpct[max(0, c - 1): c + 2].max() for c in cuts])) if len(cuts) else 0.5
    dz, oz = _norm(np.log1p(diff)), _norm(on)

    def xc(l):
        return float((dz[l:] * oz[: n - l]).mean()) if l >= 0 else float((dz[: n + l] * oz[-l:]).mean())
    lags = {l: xc(l) for l in range(-24, 25)}
    near0 = max(lags[l] for l in (-1, 0, 1))
    far = np.array([lags[l] for l in lags if abs(l) >= 6])
    xpeak = float((near0 - far.mean()) / (far.std() + 1e-6))
    k = FPS * 2
    struct = _corr(_smooth(diff, k), _smooth(ld, k))
    wn = FPS * 4
    nb = n // wn
    if nb >= 4 and len(cuts):
        cd = np.bincount(np.minimum(cuts // wn, nb - 1), minlength=nb).astype(np.float32)
        od = on[: nb * wn].reshape(nb, wn).mean(axis=1)
        dens = _corr(cd, od)
    else:
        dens = 0.0
    shots = np.diff(cuts) / FPS if len(cuts) > 2 else np.array([n / FPS])
    return {"cut_ratio": hit / chance, "beat_ratio": bhit / bchance, "on_rank": on_rank, "xpeak": xpeak,
            "struct": struct, "dens": dens, "cpm": len(cuts) / max(dur_min, 1e-3),
            "shot_med": float(np.median(shots)), "shot_cv": float(shots.std() / (shots.mean() + 1e-6)),
            "cuts": int(len(cuts)), "seconds": round(n / FPS, 1)}


# ----------------------------------------------------------------------------- what to analyse

def ensure_tables(eng):
    eng.db.executescript(SCHEMA)
    eng.db.executescript(HISTORY_SCHEMA)
    eng.db.commit()


def library_amvs(eng):
    """[(id, path, size, mtime, duration, title, origin, year, rated)] of every AMV in the library."""
    lib = eng.library_db()
    try:
        cols = {r[1] for r in lib.execute("PRAGMA table_info(video)")}
        if "kind" not in cols or not lib.execute("SELECT 1 FROM sqlite_master WHERE name='amv_meta'").fetchone():
            return []
        rows = lib.execute("""SELECT v.id, v.path, v.size, v.mtime, v.duration, COALESCE(m.title, v.filename),
                              m.origin, m.year,
                              (EXISTS(SELECT 1 FROM rating r WHERE r.video_id=v.id) OR
                               EXISTS(SELECT 1 FROM favorite f WHERE f.video_id=v.id) OR
                               EXISTS(SELECT 1 FROM amv_meta t WHERE t.twin_of=v.id)) AS rated
                              FROM video v LEFT JOIN amv_meta m ON m.video_id=v.id
                              WHERE v.kind='amv' AND v.missing=0""").fetchall()
    finally:
        lib.close()
    return rows


def pending(eng):
    done = {k: fp for k, fp in eng.db.execute(
        "SELECT f.key, f.fp FROM feat f JOIN amv_sync s ON s.key=f.key WHERE f.kind='amv' AND f.model=? "
        "AND f.audio IS NOT NULL AND f.visual IS NOT NULL", (AMV_MODEL_TAG,))}
    first, by_year = [], {}
    for vid, path, size, mtime, dur, title, origin, year, rated in library_amvs(eng):
        fp = f"{size}:{int(mtime or 0)}"
        if done.get(str(vid)) == fp:
            continue
        item = ("amv", str(vid), fp, path, False, dur, title)
        if origin == "mine" or rated:
            first.append(item)
        else:
            by_year.setdefault(year or 0, []).append(item)
    # every era early: runs of 6 neighbouring files from each year in turn (short disk seeks)
    runs = [[sorted(f, key=lambda i: i[3])[i:i + 6] for i in range(0, len(f), 6)] for _, f in sorted(by_year.items())]
    out = list(first)
    for r in range(max((len(x) for x in runs), default=0)):
        for x in runs:
            if r < len(x):
                out.extend(x[r])
    n = int(os.environ.get("KANADE_AMV_SAMPLE") or 0)        # testing aid: liked + N random library AMVs
    if n:
        import random
        rest = out[len(first):]
        random.Random(1).shuffle(rest)
        out = first + rest[:n]
    return out


# ----------------------------------------------------------------------------- the analysis pass

def analyse(eng, ka, models_box):
    """models_box: [Models or None] shared with the openings pass (loaded once)."""
    ensure_tables(eng)
    items = pending(eng)
    if not items:
        return
    total = len(items)
    eng.set_status(force=True, phase="Analysing AMVs", done=0, total=total, current="")
    if models_box[0] is None:
        eng.set_status(force=True, phase="Loading AI models", current="")
        models_box[0] = ka.Models()
        eng.db.execute("INSERT INTO meta(key,value) VALUES('mood_labels',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (json.dumps(models_box[0].mood_labels),))
        eng.db.commit()
    models = models_box[0]
    eng.set_status(force=True, phase="Analysing AMVs", current=f"on {models.dev.upper()}")
    from concurrent.futures import ThreadPoolExecutor
    q: queue.Queue = queue.Queue(maxsize=6)
    it = iter(items)

    gpu = models.dev == "cuda"
    workers = DECODE_WORKERS_GPU if gpu else DECODE_WORKERS

    def work(item):
        kind, key, fp, path, _, dur, name = item
        eng.yield_to_user()
        try:
            dur = dur or ka.probe_duration(eng.ffprobe, path) or 0
            secs = min(MAX_SECONDS, dur + 1) if dur else MAX_SECONDS
            a = decode_audio_full(ka, eng.ffmpeg, path, secs)          # reads the file (now in the OS cache)
            if a is None:
                return item, None
            v = decode_video_small(ka, eng.ffmpeg, path, secs, gpu)
            sync = sync_features(v, a, ka.SR) if v is not None else None
            frames = ka.grab_frames(eng, path, dur or len(a) / ka.SR, "a" + key)
            small = []
            for im in frames:
                im = im.copy()
                im.thumbnail((320, 320))
                small.append(im)
            wins = windows_at(a, ka.SR, ka.WIN_S)
            stats = ka.audio_stats(np.concatenate(wins))
            return item, {"wins": wins, "frames": small, "sync": sync, "dur": dur or len(a) / ka.SR, "dsp": stats,
                          "clapin": models.clap_inputs(wins), "moodin": models.mood_inputs(wins)}
        except Exception as e:                                      # retried next run
            print("amv failed", path, type(e).__name__, e, flush=True)
            return item, None

    def producer():
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="amv") as pool:
            futs = []
            while True:
                while len(futs) < workers + 1:
                    item = None if eng.should_stop() else next(it, None)
                    if item is None:
                        break
                    futs.append(pool.submit(work, item))
                if not futs:
                    break
                q.put(futs.pop(0).result())
        q.put(None)

    threading.Thread(target=producer, daemon=True).start()
    batch, done, failed = [], 0, 0
    last_rank = time.time()

    def flush():
        nonlocal failed
        good = [(it_, r) for it_, r in batch if r is not None and r["frames"]]
        failed += len(batch) - len(good)
        if good:
            wins, owners = [], []
            for i, (_, r) in enumerate(good):
                for w in r["wins"]:
                    wins.append(w)
                    owners.append(i)
            a_emb = models.chunked(models.audio, wins, 6)
            c_emb = models.clap_from_inputs([r["clapin"] for _, r in good])
            m_emb = models.mood_from_inputs([r["moodin"] for _, r in good])
            imgs, img_owner = [], []
            for i, (_, r) in enumerate(good):
                for im in r["frames"]:
                    imgs.append(im)
                    img_owner.append(i)
            v_emb = models.chunked(models.images, imgs, 8)
            now = time.time()
            owners_a, owners_v = np.asarray(owners), np.asarray(img_owner)
            for i, (item, r) in enumerate(good):
                kind, key, fp, path, _, _, name = item
                a = ka.l2(a_emb[owners_a == i].mean(axis=0))
                cl = ka.l2(c_emb[owners_a == i].mean(axis=0))
                md = m_emb[owners_a == i].mean(axis=0)
                vv = ka.l2(v_emb[owners_v == i].mean(axis=0))
                sync = r["sync"]
                eng.db.execute("INSERT INTO feat(kind,key,fp,model,audio,clap,visual,cuts,duration,name,at,dsp,mood) "
                               "VALUES('amv',?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(kind,key) DO UPDATE SET fp=excluded.fp, "
                               "model=excluded.model, audio=excluded.audio, clap=excluded.clap, visual=excluded.visual, "
                               "cuts=excluded.cuts, duration=excluded.duration, name=excluded.name, at=excluded.at, "
                               "dsp=excluded.dsp, mood=excluded.mood",
                               (key, fp, AMV_MODEL_TAG, ka.to_blob(a), ka.to_blob(cl), ka.to_blob(vv),
                                (sync or {}).get("cpm"), r["dur"], name, now,
                                json.dumps(r["dsp"]) if r["dsp"] else None, ka.to_blob(md)))
                eng.db.execute("INSERT INTO amv_sync(key, fp, sync, at) VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                               "fp=excluded.fp, sync=excluded.sync, at=excluded.at",
                               (key, fp, json.dumps(sync) if sync else None, now))
            eng.db.commit()
            if models.dev == "cuda":
                models.torch.cuda.empty_cache()
        batch.clear()

    while True:
        got = q.get()
        if got is None:
            break
        batch.append(got)
        done += 1
        eng.set_status(phase="Analysing AMVs", done=done, total=total, current=os.path.basename(got[0][3]))
        if len(batch) >= 6:
            flush()
        if eng.should_stop():
            continue
        if ka.rank_requested(eng, last_rank) or time.time() - last_rank > 900:
            flush()
            if ka.rank_requested(eng, last_rank):
                ka.rank(eng)                  # likes may be on the openings side too
            rank(eng, ka)
            last_rank = time.time()
            eng.set_status(force=True, phase="Analysing AMVs")
    flush()
    if failed:
        print(f"{failed} AMVs could not be read; they will be retried next time", flush=True)


# ----------------------------------------------------------------------------- learning and ranking

def _z(x):
    x = np.asarray(x, np.float64)
    sd = x.std()
    return (x - x.mean()) / (sd if sd > 1e-9 else 1.0)


def _ridge_fit(X, y, lam):
    Xm, ym = X.mean(axis=0), y.mean()
    Xc = X - Xm
    w = np.linalg.solve(Xc.T @ Xc + lam * np.eye(X.shape[1]), Xc.T @ (y - ym))
    return lambda Z: (Z - Xm) @ w + ym, w


def _cv_corr(X, y, lam, folds=5, seed=0):
    """Out-of-sample correlation of a ridge model (how well the measurement predicts the target)."""
    rng = np.random.default_rng(seed)
    f = rng.integers(0, folds, len(y))
    pred = np.zeros(len(y))
    for k in range(folds):
        tr, te = f != k, f == k
        if te.sum() == 0 or tr.sum() < 20:
            continue
        m, _ = _ridge_fit(X[tr], y[tr], lam)
        pred[te] = m(X[te])
    return float(np.corrcoef(pred, y)[0, 1]) if y.std() > 0 else 0.0


def _sync_matrix(syncs):
    S = np.array([[float((s or {}).get(k, np.nan)) for k in SYNC_KEYS] for s in syncs], np.float64)
    S[:, SYNC_KEYS.index("cpm")] = np.log1p(np.clip(S[:, SYNC_KEYS.index("cpm")], 0, 400))
    S[:, SYNC_KEYS.index("shot_med")] = np.log(np.clip(S[:, SYNC_KEYS.index("shot_med")], 0.1, 60))
    S[:, SYNC_KEYS.index("cut_ratio")] = np.clip(S[:, SYNC_KEYS.index("cut_ratio")], 0, 6)
    S[:, SYNC_KEYS.index("beat_ratio")] = np.clip(S[:, SYNC_KEYS.index("beat_ratio")], 0, 6)
    ok = ~np.isnan(S).any(axis=1)
    mu = np.nanmean(S[ok], axis=0) if ok.any() else np.zeros(S.shape[1])
    sd = np.nanstd(S[ok], axis=0) if ok.any() else np.ones(S.shape[1])
    S = np.where(np.isnan(S), mu, S)
    return (S - mu) / np.where(sd > 1e-9, sd, 1.0), ok


def _percentile(x):
    order = np.asarray(x).argsort().argsort()
    return 100.0 * order / max(len(x) - 1, 1)


def load(eng, ka):
    """Everything the AMV model needs: embeddings, editing measurements and the library's description."""
    import taste_model as tm
    rows = eng.db.execute("SELECT f.key, f.audio, f.clap, f.visual, f.mood, f.name, s.sync FROM feat f "
                          "JOIN amv_sync s ON s.key=f.key WHERE f.kind='amv' AND f.model=? AND f.audio IS NOT NULL "
                          "AND f.visual IS NOT NULL", (AMV_MODEL_TAG,)).fetchall()
    if not rows:
        return None
    lib = eng.library_db()
    try:
        meta = {r[0]: r for r in lib.execute(
            """SELECT v.id, m.title, m.amv_type, m.categories, m.anime_ids, m.community, m.year, m.section, m.origin,
               m.twin_of, v.mtime, m.editor, m.artist FROM video v JOIN amv_meta m ON m.video_id=v.id
               WHERE v.kind='amv' AND v.missing=0""")}
        ratings = {r[0]: r[1] for r in lib.execute("SELECT video_id, value FROM rating")}
        favs = {r[0] for r in lib.execute("SELECT video_id FROM favorite")}
        genres = {}
        for aid, g, t, sug, dark in lib.execute("SELECT id, genres, tags, suggestive, dark FROM anime"):
            try:
                genres[aid] = (json.loads(g or "[]"), json.loads(t or "[]"), sug, dark)
            except ValueError:
                pass
    finally:
        lib.close()
    rows = [r for r in rows if int(r[0]) in meta]
    if not rows:
        return None
    d = {"vid": np.array([int(r[0]) for r in rows]), "name": [meta[int(r[0])][1] or r[5] for r in rows]}
    d["A_raw"] = np.stack([tm.from_blob(r[1]) for r in rows])
    d["C_raw"] = np.stack([tm.from_blob(r[2]) for r in rows])
    d["V_raw"] = np.stack([tm.from_blob(r[3]) for r in rows])
    dm = next((len(tm.from_blob(r[4])) for r in rows if r[4]), 527)
    d["mood"] = np.stack([tm.from_blob(r[4]) if r[4] else np.full(dm, np.nan, np.float32) for r in rows])
    d["sync"] = [json.loads(r[6]) if r[6] else None for r in rows]
    d["meta"] = [meta[int(r[0])] for r in rows]
    d["rating"], d["favs"], d["genres"] = ratings, favs, genres
    return d


def _meta_block(d):
    """Categories, AMV type, anime genres / content, year and community rating. Liked files from the user's own
    folders have no description: they get the library's average (so 'no description' can't look like taste)."""
    cats, types, gen = {}, {}, {}
    rows = []
    for m in d["meta"]:
        c = json.loads(m[3] or "[]")
        ids = json.loads(m[4] or "[]")
        g = set()
        sug = dark = 0
        for a in ids:
            gg = d["genres"].get(a)
            if gg:
                g.update(gg[0])
                sug, dark = max(sug, gg[2] or 0), max(dark, gg[3] or 0)
        rows.append((c, m[2] or "AMV", g, sug, dark, m[6], m[5], m[8] == "mine" and not c and not ids))
        for x in c:
            cats[x] = cats.get(x, 0) + 1
        types[m[2] or "AMV"] = types.get(m[2] or "AMV", 0) + 1
        for x in g:
            gen[x] = gen.get(x, 0) + 1
    cat_l = sorted(k for k, n in cats.items() if n >= 10)
    type_l = sorted(types)
    gen_l = sorted(k for k, n in gen.items() if n >= 20)
    M = np.zeros((len(rows), len(cat_l) + len(type_l) + len(gen_l) + 4), np.float32)
    blank = np.array([r[7] for r in rows])
    for i, (c, t, g, sug, dark, year, comm, _) in enumerate(rows):
        for x in c:
            if x in cat_l:
                M[i, cat_l.index(x)] = 1
        M[i, len(cat_l) + type_l.index(t)] = 1
        for x in g:
            if x in gen_l:
                M[i, len(cat_l) + len(type_l) + gen_l.index(x)] = 1
        base = len(cat_l) + len(type_l) + len(gen_l)
        M[i, base] = sug > 0
        M[i, base + 1] = dark > 0
        M[i, base + 2] = ((year or 2010) - 2010) / 8.0
        M[i, base + 3] = ((comm or 3.8) - 3.8)
    if (~blank).any():
        M[blank] = M[~blank].mean(axis=0)
        M[blank, len(cat_l):len(cat_l) + len(type_l)] = 0
        for i in np.where(blank)[0]:
            M[i, len(cat_l) + type_l.index(rows[i][1])] = 1     # the type comes from the file name
    return M


def _centre(X):
    return tm_l2(X - X.mean(axis=0))


def tm_l2(v):
    n = np.linalg.norm(v, axis=-1, keepdims=True)
    return v / np.maximum(n, 1e-8)


def find_twins(d):
    """Liked files that are a library AMV: same song (MERT) AND same picture (SigLIP), checked by the amvnews number
    where both have one. Returns {mine index: library index}."""
    origin = np.array([m[8] for m in d["meta"]])
    mine = np.where(origin == "mine")[0]
    libi = np.where(origin != "mine")[0]
    out = {}
    if not len(mine) or not len(libi):
        return out, {}
    A, V = _centre(d["A_raw"]), _centre(d["V_raw"])
    known = {}
    vid_index = {int(v): i for i, v in enumerate(d["vid"])}
    for i in mine:
        t = d["meta"][i][9]
        if t and int(t) in vid_index:
            known[i] = vid_index[int(t)]
    SA = A[mine] @ A[libi].T
    SV = V[mine] @ V[libi].T
    stats = {}
    if known:
        pa = [float(A[i] @ A[j]) for i, j in known.items()]
        pv = [float(V[i] @ V[j]) for i, j in known.items()]
        stats = {"known_pairs": len(known), "audio_min": round(min(pa), 3), "audio_med": round(float(np.median(pa)), 3),
                 "visual_min": round(min(pv), 3), "visual_med": round(float(np.median(pv)), 3)}
    stats["random_audio_p99"] = round(float(np.percentile(SA, 99.9)), 3) if SA.size else None
    stats["random_visual_p99"] = round(float(np.percentile(SV, 99.9)), 3) if SV.size else None
    for r, i in enumerate(mine):
        if i in known:
            out[i] = known[i]
            continue
        both = np.minimum(SA[r] / TWIN_AUDIO, SV[r] / TWIN_VISUAL)
        j = int(both.argmax())
        if both[j] >= 1.0:
            out[i] = int(libi[j])
    stats["sound_twins"] = sum(1 for i in out if i not in known)
    return out, stats


TWIN_AUDIO = 0.80          # centred MERT cosine of the same AMV (re-encoded / re-uploaded); checked against the
TWIN_VISUAL = 0.70         # amvnews-numbered pairs every run (rank summary: twins)


def rank(eng, ka):
    import taste_model as tm
    t0 = time.time()
    ensure_tables(eng)
    d = load(eng, ka)
    if d is None:
        return
    n = len(d["vid"])
    meta = d["meta"]
    origin = np.array([m[8] for m in meta])
    twins, twin_stats = find_twins(d)
    twin_lib = {}
    for i, j in twins.items():
        twin_lib.setdefault(j, []).append(i)
    use_favs = eng.cfg.get("taste_use_favorites", True)
    # labels: +2 liked / favourite in the app, +1 in a liked folder, -1 disliked; a liked file that is a library
    # AMV teaches through the library copy (its own copy is left out, so a re-encode's look can't become "taste")
    y = np.zeros(n, np.int8)
    for i in range(n):
        v = int(d["vid"][i])
        r = d["rating"].get(v)
        if r == -1:
            y[i] = -1
        elif r == 1 or (use_favs and v in d["favs"]):
            y[i] = 2
        elif origin[i] == "mine" and i not in twins:
            y[i] = 1
        elif i in twin_lib:
            y[i] = 1
    skip = np.array([i in twins for i in range(n)])          # liked copies of library AMVs: not trained on
    for i in twins:
        r = d["rating"].get(int(d["vid"][i]))
        j = twins[i]
        if r == -1:
            y[j] = -1
        elif (r == 1 or (use_favs and int(d["vid"][i]) in d["favs"])) and y[j] >= 0:
            y[j] = 2

    A, C, V = _centre(d["A_raw"]), _centre(d["C_raw"]), _centre(d["V_raw"])
    S, s_ok = _sync_matrix(d["sync"])
    M = _meta_block(d)

    # quality: the amvnews community's own rating where there is one; otherwise (liked files, unrated AMVs) an
    # estimate learned from the rated archive: the editing measurements plus the sound and look of the video
    comm = np.array([m[5] if m[5] is not None else np.nan for m in meta], np.float64)
    years = np.array([m[6] or 0 for m in meta])
    has = ~np.isnan(comm) & s_ok & (origin != "mine")
    summary = {"amvs": int(n), "twins": twin_stats, "rated_by_community": int(has.sum())}
    if has.sum() >= 150:
        yr = np.clip((years - 2010) / 8.0, -2, 2)[:, None]
        summary["sync_vs_community_r"] = round(_cv_corr(S[has], comm[has], 30.0), 3)
        summary["year_vs_community_r"] = round(_cv_corr(yr[has], comm[has], 30.0), 3)
        f_s, w_s = _ridge_fit(S[has], comm[has], 30.0)
        summary["sync_weights"] = {k: round(float(w), 3) for k, w in zip(SYNC_KEYS, w_s)}
        sync_score = f_s(S)                                   # editing measurements alone, as the community weighs them
        Xq = np.concatenate([S, A[:, :256] * 4, V[:, :256] * 4], axis=1)
        summary["quality_vs_community_r"] = round(_cv_corr(Xq[has], comm[has], 60.0), 3)
        f_q, _ = _ridge_fit(Xq[has], comm[has], 60.0)
        quality = np.where(np.isnan(comm), f_q(Xq), comm)
    else:
        sync_score = S[:, [SYNC_KEYS.index(k) for k in ("cut_ratio", "beat_ratio", "on_rank", "xpeak")]].mean(axis=1)
        quality = np.where(np.isnan(comm), np.nanmean(comm) if (~np.isnan(comm)).any() else 0.0, comm) + 0.1 * sync_score
    sync_pct, qual_pct = _percentile(sync_score), _percentile(quality)
    prior = _z(quality)

    pos = np.where(y > 0)[0]
    neg = np.where(y < 0)[0]

    # tested on the archive copies of liked files (held out, model trained on the other liked files): song + style
    # with the quality prior ranked them at the 95th percentile (median), half of them in the top 5 %; the look and
    # the anime's description add little, so they weigh lightly in "everything"
    def space(mode):
        if mode == "audio":                    # the song (and how the editing follows it)
            return np.concatenate([A, 0.6 * C, 0.2 * S / np.sqrt(S.shape[1])], axis=1)
        return np.concatenate([A, 0.6 * C, 0.3 * V, 0.15 * M / np.sqrt(max(1, M.shape[1]) / 8),
                               0.2 * S / np.sqrt(S.shape[1])], axis=1)

    def learn(Z, train, unl):
        """Logistic taste model: liked (likes / favourites 3x) vs. the unrated library, dislikes weighted 3x."""
        w = np.zeros(n, np.float64)
        w[train] = np.where(y[train] >= 2, 3.0, 1.0)
        w[unl] = 1.0 * len(train) / max(1, unl.sum())
        w[neg] = 3.0
        yy = np.zeros(n, np.int8)
        yy[train] = 1
        dec, _ = tm.train_logreg(Z, yy, w, 3e-3)
        return dec

    def score(mode, train=None):
        Z = space(mode).astype(np.float32)
        train = pos if train is None else train
        if not len(train):
            return prior.copy(), np.zeros(n, np.int64)
        Sim = Z @ Z[train].T
        k = min(3, Sim.shape[1])
        knn = np.partition(Sim, -k, axis=1)[:, -k:].mean(axis=1)
        nearest = Sim.argmax(axis=1)
        out = 0.3 * _z(knn) if len(train) >= 3 else _z(knn)
        if len(neg):
            out -= 0.6 * _z((Z @ Z[neg].T).max(axis=1))
        if len(train) >= 3:
            out += _z(learn(Z, train, (y == 0) & ~skip))
        out += 0.6 * prior
        return out, nearest

    s_a, near_a = score("audio")
    s_m, near_m = score("mix")
    pa, pm = _percentile(s_a), _percentile(s_m)
    like_names = [d["name"][i] for i in pos]

    # held-out check, the honest way: liked AMVs that are in the archive (the library copy of a liked file, or a
    # like / favourite), each scored by a model trained without it. Median percentile among unrated archive AMVs.
    lib_pos = np.array([i for i in pos if origin[i] != "mine"])
    if len(lib_pos) >= 8:
        rng = np.random.default_rng(0)
        folds = rng.integers(0, 5, len(lib_pos))
        pool = np.where((y == 0) & ~skip & (origin != "mine"))[0]
        ranks = []
        for k in range(5):
            te = lib_pos[folds == k]
            if not len(te):
                continue
            tr = np.setdiff1d(pos, te)
            sm, _ = score("mix", tr)
            ranks += [float((sm[pool] < sm[i]).mean() * 100) for i in te]
        summary["heldout_library_median_pct"] = round(float(np.median(ranks)), 1)
        summary["heldout_library_top5"] = round(float(np.mean(np.array(ranks) >= 95)), 3)
        summary["heldout_library_n"] = len(ranks)

    # song types (calm ... intense) from each AMV's song
    labels = None
    row = eng.db.execute("SELECT value FROM meta WHERE key='mood_labels'").fetchone()
    if row:
        labels = json.loads(row[0])
    groups, ga, gm = [], [], []
    meas = ~np.isnan(d["mood"][:, 0])
    if labels and meas.sum() >= 50:
        e = np.zeros(n)
        e[meas] = tm.energy_from_mood(d["mood"][meas], labels)
        t_song = np.select([e >= tm.TYPE_EDGES[0], e >= tm.TYPE_EDGES[1], e >= tm.TYPE_EDGES[2]], [0, 1, 2], 3)
        for g, name in enumerate(tm.TYPES):
            ga.append(np.where(t_song == g, pa, -1.0))
            gm.append(np.where(t_song == g, pm, -1.0))
            liked = [d["name"][i] for i in pos if t_song[i] == g]
            groups.append((g, name, len(liked), json.dumps(liked, ensure_ascii=False)))

    def gjoin(arrs, i):
        return ",".join(f"{a[i]:.1f}" for a in arrs) if arrs else None

    liked_at = np.zeros(n, np.int64)
    for i in range(n):
        if origin[i] == "mine":
            liked_at[i] = int(meta[i][10] or 1)
    for j, mines in twin_lib.items():
        liked_at[j] = max(int(meta[i][10] or 1) for i in mines)
    rows = []
    for i in range(n):
        rows.append((int(d["vid"][i]), round(float(pa[i]), 1), round(float(pm[i]), 1),
                     like_names[near_a[i]] if like_names else None, like_names[near_m[i]] if like_names else None,
                     gjoin(ga, i), gjoin(gm, i), int(liked_at[i]), round(float(qual_pct[i]), 1),
                     round(float(sync_pct[i]), 1)))
    summary.update({"liked": int(len(pos)), "disliked": int(len(neg)), "mine": int((origin == "mine").sum()),
                    "seconds": round(time.time() - t0, 2)})
    rated = sorted((int(d["vid"][i]), int(y[i])) for i in np.where(y != 0)[0])
    sig = hashlib.sha1(json.dumps(rated).encode()).hexdigest()[:16]
    save_history(eng, sig, len(pos), len(neg), d["vid"], pa, pm)
    eng.db.executescript(REC_SCHEMA)
    eng.db.executemany("INSERT INTO taste_group_amv(id,name,size,members) VALUES(?,?,?,?)", groups)
    eng.db.executemany("INSERT INTO rec_amv(video_id,audio,mix,why_audio,why_visual,ga,gm,liked,quality,sync) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    eng.db.executemany("INSERT INTO amv_twin(mine,lib,audio,visual) VALUES(?,?,?,?)",
                       [(int(d["vid"][i]), int(d["vid"][j]), round(float(A[i] @ A[j]), 3), round(float(V[i] @ V[j]), 3))
                        for i, j in twins.items()])
    for k, v in (("amv_rank_at", str(time.time())), ("amv_taste_count", str(len(pos))),
                 ("amv_rank_summary", json.dumps(summary))):
        eng.db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
    eng.db.commit()
    print("amv ranked:", json.dumps(summary), flush=True)


HISTORY_STEP = 3600
HISTORY_KEEP_DAYS = 60


def save_history(eng, sig, liked, disliked, vids, pa, pm):
    """Hourly checkpoints of the AMV ranking (same rules as the openings' history)."""
    from array import array
    import sys
    now = time.time()
    ids = array("i", [int(v) for v in vids])
    a = array("H", [int(round(x * 10)) for x in pa])
    m = array("H", [int(round(x * 10)) for x in pm])
    if sys.byteorder != "little":
        ids.byteswap(); a.byteswap(); m.byteswap()
    last = eng.db.execute("SELECT at, sig, since FROM rec_history_amv ORDER BY at DESC LIMIT 1").fetchone()
    if last and last[1] == sig:
        return
    if last and now - (last[2] or last[0]) < HISTORY_STEP:
        eng.db.execute("UPDATE rec_history_amv SET at=?, liked=?, disliked=?, sig=?, ids=?, audio=?, mix=? WHERE at=?",
                       (now, liked, disliked, sig, ids.tobytes(), a.tobytes(), m.tobytes(), last[0]))
    else:
        eng.db.execute("INSERT INTO rec_history_amv(at,liked,disliked,sig,note,ids,audio,mix,since) VALUES(?,?,?,?,?,?,?,?,?)",
                       (now, liked, disliked, sig, None, ids.tobytes(), a.tobytes(), m.tobytes(), now))
    seen, drop = set(), []
    for (at,) in eng.db.execute("SELECT at FROM rec_history_amv ORDER BY at DESC").fetchall()[1:]:
        day = time.strftime("%Y-%m-%d", time.localtime(at))
        if at < now - 86400 and (at < now - HISTORY_KEEP_DAYS * 86400 or day in seen):
            drop.append((at,))
        if at < now - 86400:
            seen.add(day)
    eng.db.executemany("DELETE FROM rec_history_amv WHERE at=?", drop)
