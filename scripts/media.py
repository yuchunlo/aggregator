#!/usr/bin/env python3
"""Entry point 2 (downloadsub.yml). Fetch subtitles for pending YouTube items; fall back to local ASR.
Podcast episodes (小宇宙, Firstory) go straight to ASR on their mp3/m4a.
Then, in this same process, summarize summarizes the new transcripts
(offline: no page fetches, no backfill) and the archive is written once.

Configuration is the environment (all set in downloadsub.yml): DATA_DIR,
COOKIES_PATH, MAX_ASR_TOTAL_SECONDS, WHISPER_MODEL,
WHISPER_COMPUTE_TYPE, DEEPL_API_KEY / TRANSLATE (for the summaries).

Files are {item_id}.{orig_lang}.{sub_lang}.vtt (yt-dlp's naming), which is all
summarize looks at (pick_subtitle). ASR = faster-whisper (CPU int8) on
audio from yt-dlp (YouTube) or download (podcasts), with a per-run
budget in audio-seconds -- the unit that actually has to fit.

Track priority (choose_track, shared with summarize): no machine
translation beats everything, then manual beats auto, then language.
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_mod
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


import net
import store
import summarize
import textproc
from store import (youtube_watch_url, BLANK_SUMMARY, UTC, choose_track, prune_subtitles, is_episode, is_pending, is_youtube, iso, load_doc,
                   next_data, parse_date, safe_lang, save_doc, track_rank, valid_id, walk, write_atomic)

# The JS challenge solver comes from the pinned yt-dlp-ejs package (yt-dlp[default]);
# `--remote-components ejs:github` would run unpinned code fetched at runtime.
BASE_ARGS = ["--no-progress", "--socket-timeout", "30"]
# Probe and subtitles use yt-dlp's own client choice, like the first audio way:
# a pinned client is the one YouTube refuses first (for captions: empty answers).
SUB_ARGS = ["--ignore-no-formats"]
# Ways to get a video's audio, tried in order until one downloads (YouTube.audio).
# A stream url that extracts fine can still be refused when fetched (HTTP 403),
# and which player client and protocol YouTube refuses changes every few
# months; yt-dlp never falls back to another format after a failed download.
# So each row asks for a different source of the audio:
#   default    yt-dlp's own client choice for a logged-in session (the part of
#              yt-dlp that is updated when YouTube changes; naming clients
#              here would freeze it at whatever worked when this was written)
#   hls        the m3u8 playlists of the Safari web client: fetched from other
#              urls, with other access checks, than the https formats
#   premerged  format 18 (360p video+audio in one https file), the one https
#              format served without a PO token; larger, still small enough
#   tv         the TV client, which YouTube has served without a PO token
# No --user-agent here: every client sends its own, and the stream is fetched
# with yt-dlp's current browser one.
AUDIO_LADDER = (
    ("default", ["-f", "bestaudio[abr<=64]/bestaudio/bestaudio*/best"]),
    ("hls", ["--extractor-args", "youtube:player_client=web_safari",
             "-f", "bestaudio[protocol^=m3u8]/worst[protocol^=m3u8]"]),
    ("premerged", ["-f", "18/worst[acodec!=none][vcodec!=none]"]),
    ("tv", ["--extractor-args", "youtube:player_client=tv",
            "-f", "bestaudio[abr<=64]/bestaudio/bestaudio*/best"]),
)
AUDIO_MIN_ATTEMPT = 45       # seconds: less than this left of the timeout starts no further attempt
# Every way failing with "no streams at all" is yt-dlp failing, not the video:
# YouTube's player changed and the JS challenge solver fails, so only
# storyboard images are extracted. After AUDIO_DOWN_AFTER such videos in a row
# the rest of the run downloads no audio (items stay pending): each further
# video would only cost four more extractions and raise the bot score.
NO_STREAMS = re.compile(r"^ERROR: \[youtube\] [\w-]+: (?:Requested format is not available"
                        r"|The page needs to be reloaded)", re.M)
AUDIO_DOWN_AFTER = 3
# live_status values whose video has no finished recording yet (a scheduled
# stream or premiere, or one still on air): nothing to fetch -- no captions,
# and the audio download fails ("Premieres in 31 hours") -- until it ends.
NOT_YET_AVAILABLE = {"is_upcoming": "not yet premiered", "is_live": "still live"}
EXHAUSTED_UNDER = 10 * 60    # remaining ASR budget too small for any real video
PODCAST_MAX_BYTES = 512 * 1024 * 1024
# Podcast CDNs can be slow from the runner: twice the time a YouTube download
# of that length gets, at least 10 and at most 30 minutes (net.save resumes
# broken transfers within it).
PODCAST_PATIENCE, PODCAST_MIN_TIMEOUT, PODCAST_MAX_TIMEOUT = 2, 600, 1800


@dataclass
class Limits:
    """Per-run limits; the configurable ones come from store.CFG."""
    max_items: int = 400            # pending media items looked at per run
    # The next four come from store.Config (environment); defaults live there.
    max_transcribe: int = store.Config.max_transcribe
    max_asr_total: float = store.Config.max_asr_total
    max_asr_duration: float = store.Config.max_asr_duration
    probe_timeout: float = 90
    download_timeout: float = 240
    audio_timeout: float = 300
    # Wall clock after which no further ASR job starts (the rest stay
    # pending): the job is killed at timeout-minutes (340) and a killed job
    # commits nothing, so slow or failing downloads must not run it out.
    max_run: float = 270 * 60
    whisper_model: str = store.Config.whisper_model
    whisper_compute_type: str = store.Config.whisper_compute_type
    no_transcribe: bool = False

    @classmethod
    def from_cfg(cls, cfg, **kw):
        return cls(max_asr_total=cfg.max_asr_total, max_transcribe=cfg.max_transcribe,
                   max_asr_duration=cfg.max_asr_duration, whisper_model=cfg.whisper_model,
                   whisper_compute_type=cfg.whisper_compute_type, **kw)


def _status(path) -> dict:
    """status.json, or {} when it is missing or damaged: it is only a hint."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def record_cookies(path, refused: str, now: str) -> bool:
    """Record the cookies' health for the reader: "ok", or "expired" with the
    reason. Returns True when the file was written: on a change of state, and
    every time while "expired" (the reader needs a fresh `checked_at` to tell
    a new, still refused upload from an old one). A healthy run makes no
    daily commit."""
    doc, state = _status(path), "expired" if refused else "ok"
    old = doc.get("cookies")
    if state == "ok" and isinstance(old, dict) and old.get("state") == "ok":
        return False
    doc["cookies"] = {"state": state, "checked_at": now, **({"reason": refused} if refused else {})}
    write_atomic(path, doc)
    return True


