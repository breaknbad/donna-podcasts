#!/usr/bin/python3
"""Watch feed state: thumbs-downs, watches and saved links from the Watch iPad app.

Used by Wit's /api/watch/* routes (jarvis/watch_feed.py loads this file) and by
build_watch.py. Two private files live next to it (gitignored, never published):

  feedback.json  {"down": [id], "watched": [id], "down_channels": {channel_id: n},
                  "channel_names": {channel_id: name}, "events": [{type, id, channel_id, channel, ts}]}
  saved.json     {"items": [feed item, ...]}   newest first, same shape as watch.json items
                  plus "url", "kind" ("youtube" | "x" | "web") and "saved_at".
                  "published" is the original post date when it could be found
                  ("published_known": true), otherwise the save time.
                  "kept": true (the app's Keep button) means never expire and never
                  drop for watched or down; only feedback type "unkeep" clears it.
  history.json   {"items": [feed item + "watched_at", "watch_kind" ("learn" | "fun"),
                  "takeaways": [lines], "takeaways_status"]}   everything he finished,
                  newest first. A "learn" watch gets 3 to 5 takeaways written from the
                  YouTube transcript by a separate job (`watch_store.py takeaways <id>`),
                  so the feedback route answers right away.

Both processes that answer the routes (Brain and the health inbox) can write, so
every read-modify-write holds an exclusive file lock.
"""
import fcntl
import hashlib
import html
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
FEEDBACK = os.path.join(HERE, "feedback.json")
SAVED = os.path.join(HERE, "saved.json")
HISTORY = os.path.join(HERE, "history.json")
WATCH_JSON = os.path.join(HERE, "watch.json")
TAKEAWAY_LOG = os.path.join(HERE, "takeaways.log")
CLAUDE = "/opt/homebrew/bin/claude"
YTDLP = "/opt/homebrew/bin/yt-dlp"
MAX_HISTORY = 2000
LOCK = os.path.join(HERE, ".state.lock")
REBUILD = os.path.join(HERE, "rebuild_soon.py")
SAVED_DAYS = 30
MAX_EVENTS = 2000
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Safari/605.1.15"


