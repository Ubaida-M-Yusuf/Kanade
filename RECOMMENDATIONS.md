# "For You" recommendations

Status: **built.** This describes how it works.

## What the user sees

* **For You** in the left sidebar ranks the library by how well each song fits the user's taste, with a match %
  on every card. Every normal filter works here (search, OP/ED, year, series, number, favourites and the Filters
  panel). The **Best match** sort is the default in this view.
* Three tabs: **For you** (songs not rated yet), **Liked** (likes and favourites) and **Hidden** (dislikes, each
  with an *Unhide* button).
* **👍 / 👎 on every card** (hover), in the details panel, in the right-click menu and on the **L** / **D** keys.
  A rating applies to the whole song (every version). A disliked song leaves For You at once; an **Undo** link
  is in the toast.
* **Sound / Sound + look + genre** switch: rank by how songs sound, or by sound plus the look of the video and the
  anime's genres and tags. The choice is remembered.
* **Song types:** every song is typed by its own sound as **Intense**, **Energetic**, **Mellow** or **Calm** (see
  below). *All my taste* shows the best matches of each type (two rows each, at most two songs per franchise) and
  then everything; a type chip shows all matches of that type. The number on a chip is how many of the user's
  liked songs are of that type (not how many songs the chip shows). Types can be renamed.
* The details panel explains a match: the % by sound and by sound + look + genre, the song type, and which liked
  song it sounds and looks most like.
* New results never reshuffle the page being viewed: they are used the next time For You is opened (a *Show*
  link appears in the header). The scroll position is kept when nothing changed.
* **History:** a menu next to *Teach For You* lists earlier rankings ("Today 14:05 · 120 liked"). Picking one shows
  For You as it was then (songs liked since are still left out); *Back to latest* returns. History keeps
  checkpoints, not every re-learn: while you keep rating, the newest entry is refreshed and a new one starts after
  an hour; entries older than a day are thinned to one per day, kept for 60 days.
* **Settings ▸ For You · your taste:** any number of liked folders (any drive, any video format, read-only);
  favourites can count as likes. A one-time **Install For You engine** button sets up the analysis engine.

## How it learns

Everything works on **songs**: all versions, resolutions and creditless copies of one theme count once.

| Part | What it is |
|---|---|
| Music | MERT (`m-a-p/MERT-v1-95M`, pinned revision), 3 × 10 s windows at 25/50/75 %, mid + upper layers averaged |
| Style | CLAP music checkpoint (`laion/larger_clap_music`): genre / mood / vocals embedding of the same windows |
| Song type | AudioSet classifier (`MIT/ast-finetuned-audioset-10-10-0.4593`, pinned revision) on the same windows |
| Look | SigLIP 2 (`google/siglip2-base-patch16-224`), averaged over the six frames the thumbnail is chosen from (the same frames for liked files and library videos) |
| Story | the anime's AniList genres and tags (rarer ones weigh more), release year and format, OP vs ED |
| Artists | the singers / bands credited on the theme (sound + look + genre mode); a column for each artist of a rated song |

1. **Centring.** Every embedding has the library's average subtracted before comparing. Raw music embeddings of
   any two openings look ~0.96 similar (they share one big common direction). Without centring, held-out
   favourites landed around the 31st percentile of the old ranking.
2. **Liked folders → library copies.** Liked folders often hold YouTube or fansub copies of openings that are also
   in the library. Kanade matches them by series name + OP/ED + number (`taste_match`, names only), then confirms
   by sound: the same recording scores 0.68–0.96, other songs of the same series ≤ 0.44, so 0.60 is the cut-off.
   The model then learns from the library copy, which sounds and looks like what it ranks. Liked files without a
   library copy still count through similarity.
3. **Learned model.** A small regularised logistic regression over all parts: liked songs (likes,
   favourites, library copies of liked files) are positives; disliked songs count against as strongly as a like
   counts for; every other song counts weakly against (most of a big library isn't to one person's taste). It
   trains in about a second on the CPU. Artists enter only through the songs that were rated: liking a song
   makes other songs by the same singer or band rise, disliking one makes them sink. (Songs liked later share an
   artist with an earlier like about three times as often as other songs do.)
4. **Similarity.** Closeness to the 3 nearest liked songs (keeps different tastes apart and works from the very
   first like) minus closeness to the nearest disliked song.
5. The score is the learned model plus 30 % of the similarity, shown as a percentile within the library.