def cookies_history(path, now: datetime) -> str:
    """What status.json says about earlier runs, for the log. "ok" keeps the
    time of the first good run, "expired" that of the last bad one."""
    c = _status(path).get("cookies")
    at = parse_date(c.get("checked_at")) if isinstance(c, dict) else None
    if at is None:
        return "no earlier record"
    what = "ok since" if c.get("state") == "ok" else f"refused ({c.get('reason') or 'unknown reason'}) at"
    return f"{what} {iso(at)} ({(now - at).total_seconds() / 3600:.1f}h ago)"


# yt-dlp runs untrusted extractors against remote pages, so it gets an
# allowlisted environment (what a Python console script, deno and the runner
# need), and even from that anything that looks like a secret is dropped.
CHILD_ENV = re.compile(r"PATH|HOME|USER|LANG|LC_\w+|TZ|TERM|TMPDIR|TMP|TEMP|HF_HOME|XDG_\w+|DENO_\w+"
                       r"|LD_LIBRARY_PATH|PYTHONPATH|PYTHONHOME|pythonLocation|VIRTUAL_ENV|SSL_CERT_\w+")
SECRET_ENV = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|OPML|COOKIE|CREDENTIAL|AUTH", re.I)


def child_env() -> dict:
    return {k: v for k, v in os.environ.items() if CHILD_ENV.fullmatch(k) and not SECRET_ENV.search(k)}


def run_cmd(cmd: list[str], timeout: float) -> tuple[int | None, str, str]:
    """(returncode | None on timeout, stdout, stderr). The child gets no secrets
    (child_env); a timeout kills the whole process group so no yt-dlp
    grandchild outlives it."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True, env=child_env())
    try:
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):     # KILL reaches stragglers
            try:
                os.killpg(p.pid, sig)
            except (ProcessLookupError, PermissionError):
                break
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        try:
            out, err = p.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            out, err = "", ""
        return None, out or "", err or ""


def ytdlp(cookies: Path | None, url: str | None, *args) -> list[str]:
    """`--` ends option parsing: a url can never be read as a flag. The url
    yt-dlp gets is rebuilt from the validated video id, so it names exactly
    one video (a stored `?list=` would expand into the whole playlist and
    probe every entry until the timeout). url=None for --load-info-json runs
    (the video comes from the info file)."""
    auth = ["--cookies", str(cookies)] if cookies else []
    return ["yt-dlp", *auth, *BASE_ARGS, *args, *(["--", youtube_watch_url(url)] if url else [])]


# yt-dlp's own words when YouTube refuses the session: the login itself has
# ended, or this client must pass a bot check. Narrow on purpose: its hints for
# age-gated or members-only videos also mention --cookies, and one such video
# must not stop YouTube for the run.
LOGIN_ENDED = re.compile(r"cookies (?:are|is) no longer valid|cookies? (?:have|has) (?:likely )?been rotated", re.I)
BOT_CHECK = re.compile(r"sign in to confirm you(?:'|’)?re not a bot", re.I)


# yt-dlp's own words for a video our account may never open: it belongs to
# the channel's members. A fact about the video (BLANK), not about this run,
# so it is not retried daily. Only ERROR lines of stderr, as for cookies:
# stdout carries remote metadata (a title could say anything).
RESTRICTED = (
    ("members only", re.compile(r"^ERROR: \[youtube\] [\w-]+: (?:This video is available to this channel's members"
                                r"|Join this channel to get access to members-only content)", re.M)),
    # The runner's country is not ours to choose (GitHub-hosted), so for this
    # project a geo-block is as final as a membership wall.
    ("not available in the runner's country",
     re.compile(r"^ERROR: \[youtube\] [\w-]+: The uploader has not made this video available in your country", re.M)),
)


def restricted(stderr: str) -> str | None:
    """Why the video is closed to us for good, or None."""
    return next((why for why, rx in RESTRICTED if rx.search(stderr or "")), None)


class NoStreams(RuntimeError):
    """No way found any audio stream: yt-dlp's extraction is broken this run."""