def _now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _save(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


@contextmanager
def _locked():
    with open(LOCK, "a") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def load_feedback():
    fb = _load(FEEDBACK, {})
    fb.setdefault("down", [])
    fb.setdefault("watched", [])
    fb.setdefault("down_channels", {})
    fb.setdefault("channel_names", {})
    fb.setdefault("events", [])
    return fb


# ---------------------------------------------------------------- feedback

FEEDBACK_TYPES = ("down", "watched", "undown", "unkeep")


def record_feedback(body):
    """POST /api/watch/feedback. Returns (status, reply)."""
    typ = str(body.get("type") or "").strip()
    vid = str(body.get("id") or "").strip()
    if typ not in FEEDBACK_TYPES or not vid:
        return 400, {"ok": False, "error": "need type %s and id" % "|".join(FEEDBACK_TYPES)}
    if typ == "unkeep":
        return unkeep(vid, str(body.get("url") or "").strip())
    ch = str(body.get("channel_id") or "").strip()
    name = str(body.get("channel") or "").strip()
    ts = _ts(body.get("ts"))
    kind = str(body.get("kind") or "").strip().lower()
    if kind not in ("learn", "fun"):
        kind = ""
    learn_job = False
    with _locked():
        fb = load_feedback()
        if not ch:  # the app may leave it out; look it up from what the build has seen
            ch = _channel_for(vid) or ""
        if typ == "down":
            if vid not in fb["down"]:
                fb["down"].append(vid)
                if ch:
                    fb["down_channels"][ch] = int(fb["down_channels"].get(ch, 0)) + 1
        elif typ == "undown":
            # Undo covers both a thumbs-down and a Done (the app sends undown for either)
            if vid in fb["watched"]:
                fb["watched"].remove(vid)
            if vid in fb["down"]:
                fb["down"].remove(vid)
                if ch and int(fb["down_channels"].get(ch, 0)) > 0:
                    fb["down_channels"][ch] = int(fb["down_channels"][ch]) - 1
                    if fb["down_channels"][ch] <= 0:
                        del fb["down_channels"][ch]
        else:
            if vid not in fb["watched"]:
                fb["watched"].append(vid)
        if ch and name:
            fb["channel_names"][ch] = name
        ev = {"type": typ, "id": vid, "channel_id": ch, "channel": name, "ts": ts}
        if typ == "watched" and kind:
            ev["kind"] = kind
        fb["events"].append(ev)
        fb["events"] = fb["events"][-MAX_EVENTS:]
        _save(FEEDBACK, fb)
        if typ == "watched":
            learn_job = _add_history(vid, kind or "fun", ts, body.get("item"), ch, name)
        elif typ == "undown":
            _drop_history(vid)
    if learn_job:
        start_takeaways(vid)
    return 200, {"ok": True}


def _channel_for(vid):
    seen = _load(os.path.join(HERE, ".cache", "seen_channels.json"), {})
    if vid in seen:
        return seen[vid]
    for it in _load(SAVED, {}).get("items", []):
        if it.get("id") == vid:
            return it.get("channel_id")
    return None


# ---------------------------------------------------------------- watched history

def _find_item(vid):
    """What the feed or the saved list knows about a video, or None."""
    for it in _load(SAVED, {}).get("items", []):
        if it.get("id") == vid:
            return dict(it)
    for it in _load(WATCH_JSON, {}).get("items", []):
        if it.get("id") == vid:
            return dict(it)
    return None


def _add_history(vid, kind, ts, hint, ch, name):
    """Call with the lock held. Adds or refreshes the entry (a rewatch moves it to the top).
    Returns True when a takeaway job should start."""
    data = _load(HISTORY, {"items": []})
    items = data.get("items", [])
    old = next((it for it in items if it.get("id") == vid), None)
    entry = old or _find_item(vid) or {"id": vid, "title": "", "channel": name, "channel_id": ch}
    if isinstance(hint, dict):  # the app sends what its card showed; fills gaps only
        for k in ("title", "channel", "channel_id", "thumb", "minutes", "url", "published", "kind"):
            v = hint.get(k)
            if v not in (None, "") and not entry.get(k):
                entry[k] = v
    if ch and not entry.get("channel_id"):
        entry["channel_id"] = ch
    if name and not entry.get("channel"):
        entry["channel"] = name
    if not entry.get("url") and youtube_id("https://youtu.be/" + vid) == vid and not vid.startswith(("x:", "web:")):
        entry["url"] = "https://www.youtube.com/watch?v=" + vid
    if not entry.get("kind"):
        entry["kind"] = "youtube"
    entry["watched_at"] = ts
    entry["watch_kind"] = kind
    items = [entry] + [it for it in items if it.get("id") != vid]
    data["items"] = items[:MAX_HISTORY]
    if kind == "learn" and not entry.get("takeaways") and entry.get("takeaways_status") != "running":
        entry["takeaways_status"] = "pending"
        entry["takeaways_started"] = _now_iso()
        _save(HISTORY, data)
        return True
    _save(HISTORY, data)
    return False


def _drop_history(vid):
    """Call with the lock held. Undo of a Done takes it off the Watched list."""
    data = _load(HISTORY, {"items": []})
    items = [it for it in data.get("items", []) if it.get("id") != vid]
    if len(items) != len(data.get("items", [])):
        data["items"] = items
        _save(HISTORY, data)


def _age_s(iso):
    try:
        d = datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - d).total_seconds()
    except ValueError:
        return 1e9