**Eras.** Openings of each era share a typical sound and look (digital animation, modern mixing). A taste learned
mostly from one era would push every song of another era down, so for ranking the typical sound and look of each
5-year era is removed: songs are compared with the songs of their own time, and the release year itself counts only a
little. Measured on real later likes (train on the ratings before a point in time, look up the songs liked after it):
later likes overall ranked at a median of about 900 instead of 1,000 (of 14,000), and later likes from 2018 on at about
3,100 instead of 7,300. Finding liked-folder copies and the song types use the unadjusted sound.

**Song types.** A song's type comes from its own sound, not from which liked songs it resembles. The AudioSet
classifier (trained on human-labelled clips) scores how much a song sounds like exciting or angry music, metal,
punk, rock, drums, versus tender or sad music, lullabies, piano, ambient. Energy = log(high / low); ≥ 1.5 Intense,
≥ 0 Energetic, ≥ −2.5 Mellow, else Calm. On well-known songs it puts 21 of 23 on the right side (Death Note OP2
+3.5, One Punch Man OP1 +3.7, Clannad ED1 −4.7, Violet Evergarden ED1 −4.6). Songs analysed before the classifier
was added get their energy predicted from their music embeddings by ridge regression trained on measured songs
(correlation 0.9 with the measured energy on held-out songs), matched to the measured spread. The types don't
affect the ranking; they only label songs and split the sections.

Learning runs after 5 new ratings, after 30 s without a new one, or when the user leaves For You, never on every
click. During a long analysis it happens inside the running engine; otherwise a short ranking run starts (a few
seconds, no re-analysis).

**Measured accuracy** on a real library (held-out liked songs, 5 folds grouped by series, so a series is never in
training and test at once; percentile among all songs not used for training, 100 = top):

| Ranking | Median | In the top 5 % | In the top 10 % |
|---|---|---|---|
| Previous version (raw similarity to liked files) | 31 | – | – |
| Sound only (learned) | 76–80 | 15–20 % | 29–34 % |
| Sound + look + genre (learned) | 94–96 | 47–55 % | 66–74 % |
| Sound + look + genre + artists, more weight on genre and era (default) | 97 | 61 % | – |

A second test replays the real order of ratings: the model is trained on the likes made before a point in time
and the songs liked afterwards are looked up in its ranking (about 14,000 songs). With artists and the new
weights, those later likes ranked at a median of about 440–490 instead of 620–750, and 1.5–2× as many of them
were in the top 100. Liking some top picks keeps the remaining top picks at the top (in the test all stayed in the top 26).

Favourites and likes weigh 3× a liked-folder file: favourites are often newer than liked folders, and without the
extra weight held-out favourites ranked at a median of 71 instead of 81. Liking some of the top picks makes the
remaining top picks rise (tested: liking 10 of the top 30 moved all 20 others up; all stayed in the top 26).

## AMVs

The AMV library has its own For You (same tabs, likes, dislikes, history and song types), learned from the liked
AMV folders, likes and favourites. An AMV is ranked on its song, how well it is edited, and its quality:

| Part | What it is |
|---|---|
| Song | MERT and CLAP on 5 × 10 s windows (10–90 %) of the AMV's audio; song type from the AudioSet classifier |
| Look | SigLIP 2 on 6 frames |
| Editing | the whole AMV decoded at 64×36, 24 fps, against the song's onsets, beat grid and loudness: share of scene cuts on musical accents and on the beat (vs. chance), music strength at the cuts, visual change vs. onsets at lag 0 against other lags, motion following loudness, cut density following onset density, pace |
| Description | amvnews categories, AMV type, the anime used (their genres, tags and content marks), year |
| Quality | the amvnews community rating; for AMVs without one (liked files, unrated AMVs) an estimate from a ridge model trained on the rated archive (editing + sound + look) |

The personal score is the same recipe as for openings (a weighted logistic model, liked vs. the unrated library,
plus similarity to the closest liked AMVs, minus similarity to disliked ones) with the quality added as a prior.
*Song & quality* uses the song and the editing measurements; *Everything* also the look and the description.

**Liked files that are copies of library AMVs.** Liked folders often hold downloads of AMVs the archive also has. A
liked file is the same AMV as a library one when both carry the same amvnews number, or when both the sound and
the picture match (centred MERT cosine ≥ 0.80 and SigLIP ≥ 0.70; same-AMV pairs measure 0.997–1.0 for sound, while
the 99.9th percentile of unrelated pairs is 0.58). The copy is shown once (the library one) and teaches through it;
its own copy is left out of training so the look of a re-encode can't become "taste".