class Restricted(RuntimeError):
    """The video is closed to our account (members only): a fact about the item."""


def why_failed(stderr: str, limit: int = 300) -> str:
    """yt-dlp's reason in one short line: its ERROR lines (the first words of
    each; a geo-block error goes on to list every country), else the end of
    stderr. Only stderr, as for refusal()."""
    lines = [l.strip() for l in (stderr or "").splitlines() if l.strip()]
    errors = [l for l in lines if l.startswith("ERROR:")] or lines[-2:]
    return " / ".join(l if len(l) <= limit else l[:limit] + "..." for l in errors) or "no output"


def discard(out_dir: Path, item_id: str) -> list[str]:
    gone = [p for pat in (f"{item_id}*.vtt", f"{item_id}*.part") for p in out_dir.glob(pat)]
    for p in gone:
        p.unlink(missing_ok=True)
    return [p.name for p in gone]


# ---- the YouTube session --------------------------------------------------------
# Which youtube.com cookies make a session "logged in" for yt-dlp (its
# _has_auth_cookies): LOGIN_INFO plus any one of the SAPISID family.
SAPISID_COOKIES = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")
# Together with those, what is renewed when a session is rotated. SIDCC is left
# out: every response renews it, so it says nothing.
SESSION_COOKIES = ("LOGIN_INFO", *SAPISID_COOKIES, "SID", "__Secure-1PSID", "__Secure-3PSID",
                   "__Secure-1PSIDTS", "__Secure-3PSIDTS")


