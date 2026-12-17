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
        fb["events"].append({"type": typ, "id": vid, "channel_id": ch, "channel": name, "ts": ts})
        fb["events"] = fb["events"][-MAX_EVENTS:]
        _save(FEEDBACK, fb)
    return 200, {"ok": True}


def _channel_for(vid):
    seen = _load(os.path.join(HERE, ".cache", "seen_channels.json"), {})
    if vid in seen:
        return seen[vid]
    for it in _load(SAVED, {}).get("items", []):
        if it.get("id") == vid:
            return it.get("channel_id")
    return None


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
    item = resolve(url, (body.get("title") or "").strip() or None)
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
    except Exception as e:
        print("watch route %s %s failed: %s" % (method, p, e), file=sys.stderr)
        return 500, {"ok": False, "error": str(e)}
    return 404, {"ok": False, "error": "unknown watch route"}