def list_history():
    """GET /api/watch/history. Newest first. "kind" is learn or fun here; the link type
    (youtube, x, web) is in "link_kind". A learn video whose takeaways got stuck or failed
    is retried (at most 3 tries, 10 minutes apart, 40 if one is still running)."""
    retry = []
    with _locked():
        data = _load(HISTORY, {"items": []})
        changed = False
        for it in data.get("items", []):
            if it.get("watch_kind") != "learn" or it.get("takeaways"):
                continue
            st = it.get("takeaways_status")
            tries = int(it.get("takeaways_tries") or 0)
            stale = 2400 if st == "running" else 600   # whisper on a long video takes a while
            if st in ("pending", "running", "failed") and tries < 3 and _age_s(it.get("takeaways_started")) > stale:
                it["takeaways_status"] = "pending"
                it["takeaways_started"] = _now_iso()
                retry.append(it["id"])
                changed = True
        if changed:
            _save(HISTORY, data)
    for vid in retry:
        start_takeaways(vid)
    out = []
    for it in data.get("items", []):
        o = public(it)
        for k in ("watch_kind", "takeaways_started", "takeaways_tries"):
            o.pop(k, None)
        o["link_kind"] = it.get("kind") or "youtube"
        o["kind"] = it.get("watch_kind") or "fun"
        o["takeaways"] = it.get("takeaways") or []
        o.setdefault("takeaways_status", "done" if o["takeaways"] else "none")
        out.append(o)
    out.sort(key=lambda o: str(o.get("watched_at") or ""), reverse=True)
    return 200, {"items": out}


def start_takeaways(vid):
    """Separate process, so the feedback route answers right away."""
    try:
        log = open(TAKEAWAY_LOG, "a")
        subprocess.Popen(["/usr/bin/python3", os.path.abspath(__file__), "takeaways", vid],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                         start_new_session=True, close_fds=True, cwd=HERE)
        log.close()
    except Exception as e:
        print("watch takeaways kick failed: %s" % e, file=sys.stderr)


ABOUT_MATTHEW = (
    "Matthew is CEO of BnB, a sports card company (buying, grading, selling and breaking cards), "
    "and he is building AI tools (Claude based agents and apps) and Retina, a company making a "
    "card-sorting robot. He trains (lifting, fitness, recovery) and likes business and scaling, "
    "science and how things work, history, chess and college football."
)

TAKEAWAY_PROMPT = """%s

He just finished the video below and said he learned something from it. Write 3 to 5
takeaways he can keep. Each one is one or two short plain sentences (under 35 words),
practical and specific to what the video actually said: a fact, a method, a number, a
decision rule. Where it honestly fits, tie it to what he does (BnB sports cards, his AI
tools, Retina's card-sorting robot, his training); never force a tie that is not there.
No hype, no dashes of any kind, no "the video says", no quotes around lines.

Reply with ONLY a JSON array of strings, nothing else.

Title: %s
Channel: %s
%s:
%s
"""


def _vtt_text(path):
    """Auto subtitles repeat each line as it scrolls; keep each line once, in order."""
    out, last = [], set()
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or "-->" in line or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or line.isdigit():
                continue
            line = html.unescape(re.sub(r"<[^>]+>", "", line)).strip()
            if not line or line in last:
                continue
            out.append(line)
            last.add(line)
            if len(last) > 40:
                last = set(out[-20:])
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def transcript(vid):
    """(text, source). English subtitles (his own or YouTube's automatic ones) first; when
    YouTube refuses them (Donna's address gets "too many requests" on subtitles) the audio
    is pulled instead and transcribed here with whisper, the same model podcast clips use.
    ("", "") when neither works."""
    import shutil
    import tempfile
    tmp = tempfile.mkdtemp(prefix="watch-subs-")
    url = "https://www.youtube.com/watch?v=" + vid
    try:
        for attempt in range(2):
            subprocess.run(
                [YTDLP, "--no-update", "--skip-download", "--no-warnings", "--write-subs", "--write-auto-subs",
                 "--sub-langs", "en", "--sub-format", "vtt", "-o", os.path.join(tmp, "%(id)s.%(ext)s"), url],
                capture_output=True, text=True, timeout=180)
            for f in sorted(f for f in os.listdir(tmp) if f.endswith(".vtt")):
                text = _vtt_text(os.path.join(tmp, f))
                if len(text) > 200:
                    return text, "subtitles"
            if attempt == 0:
                import time
                time.sleep(20)
        return _whisper(url, tmp), "whisper"
    except Exception as e:
        print("transcript failed for %s: %s" % (vid, e), file=sys.stderr)
        return "", ""
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