def read_session(path: Path | None) -> dict[str, str]:
    """{name: value} of the youtube.com session cookies in a Netscape file;
    empty when there is no file or nothing usable in it."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path else []
    except OSError:
        return {}
    jar = {}
    for line in lines:
        f = line.removeprefix("#HttpOnly_").split("\t")
        if len(f) >= 7 and f[0].lstrip(".") in ("youtube.com", "www.youtube.com") and f[5] in SESSION_COOKIES and f[6]:
            jar[f[5]] = f[6]
    return jar


def logged_in(jar: dict) -> bool:
    return "LOGIN_INFO" in jar and any(k in jar for k in SAPISID_COOKIES)


def session_id(jar: dict) -> str:
    """Eight hex digits naming this export, so two runs' logs show whether
    they used the same secret. Never a cookie value: a truncated one-way hash."""
    if not jar:
        return "none"
    return hashlib.sha256("\n".join(f"{k}={jar[k]}" for k in sorted(jar)).encode()).hexdigest()[:8]


def refusal(stderr: str, before: dict, after: dict) -> str:
    """Why YouTube refuses this session, or "". `before` / `after` are the
    session cookies at the start of the run and after a call: yt-dlp writes the
    file back, so a login YouTube ended is gone from it, whether or not yt-dlp
    said so. An `after` with no session cookie at all is a write cut short (a
    killed yt-dlp), not proof. Only stderr is read: stdout carries remote
    metadata, and a video titled "cookies are no longer valid" proves nothing."""
    had = logged_in(before)
    if LOGIN_ENDED.search(stderr or "") or (had and after and not logged_in(after)):
        return "session-ended"
    if BOT_CHECK.search(stderr or ""):
        return "bot-check" if had else "not-logged-in"
    return ""


REFUSED = {
    "session-ended": "YouTube ended this login {when}: the browser it was exported from renewed the session, or "
                     "Google revoked it (compare the time with the account's security alerts). Export the cookies again",
    "bot-check": "YouTube asks for a bot check while the login cookies are still in place: likely the runner's IP "
                 "or request rate, not expired cookies. Run again later before exporting again",
    "not-logged-in": "the cookies hold no YouTube login (LOGIN_INFO and SAPISID): export them while logged in",
}


class YouTube:
    """One run's yt-dlp session. Every yt-dlp call goes through call(), the one
    place that notices a refused session, so no caller can miss it: once
    `refused` is set, nothing more is asked of YouTube in this run."""

    def __init__(self, cookies: Path | None, history: str = "no earlier record"):
        self.cookies, self.history = cookies, history
        self.start = read_session(cookies)
        self.refused = ""            # a key of REFUSED
        self.answered = 0            # videos YouTube described to us
        self.worked = ""             # the AUDIO_LADDER way that downloaded last: tried first for the next video
        self.no_streams = 0          # videos in a row whose every audio way found no streams

    def call(self, url: str | None, timeout: float, *args) -> tuple[int | None, str, str]:
        rc, out, err = run_cmd(ytdlp(self.cookies, url, *args), timeout)
        if not self.refused and (why := refusal(err, self.start, read_session(self.cookies))):
            self.refused = why
            when = f"during this run, after {self.answered} video(s)" if self.answered else "before this run"
            said = next((l.strip() for l in err.splitlines() if LOGIN_ENDED.search(l) or BOT_CHECK.search(l)),
                        why_failed(err))
            print(f"[{'BOT-CHECK' if why == 'bot-check' else 'EXPIRED'}] reason={why} id={session_id(self.start)} "
                  f"accepted={self.answered}; earlier runs: {self.history}\n    yt-dlp: {said[:300]}")
            print(f"::warning title=YouTube cookies {why}::{REFUSED[why].format(when=when)}")
        return rc, out, err

    def begin(self) -> None:
        print(f"[COOKIES] id={session_id(self.start)} login={'yes' if logged_in(self.start) else 'no'} "
              f"trigger={store.CFG.trigger}; earlier runs: {self.history}")

    def end(self) -> None:
        """How the session looks after the run. "renewed": YouTube issued new
        values, which are gone with the runner; the secret keeps the older ones."""
        now = read_session(self.cookies)
        renewed = sorted(k for k in now if now[k] != self.start.get(k))
        state = f"refused ({self.refused})" if self.refused else "ok"
        print(f"[COOKIES] end: id={session_id(self.start)} accepted={self.answered} session {state}, "
              + (f"renewed by YouTube: {', '.join(renewed)} (not saved to the secret)" if renewed else "unchanged"))
        if self.audio_down:
            print("::warning::YouTube gave no audio streams to any client: the JS challenge solver is likely "
                  "outdated; update yt-dlp[default] in requirements.txt")

    @property
    def audio_down(self) -> str:
        """Why no more audio is downloaded this run, or ""."""
        return "YouTube audio extraction broken this run (yt-dlp outdated?)" if self.no_streams >= AUDIO_DOWN_AFTER else ""

    def track(self, url, out_dir: Path, item_id, orig, manual, lang, info_file, timeout):
        """Write the chosen subtitle track: from the probe's info JSON (no second
        extraction), then once from the url (fresh extraction, e.g. for a stale
        PO token) unless the first run settled it. (rc, stdout, stderr) of the last run."""
        args = [*SUB_ARGS, "--skip-download", "--write-sub" if manual else "--write-auto-sub",
                "--sub-langs", lang, "--sub-format", "vtt",
                "-o", str(out_dir / f"{item_id}.{orig or 'und'}.%(ext)s")]   # orig is safe_lang'd
        rc, out, err = self.call(None, timeout, "--load-info-json", str(info_file), *args)
        if (rc == 0 and any(out_dir.glob(f"{item_id}*.vtt"))) or self.refused or no_such_track(out, err):
            return rc, out, err
        discard(out_dir, item_id)
        return self.call(url, timeout, *args)

    def audio(self, url: str):
        """The audio by the first way in AUDIO_LADDER that downloads. `timeout`
        covers all attempts together. The ladder stops early for what no other
        way can change: the video is closed to us (Restricted), the session is
        refused, or the time is up. What refuses one video refuses the next, so
        the way that worked goes first for the rest of the run: the failing ways
        cost their requests and their share of the timeout once, not per video."""
        def fetch(d: Path, timeout: float) -> Path:
            deadline, tried, all_no_streams = time.monotonic() + timeout, [], True
            for name, args in sorted(AUDIO_LADDER, key=lambda way: way[0] != self.worked):
                left = deadline - time.monotonic()
                if tried and left < AUDIO_MIN_ATTEMPT:
                    break
                for p in d.glob("audio.*"):          # what a failed attempt left behind
                    p.unlink(missing_ok=True)
                rc, out, err = self.call(url, left, *args, "-o", f"{d}/audio.%(ext)s")
                if why := restricted(err):
                    raise Restricted(why)
                files = sorted(p for p in d.glob("audio.*") if p.suffix not in (".part", ".ytdl"))
                if rc == 0 and files:
                    if tried:
                        print(f"[AUDIO] {name} worked after: {'; '.join(tried)}")
                    self.worked, self.no_streams = name, 0
                    return files[0]
                if rc is None:
                    tried.append(f"{name}: timed out")
                    break
                tried.append(f"{name}: {why_failed(err)}")
                all_no_streams &= bool(NO_STREAMS.search(err or ""))
                if self.refused:
                    break
            if all_no_streams and len(tried) == len(AUDIO_LADDER):
                self.no_streams += 1
                raise NoStreams("no audio streams from any client: " + "; ".join(tried))
            raise RuntimeError("audio download failed: " + "; ".join(tried))
        return fetch


# ---- ASR --------------------------------------------------------------------

def ts(sec: float) -> str:
    ms = int(round(max(sec, 0.0) * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def to_vtt(segments) -> str:
    """(start, end, text) -> WebVTT; overlapping/inverted cues are clamped.
    A cue with the same text as the one before it extends that cue instead of
    repeating it: Whisper's hallucination loops emit one line many times."""
    lines, prev, last = ["WEBVTT", ""], 0.0, None
    for start, end, text in segments:
        text = " ".join(str(text).split())
        if not text:
            continue
        start = max(float(start), 0.0, prev)
        end = float(end) if float(end) > start else start + 0.5
        if text == last:
            lines[-3] = lines[-3].split(" --> ")[0] + f" --> {ts(end)}"
        else:
            lines += [f"{ts(start)} --> {ts(end)}", text, ""]
        prev, last = end, text
    return "\n".join(lines) if len(lines) > 2 else ""