**Measured** on a test library sample of 938 AMVs (308 liked files, 630 archive AMVs):

* Liked files mostly come from a different source than the archive (video sites vs. amvnews), so a model can
  learn the source instead of the taste: scored against other liked files, held-out liked files ranked at the
  100th percentile, which says nothing. The honest test uses the 35 archive copies of liked files: each is hidden
  (with its liked copy), the model is trained on the rest, and its rank among the unrated archive AMVs is taken.
* Random ranking: 49th percentile. Song + style alone: 89th. The first design (everything weighted equally, no
  quality): 80th. Song + style + light look and editing + quality prior (shipped): **95th percentile median, 51 %
  of them in the top 5 %**. Removing the source difference by centring each source separately destroyed the
  signal (1st percentile), so it is not used.
* Quality estimate vs. the community ratings of AMVs it never saw: r = 0.35–0.50 (with sound and look); the
  editing measurements alone: r = 0.15–0.23; the year alone: r = 0.32–0.35 (older archive AMVs are rated higher).
* The settings page shows the same held-out check, recomputed on every ranking with the user's own likes.
* Speed: about 4.5 s per AMV with two decoders in parallel (the whole AMV is decoded once at low resolution), so a
  9,000-AMV archive takes about 11 hours in the background, after the openings. Progress is saved every 6 AMVs and
  continues after a restart; liked AMVs and their library copies go first, so For You works within minutes.
* With an NVIDIA card the graphics card decodes the video and three AMVs are read at once. The frames are the same
  (identical pixels on H.264, WMV, FLV, MKV and AVI files; under 0.05 of 255 on MPEG-1/4), only the decoding moves:
  2–4x faster per HD file while the processor is busy. Shrinking the frames on the card too was tested and left out,
  because it changes the pixels slightly and moves the cut count by about one per minute. The archive disk sets the
  pace while the thumbnails are being made for the first time.

## Performance

* The engine is a separate Python environment in `%LOCALAPPDATA%\Kanade\engine` (PyTorch + transformers + model
  weights), so the app itself stays small. It uses an NVIDIA GPU when present (CPU otherwise).
* **Each archive file is read once, for everything.** One sequential read covers the audio windows and the six
  frame positions; while the next file is read, five parallel workers take the frames, measure pace, prepare the
  CLAP spectrograms and write the upgraded thumbnail from the OS cache, and the GPU embeds the previous batch.
  Measured on a hard disk: ~0.45 s per video, limited by the disk (two or three readers at once are slower).
* Analysis order: the library copies of liked files and the rated / favourite videos first (For You is useful
  within minutes), then runs of 8 neighbouring files from each year folder in turn (every era early).
* Browsing never pauses the analysis; a video starting to play pauses new reads for a few seconds (15 s for VLC).
* Memory-safe: GPU memory capped at 30 % of the card and returned after every batch, small batches (retried
  smaller on a full GPU), and a hard per-process memory cap (8 GB; `KANADE_ENGINE_MEMLIMIT_GB`). Measured: about
  4.7 GB committed (GPU memory counts on Windows), 1.6 GB of RAM in use.
* Crash-safe: results are saved every 8 videos; on quit the app asks the engine to save and stop, and if the app
  disappears the engine finishes its batch and exits by itself. Only one engine runs at a time. New rankings
  replace the old ones in one transaction. Unreadable videos are retried next run.
* Incremental: after a library scan only new/changed videos are analysed; ratings and favourites only re-learn.

## Files

* `kanade/analyzer/kanade_analyzer.py`: the engine (reading, models, ranking run).
* `kanade/analyzer/taste_model.py`: the taste model (songs, centring, liked-file matching, learning, scores).
* `kanade/tastematch.py`: liked files → library candidates by name.
* `kanade/analyzer/amv_engine.py`: AMV analysis (editing measurements) and the AMV ranking.
* `kanade/recommend.py`: engine install, process supervision, reading results, importing engine thumbnails.
* `features.db` tables: `feat` (vectors), `rec` (scores per video and song type), `taste_group`, `thumb_made`,
  `meta` (progress, last ranking summary); for AMVs `amv_sync` (editing measurements), `rec_amv`, `taste_group_amv`,
  `amv_twin`, `rec_history_amv`. `library.db`: `rating`, `favorite`, `taste_match`, `amv_meta`.