WHISPER = "/opt/homebrew/bin/whisper-cli"
WHISPER_MODEL = os.path.expanduser("~/whisper-models/ggml-large-v3-turbo-q5_0.bin")
FFMPEG = "/opt/homebrew/bin/ffmpeg"


def _whisper(url, tmp):
    """The plain 128k audio track (the smallest one garbled whisper badly), first 90 minutes.
    "-mc 0" keeps whisper from looping on one sentence. The audio is deleted with tmp."""
    subprocess.run([YTDLP, "--no-update", "-q", "--no-warnings", "-f", "140/bestaudio[ext=m4a]/bestaudio",
                    "-o", os.path.join(tmp, "audio.%(ext)s"), url],
                   capture_output=True, text=True, timeout=600)
    audio = next((os.path.join(tmp, f) for f in os.listdir(tmp) if f.startswith("audio.")), None)
    if not audio:
        return ""
    wav = os.path.join(tmp, "audio.wav")
    subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-i", audio, "-t", "5400",
                    "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", "-y", wav], check=True, timeout=300)
    out = os.path.join(tmp, "audio")
    subprocess.run([WHISPER, "-m", WHISPER_MODEL, "-f", wav, "-l", "en", "-nt", "-mc", "0", "-otxt", "-of", out, "-t", "4"],
                   check=True, timeout=1800, capture_output=True)
    with open(out + ".txt", encoding="utf-8", errors="replace") as f:
        return re.sub(r"\s+", " ", f.read()).strip()


def _clean_line(line):
    line = re.sub(r"\s*[–—]\s*", ", ", str(line or "")).strip().strip('"').strip()
    line = re.sub(r"^[\-\*•\d\.\)\s]+", "", line)
    line = re.sub(r"\s+", " ", line)
    if line and line[-1] not in ".!?":
        line += "."
    return line