# ---- podcast episodes -> audio --------------------------------------------------
# Podcast episode pages -> their audio file (mp3 / m4a), for ASR.
#
# 小宇宙  www.xiaoyuzhoufm.com/episode/<id>   og:audio (.m4a) in the page
# Firstory open.firstory.fm|me/story/<id>     the episode's entry in the show's
#                                              RSS (feed.firstory.me/rss/user/<uid>,
#                                              linked from the page): enclosure and
#                                              itunes:duration; else an audio url in
#                                              the page, duration unknown
#
# Duration only ever comes from a field that means duration (__NEXT_DATA__
# `duration`, itunes:duration) or from the audio itself: the clock times a
# page shows are publish times. Whatever the page said, the length stored
# after ASR is the measured audio length.
#
# Only the episode page and the feed it names are fetched. The audio url is
# remote data: resolve_episode requires public addresses, and the audio is
# fetched through net.save, which re-checks every hop.
AUDIO_EXT = (".mp3", ".m4a", ".aac")
OG_AUDIO_KEYS = ("og:audio", "og:audio:url", "og:audio:secure_url")
_TOKEN_SPLIT = re.compile(r"""[\s"'<>\\]+""")
FIRSTORY_RSS_RE = re.compile(r"https?://feed\.firstory\.me/rss/user/[0-9a-z]{10,40}", re.I)
MINUTES_RE = re.compile(r"(\d{1,4})\s*分钟")
POD_TIMEOUT = 35
POD_LANG = "zh-CN,zh-TW;q=0.9,en;q=0.8"


@dataclass
class Episode:
    audio_url: str
    duration: float = 0.0      # seconds, 0 = unknown
    lang: str | None = None    # hint only; whisper detects


def hms(value) -> float:
    """itunes:duration -- '2588', '43:08' or '00:43:08' -> seconds."""
    s = str(value or "").strip()
    try:
        parts = [float(p) for p in s.split(":")]
    except ValueError:
        return 0.0
    if not parts or len(parts) > 3:
        return 0.0
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return max(sec, 0.0)


class EpisodeUnreachable(RuntimeError):
    """The episode page (or the feed it names) could not be read this run:
    transient, the item stays pending. Distinct from a page that loads and has
    no audio, which is the episode's own nature."""


def _pod_get(url: str, raw: bool = False):
    """The page text (bytes when `raw`); empty when it is gone (404/410).
    Anything else that is not a 200 (no answer, refused, 403, 5xx...) raises
    EpisodeUnreachable."""
    r = net.get(url, POD_TIMEOUT, lang=POD_LANG, retries=2)
    if r is not None and r.status == 200:
        return r.content if raw else r.text
    if r is not None and r.status in (404, 410):
        return b"" if raw else ""
    raise EpisodeUnreachable(f"HTTP {r.status}" if r is not None else "no response")


def is_audio_url(url: str) -> bool:
    """http(s) url whose path (before any query) ends in an audio extension."""
    path = url.split("?", 1)[0].split("#", 1)[0].lower()
    return url[:8].lower().startswith(("http://", "https://")) and path.endswith(AUDIO_EXT)


def _audio_in_page(page: str) -> str:
    """og:audio, else the first audio url anywhere in the page (JSON-escaped
    slashes included). Token scan, linear in the page size: a regex here
    would be quadratic on a long run of url-like text."""
    if tags := textproc.meta_tags(page, OG_AUDIO_KEYS):
        return html_mod.unescape(tags[0][1])
    for tok in _TOKEN_SPLIT.split(page.replace("\\u002F", "/").replace("\\/", "/")):
        if (i := store.ascii_lower(tok).find("http")) >= 0 and is_audio_url(tok[i:]):
            return html_mod.unescape(tok[i:])
    return ""


def _xiaoyuzhou(url: str, eid: str) -> Episode | None:
    page = _pod_get(url)
    audio = _audio_in_page(page)
    if not audio:
        return None
    duration = 0.0
    for d in walk(next_data(page)):
        if d.get("eid") == eid and isinstance(d.get("duration"), (int, float)):
            duration = float(d["duration"])
            break
    if not duration and (m := MINUTES_RE.search(page)):
        duration = int(m[1]) * 60.0
    return Episode(audio, duration, "zh")


def _firstory_entry(page: str, sid: str) -> Episode | None:
    """The episode's <enclosure> and itunes:duration in the show's RSS, or
    None when the page names no feed or the feed has no audio for `sid`.
    Raises EpisodeUnreachable when the feed cannot be read."""
    feed = FIRSTORY_RSS_RE.search(page)
    if not feed:
        return None
    parsed = store.parse_feed(_pod_get(feed[0], raw=True))
    for e in parsed.entries:
        where = " ".join(str(e.get(k, "")) for k in ("id", "link", "guid"))
        where += " " + " ".join(str(l.get("href", "")) for l in e.get("links", []))
        if sid.lower() not in where.lower():
            continue
        for l in list(e.get("enclosures", [])) + list(e.get("links", [])):
            href = l.get("href") or l.get("url") or ""
            if href and (str(l.get("type", "")).startswith("audio") or is_audio_url(href)):
                return Episode(href, hms(e.get("itunes_duration")), "zh")
    return None


def _firstory(url: str, sid: str) -> Episode | None:
    """The RSS entry first (it is the only source of the duration); the
    page's own audio url when the feed is missing, unreadable or lacks the
    episode -- then the duration is unknown and the audio measures it."""
    page = _pod_get(url)
    audio = _audio_in_page(page)
    try:
        if ep := _firstory_entry(page, sid):
            return ep
    except EpisodeUnreachable:
        if not audio:
            raise
    return Episode(audio, 0.0, "zh") if audio else None


def resolve_episode(url: str) -> Episode | None:
    """The episode's audio, or None when the episode has none we may use (no
    audio on the page, page gone, audio on a non-public address). Raises
    EpisodeUnreachable when the page could not be read."""
    m = store.EPISODE_RE.match(url or "")
    if not m:
        return None
    ep = _xiaoyuzhou(url, m[1]) if m[1] else _firstory(url, m[2])
    if ep and net.safe_url(ep.audio_url):
        return ep
    return None


class NoSpeech(RuntimeError):
    """The audio has nothing to transcribe: a fact about the item."""


class TooLong(RuntimeError):
    """Longer than --max-asr-duration: a fact about the item."""


_models = {}


def transcribe(fetch, out_dir: Path, item_id, orig, a, duration) -> tuple[Path, float]:
    """(vtt path, audio seconds). `fetch(dir, seconds)` puts the audio in dir
    and returns its path. NoSpeech / TooLong are permanent; anything else
    (missing whisper, download failure, timeout) is transient."""
    from faster_whisper import WhisperModel
    with tempfile.TemporaryDirectory(prefix=f"asr-{item_id}-") as d:
        # ~1s of download per 4s of audio, floor --audio-timeout, cap 45 min
        timeout = min(max(a.audio_timeout, duration * 0.25), 45 * 60) if duration else a.audio_timeout
        audio = fetch(Path(d), timeout)
        key = (a.whisper_model, a.whisper_compute_type)
        if key not in _models:
            _models[key] = WhisperModel(a.whisper_model, device="cpu", compute_type=key[1],
                                        cpu_threads=os.cpu_count() or 2)
        # PyAV inside faster-whisper decodes the stream as-is; no ffmpeg needed.
        segs, info = _models[key].transcribe(str(audio), beam_size=1, vad_filter=True,
                                             condition_on_previous_text=False)
        if a.max_asr_duration and (info.duration or 0) > a.max_asr_duration:
            raise TooLong(f"too long for ASR: {info.duration / 60:.0f} min")
        detected = safe_lang(info.language)
        vtt = to_vtt((s.start, s.end, s.text) for s in segs)
    if not vtt:
        raise NoSpeech("no speech segments")
    path = out_dir / f"{item_id}.{safe_lang(orig, detected)}.{detected}.vtt"
    path.write_text(vtt, encoding="utf-8")
    return path, float(info.duration or 0)


def direct_audio(url: str):
    """A podcast file, through net.save: every redirect hop and every
    connection is held to public addresses, unlike a yt-dlp download; a
    broken transfer is resumed, and a failure says why."""
    def fetch(d: Path, timeout: float) -> Path:
        ext = Path(url.split("?", 1)[0]).suffix.lower()
        dest = d / ("audio" + (ext if ext in (".mp3", ".m4a", ".aac") else ".bin"))
        timeout = min(max(timeout * PODCAST_PATIENCE, PODCAST_MIN_TIMEOUT), PODCAST_MAX_TIMEOUT)
        if why := net.save(url, dest, timeout, PODCAST_MAX_BYTES):
            raise RuntimeError(f"audio download failed: {why}")
        return dest
    return fetch


class Budget:
    def __init__(self, a):
        self.a, self.count, self.spent, self.hit_wall = a, 0, 0.0, False
        self.started = time.monotonic()

    def left(self) -> float:
        return self.a.max_asr_total - self.spent if self.a.max_asr_total else float("inf")

    def stop(self) -> bool:
        """Turned something away for budget, and what's left fits no video."""
        return self.hit_wall and self.left() <= EXHAUSTED_UNDER

    def refuse(self, duration) -> tuple[str, bool] | None:
        """(reason, permanent). Only the video's own length is permanent; the
        rest is about this run and must leave the item pending."""
        a = self.a
        if a.no_transcribe:
            return "transcription disabled", False
        if importlib.util.find_spec("faster_whisper") is None:
            return "faster-whisper not installed", False
        if a.max_transcribe and self.count >= a.max_transcribe:
            return "per-run item cap reached", False
        if a.max_run and time.monotonic() - self.started > a.max_run:
            return f"run time limit reached ({a.max_run / 60:.0f} min)", False
        if a.max_asr_duration and duration > a.max_asr_duration:
            return f"{duration / 60:.0f} min > {a.max_asr_duration / 60:.0f} min cap", True
        if a.max_asr_total and duration > self.left():
            self.hit_wall = True
            return f"{duration / 60:.0f} min > {self.left() / 60:.0f} min budget left", False
        return None

    def __str__(self):
        return f"asr={self.count} audio={self.spent / 60:.0f}min" + (
            f"/{self.a.max_asr_total / 60:.0f}min" if self.a.max_asr_total else "")