def write_takeaways(vid):
    """The separate job: transcript, one Claude call, store on the history entry."""
    data = _load(HISTORY, {"items": []})
    entry = next((it for it in data.get("items", []) if it.get("id") == vid), None)
    if not entry:
        print("takeaways: %s not in history" % vid)
        return

    def mark(**kw):
        with _locked():
            d = _load(HISTORY, {"items": []})
            for it in d.get("items", []):
                if it.get("id") == vid:
                    it.update(kw)
            _save(HISTORY, d)

    tries = int(entry.get("takeaways_tries") or 0) + 1
    mark(takeaways_status="running", takeaways_tries=tries, takeaways_started=_now_iso())
    yt = youtube_id(entry.get("url") or "") or (vid if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) else None)
    text, label, source = "", "Transcript", ""
    if yt:
        text, source = transcript(yt)
    if not text:
        desc = entry.get("description") or ""
        if not desc:
            for it in _load(SAVED, {}).get("items", []):
                if it.get("id") == vid:
                    desc = it.get("description") or ""
        text, label, source = desc, "No transcript, only the description", "description"
    if len(text) < 80:
        print("takeaways: %s has no transcript or description" % vid)
        mark(takeaways_status="failed", takeaways_error="no transcript")
        return
    if len(text) > 60000:  # about an hour and a half of talk; keep the start and the end
        text = text[:45000] + " ... " + text[-15000:]
    prompt = TAKEAWAY_PROMPT % (ABOUT_MATTHEW, entry.get("title", ""), entry.get("channel", ""), label, text)
    try:
        out = subprocess.run(
            [CLAUDE, "-p", "--model", "haiku", "--max-turns", "1"],
            input=prompt, capture_output=True, text=True, timeout=300,
            env={"HOME": os.path.expanduser("~"), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
        ).stdout
        m = re.search(r"\[.*\]", out, re.S)
        got = json.loads(m.group(0)) if m else []
    except Exception as e:
        print("takeaways: Claude call failed for %s: %s" % (vid, e))
        mark(takeaways_status="failed", takeaways_error=str(e)[:200])
        return
    lines = [_clean_line(x) for x in got if isinstance(x, str)]
    lines = [x for x in lines if 15 <= len(x) <= 320][:5]
    if len(lines) < 2:
        print("takeaways: %s got an unusable reply: %r" % (vid, out[:300]))
        mark(takeaways_status="failed", takeaways_error="bad reply")
        return
    mark(takeaways=lines, takeaways_status="done", takeaways_at=_now_iso(),
         takeaways_from=source)
    print("%s takeaways: %s, %d lines from %s" % (_now_iso(), vid, len(lines), source))


# ---------------------------------------------------------------- link resolving

def _fetch(url, timeout=10, accept=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en"})
    if accept:
        req.add_header("Accept", accept)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(2_000_000).decode("utf-8", "replace")


YT_ID = re.compile(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|shorts/|live/|embed/|v/)|youtu\.be/)([A-Za-z0-9_-]{11})")
X_ID = re.compile(r"(?:twitter\.com|x\.com)/([A-Za-z0-9_]+)/status(?:es)?/(\d+)")


def youtube_id(url):
    m = YT_ID.search(url)
    return m.group(1) if m else None


def resolve(url, title=None):
    """Turns any link into a feed item. Never raises; unresolvable links still get an item."""
    url = url.strip()
    if not re.match(r"https?://", url):
        url = "https://" + url
    try:
        vid = youtube_id(url)
        if vid:
            return _resolve_youtube(vid, url, title)
        m = X_ID.search(url)
        if m:
            return _resolve_x(m.group(1), m.group(2), url, title)
        return _resolve_web(url, title)
    except Exception as e:
        print("watch resolve failed for %s: %s" % (url, e), file=sys.stderr)
        m = X_ID.search(url)
        if m:
            it = _item("x:" + m.group(2), title or "Post by @" + m.group(1), "@" + m.group(1),
                       "x:" + m.group(1).lower(), None, "https://x.com/%s/status/%s" % m.groups(), "x")
            _set_published(it, x_published(m.group(2)))
            return it
        host = urllib.parse.urlparse(url).netloc
        return _item("web:" + hashlib.sha1(url.encode()).hexdigest()[:12], title or url, host, None,
                     None, url, "web")


def _item(iid, title, channel, channel_id, thumb, url, kind, minutes=None, desc=""):
    return {
        "id": iid,
        "title": (title or "").strip()[:300],
        "channel": channel or "",
        "channel_id": channel_id or "",
        "category": "Saved",
        "published": _now_iso(),
        "thumb": thumb,
        "minutes": minutes,
        "why": "",
        "kind": kind,
        "url": url,
        "description": (desc or "").strip()[:600],
    }


def _iso_utc(s):
    """Any ISO date text -> UTC ISO with Z, or None."""
    try:
        d = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


YT_DATE = re.compile(r'itemprop="(?:datePublished|uploadDate)" content="([^"]+)"|"(?:publishDate|uploadDate)":"([^"]+)"')


def youtube_published(vid):
    """The video's upload date from its watch page, or None."""
    try:
        m = YT_DATE.search(_fetch("https://www.youtube.com/watch?v=" + vid, timeout=8))
        return _iso_utc(m.group(1) or m.group(2)) if m else None
    except Exception as e:
        print("watch publish date failed for %s: %s" % (vid, e), file=sys.stderr)
        return None


def _resolve_youtube(vid, url, title):
    o = json.loads(_fetch("https://www.youtube.com/oembed?format=json&url=" +
                          urllib.parse.quote("https://www.youtube.com/watch?v=" + vid, safe="")))
    it = _item(vid, title or o.get("title"), o.get("author_name"), "",
               o.get("thumbnail_url") or "https://i.ytimg.com/vi/%s/hqdefault.jpg" % vid,
               "https://www.youtube.com/watch?v=" + vid, "youtube")
    _set_published(it, youtube_published(vid))
    return it


def _set_published(item, when):
    if when:
        item["published"] = when
        item["published_known"] = True


def x_published(sid):
    """An X post id carries its own time (ms since X's 2010 epoch in the top bits)."""
    try:
        ms = (int(sid) >> 22) + 1288834974657
        if ms < 1288834974657 + 86400000:  # ids from before 2010 have no time in them
            return None
        return datetime.fromtimestamp(ms / 1000, timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    except (TypeError, ValueError, OverflowError):
        return None


def _resolve_x(handle, sid, url, title):
    o = json.loads(_fetch("https://publish.twitter.com/oembed?omit_script=1&dnt=true&url=" +
                          urllib.parse.quote("https://twitter.com/%s/status/%s" % (handle, sid), safe="")))
    text = ""
    m = re.search(r"<p[^>]*>(.*?)</p>", o.get("html", ""), re.S)
    if m:
        text = re.sub(r"<br\s*/?>", " ", m.group(1))
        text = html.unescape(re.sub(r"<[^>]+>", "", text))
        text = re.sub(r"\s+", " ", text).strip()
        text = re.sub(r"\s*(?:https?://)?pic\.twitter\.com/\S+$", "", text)
    who = o.get("author_name") or handle
    short = text if len(text) <= 140 else text[:137].rsplit(" ", 1)[0] + "..."
    # X gives bots no preview image (no og:image on x.com, none in oEmbed), so no thumb.
    it = _item("x:" + sid, title or short or "Post by %s" % who, "%s (@%s)" % (who, handle), "x:" + handle.lower(),
               None, "https://x.com/%s/status/%s" % (handle, sid), "x", desc=text)
    _set_published(it, x_published(sid))
    return it


META = re.compile(r"<meta\s+[^>]*>", re.I)


def _meta(page):
    out = {}
    for tag in META.findall(page[:400_000]):
        k = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, re.I)
        v = re.search(r'content\s*=\s*["\']([^"\']*)["\']', tag, re.I)
        if k and v:
            out.setdefault(k.group(1).lower(), html.unescape(v.group(1)).strip())
    return out


def _resolve_web(url, title):
    page = _fetch(url, accept="text/html,application/xhtml+xml")
    m = _meta(page)
    t = m.get("og:title") or m.get("twitter:title")
    if not t:
        tm = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
        t = html.unescape(re.sub(r"\s+", " ", tm.group(1))).strip() if tm else url
    host = urllib.parse.urlparse(url).netloc.removeprefix("www.")
    img = m.get("og:image") or m.get("twitter:image")
    if img:
        img = urllib.parse.urljoin(url, img)
    it = _item("web:" + hashlib.sha1(url.encode()).hexdigest()[:12], title or t, m.get("og:site_name") or host,
               "web:" + host, img, m.get("og:url") or url, "web",
               desc=m.get("og:description") or m.get("description") or "")
    _set_published(it, _iso_utc(m.get("article:published_time") or m.get("og:published_time")
                                or m.get("date") or m.get("pubdate") or ""))
    return it


# ---------------------------------------------------------------- saved links

def save_link(body):
    """POST /api/watch/save. Returns (status, reply)."""
    url = str(body.get("url") or "").strip()
    if not url:
        return 400, {"ok": False, "error": "need url"}
    title = re.sub(r"\s+[-|]\s+YouTube$", "", (body.get("title") or "").strip())  # Safari tab titles end in " - YouTube"
    item = resolve(url, title or None)
    item["saved_at"] = _ts(body.get("ts"))
    if not item.get("published_known"):
        item["published"] = item["saved_at"]
    item["why"] = _fallback_why(item)
    keep = body.get("keep") is True or str(body.get("keep")).lower() in ("true", "1")
    with _locked():
        data = _load(SAVED, {"items": []})
        old = [it for it in data.get("items", []) if it.get("id") == item["id"]]
        if keep or any(it.get("kept") for it in old):
            item["kept"] = True  # saving a kept link again does not unkeep it
        items = [it for it in data.get("items", []) if it.get("id") != item["id"]]
        items.insert(0, item)
        # Cap the file, but never drop a kept item.
        kept = [it for it in items if it.get("kept")]
        rest = [it for it in items if not it.get("kept")][:max(0, 500 - len(kept))]
        ids = {it.get("id") for it in kept + rest}
        data["items"] = [it for it in items if it.get("id") in ids]
        _save(SAVED, data)
    rebuild_soon()
    return 200, {"ok": True, "item": public(item)}


def unkeep(vid, url=""):
    """Feedback type "unkeep": the item goes back to a plain save (30 days, Done hides it).
    The app may only know the bare X post number or the link, so those match too."""
    want = {vid, "x:" + vid}
    found = False
    with _locked():
        data = _load(SAVED, {"items": []})
        for it in data.get("items", []):
            if it.get("id") in want or (url and it.get("url") == url) or (vid.startswith("http") and it.get("url") == vid):
                if it.pop("kept", None):
                    found = True
        if found:
            _save(SAVED, data)
        fb = load_feedback()
        fb["events"].append({"type": "unkeep", "id": vid, "channel_id": "", "channel": "", "ts": _now_iso()})
        fb["events"] = fb["events"][-MAX_EVENTS:]
        _save(FEEDBACK, fb)
    if found:
        rebuild_soon()
    return 200, {"ok": True, "found": found}


def _fallback_why(item):
    who = item.get("channel") or "the web"
    return "You saved this from %s." % who


def _ts(v):
    """The app sends seconds since 1970; older callers send ISO text. Always store ISO."""
    if v is None or v == "":
        return _now_iso()
    try:
        return datetime.fromtimestamp(float(v), timezone.utc).isoformat()
    except (TypeError, ValueError):
        return str(v)


def public(item):
    """Feed item as the app sees it (drops the build-only description)."""
    return {k: v for k, v in item.items() if k != "description"}


def recent_saved(days=SAVED_DAYS):
    """Kept items first (all of them, newest first), then saved items from the last `days`
    days, newest first, minus ones marked watched or down."""
    fb = load_feedback()
    gone = set(fb["down"]) | set(fb["watched"])
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    out = []
    for it in _load(SAVED, {}).get("items", []):
        try:
            when = datetime.fromisoformat(str(it.get("saved_at")).replace("Z", "+00:00"))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except ValueError:
            if not it.get("kept"):
                continue
            when = datetime.min.replace(tzinfo=timezone.utc)  # a kept item stays even with a bad date
        if it.get("kept") or (when >= cutoff and it.get("id") not in gone):
            out.append((when, it))
    out.sort(key=lambda x: (bool(x[1].get("kept")), x[0]), reverse=True)
    return [it for _, it in out]


def update_saved(items_by_id):
    """build_watch.py writes back what it filled in (minutes, channel_id, why)."""
    with _locked():
        data = _load(SAVED, {"items": []})
        for it in data.get("items", []):
            new = items_by_id.get(it.get("id"))
            if new:
                it.update(new)
        _save(SAVED, data)


def list_saved():
    """GET /api/watch/saved."""
    return 200, {"items": [public(it) for it in recent_saved()]}


def rebuild_soon():
    """Kick off a separate rebuild + push of watch.json (rebuild_soon.py coalesces bursts)."""
    try:
        subprocess.Popen(["/usr/bin/python3", REBUILD], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True, cwd=HERE)
    except Exception as e:
        print("watch rebuild kick failed: %s" % e, file=sys.stderr)


# ---------------------------------------------------------------- one entry point for both servers

def handle(method, path, body=None):
    """Answers /api/watch/*. Returns (status, json-able dict)."""
    p = path.split("?", 1)[0].rstrip("/")
    try:
        if method == "POST" and p == "/api/watch/feedback":
            return record_feedback(body or {})
        if method == "POST" and p == "/api/watch/save":
            return save_link(body or {})
        if method == "GET" and p == "/api/watch/saved":
            return list_saved()
        if method == "GET" and p == "/api/watch/history":
            return list_history()
    except Exception as e:
        print("watch route %s %s failed: %s" % (method, p, e), file=sys.stderr)
        return 500, {"ok": False, "error": str(e)}
    return 404, {"ok": False, "error": "unknown watch route"}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "takeaways":
        write_takeaways(sys.argv[2])
    else:
        print("usage: watch_store.py takeaways <video id>")