def asr(item, orig, duration, a, budget, out_dir, n, fetch, is_podcast=False, blocked: str = "") -> bool:
    """Returns whether the item changed (a blank summary, or the length
    measured from the transcribed audio). Only the item's own nature ends it
    (BLANK): no speech, members only, or -- for a video -- longer than the cap. A podcast
    over the cap, and every run-level failure, stays pending. `blocked`: why
    nothing can be downloaded for it in this run."""
    item_id = item["id"]
    if refused := budget.refuse(duration) or (blocked and (blocked, False)):
        why, permanent = refused
        blank = permanent and not is_podcast
        print(f"[ASR-SKIP] {item_id}: {why}" + ("" if blank else " (kept pending)"))
    else:
        try:
            path, secs = transcribe(fetch, out_dir, item_id, orig, a, duration)
            budget.count += 1
            budget.spent += max(secs or duration, 0.0)
            n["succeeded"] += 1
            prune_subtitles(out_dir, item_id)
            print(f"[ASR] {item_id}: {path.name} ({(secs or duration) / 60:.0f}min, {budget})")
            # The decoded audio is the ground truth for the length shown.
            if secs and item.get("length") != int(secs):
                item["length"] = int(secs)
                return True
            return False
        except Exception as e:
            blank = isinstance(e, (NoSpeech, Restricted)) or (isinstance(e, TooLong) and not is_podcast)
            print(f"[ASR-FAILED] {item_id}: {type(e).__name__}: {e}" + ("" if blank else " (kept pending)"))
        discard(out_dir, item_id)
    if blank:
        item["summary"] = BLANK_SUMMARY
        n["no_subs"] += 1
        return True
    n["deferred"] += 1
    return False


def closed(item, err, out_dir, n) -> bool:
    """True (item blanked) when yt-dlp's stderr says the video is closed to
    our account for good; one rule for the probe and the track download."""
    why = restricted(err)
    if why:
        discard(out_dir, item["id"])
        item["summary"] = BLANK_SUMMARY
        n["no_subs"] += 1
        print(f"[RESTRICTED] {item['id']}: {why} -> blank")
    return bool(why)


def podcast_asr(item, a, budget, out_dir, n) -> bool:
    """Resolve the episode page to its mp3/m4a, then the shared ASR path."""
    url, item_id = item["url"], item["id"]
    try:
        ep = resolve_episode(url)
    except Exception as e:      # unreachable or a parser error: not the episode's fault
        n["failed"] += 1
        print(f"[PODCAST] {item_id}: could not read {url}: {type(e).__name__}: {e} (kept pending, retried next run)")
        return False
    if ep is None:              # the page loaded and has no usable audio
        item["summary"] = BLANK_SUMMARY
        n["no_audio"] += 1
        print(f"[PODCAST] {item_id}: no audio found on {url} -> blank")
        return True
    dirty = False
    if ep.duration and item.get("length") != int(ep.duration):
        item["length"] = int(ep.duration)          # stored for the frontend
        dirty = True
    print(f"[PODCAST] {item_id}: {ep.audio_url} ({ep.duration / 60:.0f}min)")
    return asr(item, ep.lang, ep.duration, a, budget, out_dir, n,
               direct_audio(ep.audio_url), is_podcast=True) or dirty


def remove_orphans(out_dir: Path, ids: set) -> int:
    """Delete .vtt files whose item left the archive. An empty id set (a
    missing or empty archive) deletes nothing."""
    orphans = [p for p in out_dir.glob("*.vtt") if ids and p.name.split(".", 1)[0] not in ids]
    for p in orphans:
        p.unlink()
    return len(orphans)


# yt-dlp's words when a subtitle url answers 200 with an empty body (YouTube's
# answer to a timedtext request it will not serve). Only ERROR lines.
EMPTY_TRACK = re.compile(r"^ERROR: .*Did not get any data blocks", re.M)


def empty_track(stderr: str) -> bool:
    return bool(EMPTY_TRACK.search(stderr or ""))


def no_such_track(out: str, err: str) -> bool:
    return "no subtitles for the requested languages" in (out + err).lower()


def youtube_item(item, yt: YouTube, a, budget, out_dir: Path, n) -> bool:
    """One video: probe, then its best subtitle track, else ASR. Returns
    whether the item changed. A refused session leaves it pending."""
    url, item_id = item["url"], item["id"]
    n["probed"] += 1
    rc, out, err = yt.call(url, a.probe_timeout, *SUB_ARGS, "--skip-download", "--dump-json")
    if yt.refused:
        return False
    try:
        line = out.strip().splitlines()[-1] if rc == 0 else ""
        info = json.loads(line) if line else None
    except (ValueError, IndexError):
        info = None
    if not isinstance(info, dict):
        if closed(item, err, out_dir, n):
            return True
        n["failed"] += 1
        print(f"[FAILED] {item_id}: probe failed (exit {rc}): {why_failed(err)}")
        return False
    yt.answered += 1
    # Before anything else: an upcoming or live video has no recording
    # to caption or transcribe, and its duration is not the video's yet.
    status = "is_live" if info.get("is_live") else str(info.get("live_status") or "")
    if why := NOT_YET_AVAILABLE.get(status):
        n["deferred"] += 1
        print(f"[WAIT] {item_id}: {why} (kept pending)")
        return False
    orig = safe_lang(info.get("language"), None) if info.get("language") else None
    try:
        duration = max(float(info.get("duration") or 0), 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    dirty = bool(duration) and item.get("length") != int(duration)
    if dirty:
        item["length"] = int(duration)              # stored for the frontend
    fallback = lambda: asr(item, orig, duration, a, budget, out_dir, n, yt.audio(url), blocked=yt.audio_down) or dirty

    # track keys come from remote metadata and become a --sub-langs regex
    tracks = [{k: v for k, v in (info.get(f) or {}).items() if safe_lang(k, None)}
              for f in ("subtitles", "automatic_captions")]
    choice = choose_track(*tracks, orig)
    if choice is None:
        return fallback()
    manual, lang = choice
    print(f"[TRACK] {item_id}: {lang} ({'manual' if manual else 'auto'}, orig={orig}, "
          f"rank={track_rank(lang, orig, manual)})")
    # The info JSON can carry session cookies: it lives in a private (0700)
    # temp dir outside the repository, never next to the committed files.
    with tempfile.TemporaryDirectory(prefix="ytinfo-") as d:
        info_file = Path(d) / "info.json"
        info_file.write_text(line, encoding="utf-8")
        rc, out, err = yt.track(url, out_dir, item_id, orig, manual, lang, info_file, a.download_timeout)
    if rc == 0 and any(out_dir.glob(f"{item_id}*.vtt")):
        n["succeeded"] += 1
        prune_subtitles(out_dir, item_id)
    elif yt.refused:
        discard(out_dir, item_id)
    elif rc is None:
        n["failed"] += 1
        print(f"[TIMEOUT] {item_id}: cleaned {discard(out_dir, item_id)}")
    elif rc == 0 and no_such_track(out, err):
        return fallback()
    elif empty_track(err):
        # Empty twice (info JSON and a fresh extraction): as good as no captions.
        discard(out_dir, item_id)
        print(f"[EMPTY] {item_id}: subtitle track came back empty -> ASR")
        return fallback()
    elif closed(item, err, out_dir, n):
        return True
    else:
        n["failed"] += 1
        print(f"[FAILED] {item_id} (exit {rc}): {why_failed(err)}")
    return dirty


def main(argv=None, limits: Limits | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--no-transcribe", action="store_true", help="subtitles only, no ASR")
    ap.add_argument("--no-summarize", action="store_true", help="do not summarize the new transcripts")
    args = ap.parse_args(argv)
    cfg = store.configure()
    a = limits or Limits.from_cfg(cfg, no_transcribe=args.no_transcribe)

    archive, out_dir, cookies = cfg.archive, cfg.subtitles, cfg.cookies_path
    if cookies and not cookies.is_file():
        print(f"WARNING: {cookies} not found; YouTube without cookies")
        cookies = None
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = load_doc(archive)
    if n := remove_orphans(out_dir, {it.get("id") for it in doc["items"]}):
        print(f"[CLEANUP] removed {n} orphaned subtitle file(s)")
    # One subtitle per id: files left by an earlier track choice go too.
    have = Counter(p.name.split(".", 1)[0] for p in out_dir.glob("*.vtt"))
    if extra := [x for i, files in have.items() if files > 1 for x in prune_subtitles(out_dir, i)]:
        print(f"[CLEANUP] removed {len(extra)} lower-ranked subtitle file(s)")
    budget, n, dirty = Budget(a), Counter(), False
    yt = YouTube(cookies, cookies_history(cfg.status_file, datetime.now(UTC)))

    todo = [it for it in doc["items"] if valid_id(it.get("id")) and is_pending(it)
            and (is_youtube(it["url"]) or is_episode(it["url"])) and it["id"] not in have]
    todo.sort(key=lambda it: summarize._ts(it.get("published_at")), reverse=True)   # newest first
    todo = todo[:a.max_items]
    if any(is_youtube(it["url"]) for it in todo):
        yt.begin()
    for item in todo:
        if budget.stop():
            print(f"[BUDGET] {budget.left() / 60:.0f} min of ASR left; rest stay pending")
            break
        podcast = is_episode(item["url"])
        if yt.refused and not podcast:       # podcasts need no YouTube session: they carry on
            n["skipped"] += 1
            continue
        n["processed"] += 1
        dirty |= podcast_asr(item, a, budget, out_dir, n) if podcast else youtube_item(item, yt, a, budget, out_dir, n)

    if n["skipped"]:
        print(f"::warning::YouTube session refused: {n['skipped']} video(s) not tried, kept for the next run")
    if n["probed"]:                          # the only evidence about the cookies
        yt.end()
        record_cookies(cfg.status_file, yt.refused, datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
    print(f"[MEDIA] done {dict(n)} ({budget})")
    if args.no_summarize:
        if dirty:
            save_doc(archive, doc)
    else:                                   # one archive write for both steps
        summarize.run(archive, doc, 0, offline_only=True, do_backfill=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
