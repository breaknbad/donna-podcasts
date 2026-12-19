#!/usr/bin/python3
"""Build watch/watch.json: a ranked list of worthwhile YouTube videos to watch while eating.

Reads watch/sources.json (channels) and watch/feedback.json (optional), pulls each
channel's RSS feed, drops Shorts and obvious clickbait, scores and ranks, then writes
watch/watch.json. Publishing (git commit + push) is done by watch/cron-watch.sh.

Learning from the Watch app (feedback.json and saved.json, written by watch_store.py
through Wit's /api/watch/* routes):
  - thumbed-down and watched videos are dropped
  - a channel with 3+ downs is dropped; fewer downs lower that channel and its category
  - long videos watched to the end raise that channel and category a little; a
    "Learned something" watch counts double and counts at any length
  - saved links go on top as category "Saved", kept ones (Keep button) first; kept
    items never age out and are not dropped for watched or down
Every item's "why" line is written by Claude in one batched call per build (cached per
video, so only new items cost anything); on failure the old plain line is kept.
"""
import json
import math
import os
import re
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import watch_store  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = os.path.join(HERE, "sources.json")
FEEDBACK = os.path.join(HERE, "feedback.json")
OUT = os.path.join(HERE, "watch.json")
CACHE_DIR = os.path.join(HERE, ".cache")
DUR_CACHE = os.path.join(CACHE_DIR, "durations.json")
SEEN_CACHE = os.path.join(CACHE_DIR, "seen_channels.json")
WHY_CACHE = os.path.join(CACHE_DIR, "why.json")
CLAUDE = "/opt/homebrew/bin/claude"
YTDLP = "/opt/homebrew/bin/yt-dlp"

WINDOW_DAYS = 21
MAX_ITEMS = 50
MIN_ITEMS = 30
PER_CHANNEL_CAP = 3
PER_CATEGORY_CAP = 12
MIN_MINUTES = 3  # anything shorter is treated as a Short

NS = {
    "a": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}

BAD_TITLE = re.compile(
    r"#shorts?\b|\bdrama\b|\bexposed\b|\bbeef\b|\breacts?\b|\breaction\b|\bcancell?ed\b"
    r"|you won'?t believe|gone wrong|\bgiveaway\b|\bmerch\b|\btrailer\b|\bteaser\b"
    r"|\bpremiere\b|\bcoming soon\b|\blive ?stream\b|\bis live\b|\bgoing live\b|\bdiss\b"
    r"|\bclapback\b|\bmeltdown\b|\bscandal\b|\bshocking\b",
    re.I,
)

# Softer hype words: not dropped, just ranked lower.
HYPE_TITLE = re.compile(
    r"\binsane\b|\bdestroy(?:s|ed)?\b|\bcrash(?:es|ed)?\b|\bbroke the internet\b|\bjust killed\b"
    r"|\bchanges everything\b|\bgame ?changer\b|!!|\$\d{2,3},?000\b",
    re.I,
)


def hype_factor(title):
    f = 1.0
    if HYPE_TITLE.search(title):
        f *= 0.75
    letters = [c for c in title if c.isalpha()]
    if len(letters) >= 12 and sum(c.isupper() for c in letters) / len(letters) > 0.6:
        f *= 0.8  # mostly ALL CAPS
    return f


WHY_CAT = {
    "Business": "Business",
    "AI": "AI",
    "Interviews": "Long interview",
    "Science": "Science and how things work",
    "History": "History",
    "Chess": "Chess",
    "Football": "College football",
}


def load_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def pull_rss(src):
    url = "https://www.youtube.com/feeds/videos.xml?channel_id=" + src["channel_id"]
    try:
        root = ET.fromstring(fetch(url))
    except Exception as e:
        print("RSS failed for %s: %s" % (src["name"], e), file=sys.stderr)
        return []
    items = []
    for e in root.findall("a:entry", NS):
        vid = e.findtext("yt:videoId", default="", namespaces=NS)
        link = e.find("a:link", NS)
        href = link.get("href", "") if link is not None else ""
        stats = e.find("media:group/media:community/media:statistics", NS)
        views = int(stats.get("views", "0")) if stats is not None else None
        desc = e.findtext("media:group/media:description", default="", namespaces=NS) or ""
        items.append({
            "id": vid,
            "title": (e.findtext("a:title", default="", namespaces=NS) or "").strip(),
            "published": e.findtext("a:published", default="", namespaces=NS),
            "href": href,
            "views": views,
            "desc": desc.strip()[:600],
        })
    return items


def channel_durations(src):
    """One cheap yt-dlp call per channel: id -> seconds for the channel's regular uploads tab."""
    url = "https://www.youtube.com/channel/%s/videos" % src["channel_id"]
    try:
        out = subprocess.run(
            [YTDLP, "--no-update", "--flat-playlist", "--playlist-end", "30",
             "--print", "%(id)s|%(duration)s", url],
            capture_output=True, text=True, timeout=60,
        ).stdout
    except Exception as e:
        print("yt-dlp failed for %s: %s" % (src["name"], e), file=sys.stderr)
        return {}
    durs = {}
    for line in out.splitlines():
        vid, _, d = line.partition("|")
        try:
            durs[vid.strip()] = int(float(d))
        except ValueError:
            pass
    return durs


def age_text(days):
    if days < 1:
        return "today"
    if days < 2:
        return "yesterday"
    return "%d days ago" % int(days)


def length_fit(minutes):
    """Meal-friendly length bonus. Unknown length is neutral."""
    if minutes is None:
        return 0.9
    if minutes < 6:
        return 0.75
    if minutes <= 75:
        return 1.0
    if minutes <= 150:
        return 0.9
    return 0.7  # multi-hour streams


ABOUT_MATTHEW = (
    "Matthew is CEO of BnB, a sports card company, and is building AI tools and a "
    "card-sorting robot company. He likes AI, business and scaling, science and how "
    "things work, history, chess and college football. He watches these while eating "
    "and wants the time to be productive or at least semi-productive."
)

WHY_PROMPT = """%s

For each video below, write ONE plain sentence (under 25 words) on why it is worth his time:
the specific thing he would learn, see or be able to use. Work from the title, description
and channel. Do not restate the category, the channel name or the length, and do not start
with "This video". Be concrete, no hype, no dashes of any kind, no quotes around the line.

Reply with ONLY a JSON object mapping each id to its sentence, nothing else.

Videos:
%s
"""


def clean_why(line):
    line = re.sub(r"\s*[\u2013\u2014]\s*", ", ", str(line or "")).strip().strip('"').strip()
    line = re.sub(r"\s+", " ", line)
    if line and line[-1] not in ".!?":
        line += "."
    return line


def write_whys(items, descs):
    """One cheap Claude call for every item without a cached line. Returns {id: line}."""
    cache = load_json(WHY_CACHE, {})
    todo = [it for it in items if it["id"] not in cache]
    if todo and os.path.exists(CLAUDE):
        lines = []
        for it in todo:
            lines.append(json.dumps({
                "id": it["id"], "title": it["title"], "channel": it["channel"],
                "description": re.sub(r"\s+", " ", descs.get(it["id"], ""))[:400],
            }, ensure_ascii=False))
        prompt = WHY_PROMPT % (ABOUT_MATTHEW, "\n".join(lines))
        try:
            out = subprocess.run(
                [CLAUDE, "-p", "--model", "haiku", "--max-turns", "1"],
                input=prompt, capture_output=True, text=True, timeout=240,
                # Same clean setup the launchd jobs (podcast curator) run claude with, so a
                # rebuild started from Wit or a terminal doesn't inherit another login.
                env={"HOME": os.path.expanduser("~"), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"},
            ).stdout
            m = re.search(r"\{.*\}", out, re.S)
            got = json.loads(m.group(0)) if m else {}
            n = 0
            for it in todo:
                line = clean_why(got.get(it["id"], ""))
                if 20 <= len(line) <= 240:
                    cache[it["id"]] = line
                    n += 1
            print("why lines: %d new from Claude, %d asked" % (n, len(todo)))
        except Exception as e:
            print("why lines failed, keeping plain ones: %s" % e, file=sys.stderr)
    if len(cache) > 3000:
        cache = dict(list(cache.items())[-3000:])
    save_json(WHY_CACHE, cache)
    return cache


def video_details(vid):
    """yt-dlp for one saved YouTube video: minutes, channel id, description, upload date."""
    try:
        out = subprocess.run(
            [YTDLP, "--no-update", "--skip-download", "--no-warnings", "--print",
             "%(duration)s\t%(channel_id)s\t%(channel)s\t%(timestamp)s\t%(description).500s",
             "https://www.youtube.com/watch?v=" + vid],
            capture_output=True, text=True, timeout=60,
        ).stdout
        d, ch, name, ts, desc = (out.strip().split("\t", 4) + ["", "", "", "", ""])[:5]
        res = {}
        try:
            res["minutes"] = max(1, int(round(float(d) / 60)))
        except ValueError:
            pass
        if ch and ch != "NA":
            res["channel_id"] = ch
        if name and name != "NA":
            res["channel"] = name
        try:
            res["published"] = datetime.fromtimestamp(int(float(ts)), timezone.utc).isoformat().replace("+00:00", "Z")
            res["published_known"] = True
        except (ValueError, OverflowError):
            if out.strip():
                res["published_known"] = False  # yt-dlp answered without a date; don't ask again
        if desc and desc != "NA":
            res["description"] = desc.replace("\\n", " ")[:600]
        return res
    except Exception as e:
        print("yt-dlp details failed for %s: %s" % (vid, e), file=sys.stderr)
        return {}


def saved_items():
    """Kept links, then saved links from the last 30 days, with YouTube ones filled in by
    yt-dlp once (including the original upload date for saves made before that was stored)."""
    items = watch_store.recent_saved()
    fill = [it for it in items if it.get("kind") == "youtube"
            and (not it.get("minutes") or "published_known" not in it)]
    if fill and os.path.exists(YTDLP):
        with ThreadPoolExecutor(max_workers=4) as ex:
            got = dict(zip([it["id"] for it in fill], ex.map(lambda it: video_details(it["id"]), fill)))
        for it in fill:
            it.update(got.get(it["id"]) or {})
        watch_store.update_saved({k: v for k, v in got.items() if v})
    return items


def feedback_weights(fb, seen, src_by_ch, dur_cache):
    """Per-channel and per-category multipliers from downs (lower) and watches (a bit higher,
    learn more than fun)."""
    ch_w, cat_w = {}, {}
    down_by_ch = dict((k, int(v)) for k, v in fb.get("down_channels", {}).items())
    # A video thumbs-down counts against its channel even if the app left channel_id out.
    derived = {}
    for vid in fb.get("down", []):
        ch = seen.get(vid)
        if ch:
            derived[ch] = derived.get(ch, 0) + 1
    for ch, n in derived.items():
        down_by_ch[ch] = max(down_by_ch.get(ch, 0), n)
    for ch, n in down_by_ch.items():
        if n <= 0:
            continue
        ch_w[ch] = ch_w.get(ch, 1.0) * (0.8 ** n)
        cat = src_by_ch.get(ch, {}).get("category")
        if cat:
            cat_w[cat] = cat_w.get(cat, 1.0) * (0.95 ** n)
    # "Learned something" counts double and counts at any length; "Just fun" (or an old
    # Done with no kind) counts once, and only for long watches.
    kinds = {}
    for ev in fb.get("events", []):
        if ev.get("type") == "watched":
            kinds[ev.get("id")] = ev.get("kind") or ""
    long_watch = {}
    for vid in set(fb.get("watched", [])):
        secs = dur_cache.get(vid)
        ch = seen.get(vid)
        if not ch:
            continue
        long_one = bool(secs and secs >= 20 * 60)
        if kinds.get(vid) == "learn":
            n = 2 if long_one else 1
        else:
            n = 1 if long_one else 0
        if n:
            long_watch[ch] = long_watch.get(ch, 0) + n
    for ch, n in long_watch.items():
        ch_w[ch] = ch_w.get(ch, 1.0) * min(1.2, 1 + 0.05 * n)
        cat = src_by_ch.get(ch, {}).get("category")
        if cat:
            cat_w[cat] = cat_w.get(cat, 1.0) * min(1.15, 1 + 0.03 * n)
    cat_w = {k: max(0.7, v) for k, v in cat_w.items()}
    return ch_w, cat_w, down_by_ch


LESSONS = os.path.join(HERE, "lessons.json")
LESSONS_SHOWN = 2


def next_lessons(down, watched, skip_ids):
    """Ordered teaching tracks (lessons.json): the next LESSONS_SHOWN videos he hasn't
    watched or thumbed down, whatever their age, with the lesson's own line as the why."""
    cfg = load_json(LESSONS, None)
    if not cfg:
        return []
    all_l = cfg.get("lessons", [])
    out = []
    for n, l in enumerate(all_l, 1):
        if l["id"] in down or l["id"] in watched or l["id"] in skip_ids:
            continue
        out.append({
            "id": l["id"],
            "title": l["title"],
            "channel": l.get("channel") or "",
            "channel_id": l.get("channel_id") or "",
            "category": "Chess",
            "published": l.get("published") or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "thumb": "https://i.ytimg.com/vi/%s/hqdefault.jpg" % l["id"],
            "minutes": l.get("minutes"),
            "why": "%s, lesson %d of %d: %s" % (cfg.get("track", "Lesson"), n, len(all_l), l["note"]),
        })
        if len(out) >= LESSONS_SHOWN:
            break
    return out


def main():
    cfg = load_json(SOURCES, None)
    if not cfg:
        sys.exit("sources.json missing or invalid")
    sources = cfg["sources"]
    cat_w = cfg.get("category_weights", {})
    src_by_ch = {s["channel_id"]: s for s in sources}

    fb = watch_store.load_feedback()
    down = set(fb.get("down", []))
    watched = set(fb.get("watched", []))

    dur_cache = load_json(DUR_CACHE, {})
    seen = load_json(SEEN_CACHE, {})  # videoId -> channelId, lets a video thumbs-down count against its channel
    fb_ch_w, fb_cat_w, down_channels = feedback_weights(fb, seen, src_by_ch, dur_cache)
    dropped_channels = {ch for ch, n in down_channels.items() if n >= 3}

    with ThreadPoolExecutor(max_workers=8) as ex:
        rss = list(ex.map(pull_rss, sources))

    now = datetime.now(timezone.utc)
    candidates = []
    need_dur = set()
    descs = {}
    for src, items in zip(sources, rss):
        for it in items:
            if not it["id"]:
                continue
            seen[it["id"]] = src["channel_id"]
            try:
                pub = parse_iso(it["published"])
            except ValueError:
                continue
            age = (now - pub).total_seconds() / 86400
            if age > WINDOW_DAYS or age < 0:
                continue
            if "/shorts/" in it["href"]:
                continue
            if it["views"] == 0:  # upcoming premiere or scheduled stream
                continue
            if BAD_TITLE.search(it["title"]):
                continue
            if it["id"] in down or it["id"] in watched:
                continue
            if src["channel_id"] in dropped_channels:
                continue
            candidates.append((src, it, age))
            descs[it["id"]] = it.get("desc", "")
            if it["id"] not in dur_cache:
                need_dur.add(src["channel_id"])

    # Durations: one yt-dlp call per channel that has uncached candidates.
    if os.path.exists(YTDLP) and need_dur:
        todo = [s for s in sources if s["channel_id"] in need_dur]
        with ThreadPoolExecutor(max_workers=6) as ex:
            for d in ex.map(channel_durations, todo):
                dur_cache.update(d)

    scored = []
    for src, it, age in candidates:
        secs = dur_cache.get(it["id"])
        minutes = int(round(secs / 60)) if secs else None
        if minutes is not None and minutes < MIN_MINUTES:
            continue
        cat = src["category"]
        recency = math.exp(-age / 7.0)
        score = (
            cat_w.get(cat, 1.0)
            * fb_cat_w.get(cat, 1.0)
            * float(src.get("weight", 1.0))
            * fb_ch_w.get(src["channel_id"], 1.0)
            * (0.35 + 0.65 * recency)
            * length_fit(minutes)
            * hype_factor(it["title"])
        )
        why = "%s, %s from %s" % (WHY_CAT.get(cat, cat), age_text(age), src["name"])
        if minutes:
            why += ", %d min" % minutes
        scored.append((score, {
            "id": it["id"],
            "title": it["title"],
            "channel": src["name"],
            "channel_id": src["channel_id"],
            "category": cat,
            "published": parse_iso(it["published"]).astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
            "thumb": "https://i.ytimg.com/vi/%s/hqdefault.jpg" % it["id"],
            "minutes": minutes,
            "why": why,
        }))

    scored.sort(key=lambda x: -x[0])

    # Pick with per-channel and per-category caps so one source can't flood the list.
    picked, per_ch, per_cat, leftovers = [], {}, {}, []
    for score, item in scored:
        ch, cat = item["channel_id"], item["category"]
        if per_ch.get(ch, 0) >= PER_CHANNEL_CAP or per_cat.get(cat, 0) >= PER_CATEGORY_CAP:
            leftovers.append((score, item))
            continue
        picked.append((score, item))
        per_ch[ch] = per_ch.get(ch, 0) + 1
        per_cat[cat] = per_cat.get(cat, 0) + 1
        if len(picked) >= MAX_ITEMS:
            break
    # If caps left us short, top up from the best leftovers.
    if len(picked) < MIN_ITEMS:
        picked += leftovers[: MIN_ITEMS - len(picked)]
        picked.sort(key=lambda x: -x[0])

    items = [it for _, it in picked]

    # Saved links go on top: kept ones first, then newest first.
    saved = saved_items()
    saved.sort(key=lambda it: not it.get("kept"))  # stable, so newest first holds inside each group
    for it in saved:
        descs[it["id"]] = it.get("description", "")
    saved_ids = {it["id"] for it in saved}
    lessons = next_lessons(down, watched, saved_ids)
    lesson_ids = {it["id"] for it in lessons}
    items = ([watch_store.public(it) for it in saved] + lessons
             + [it for it in items if it["id"] not in saved_ids and it["id"] not in lesson_ids])

    whys = write_whys([it for it in items if it["id"] not in lesson_ids], descs)
    for it in items:
        if whys.get(it["id"]) and it["id"] not in lesson_ids:
            it["why"] = whys[it["id"]]
    # So GET /api/watch/saved shows the written line too.
    watch_store.update_saved({i: {"why": whys[i]} for i in saved_ids if whys.get(i)})

    out = {"updated": now.replace(microsecond=0).isoformat().replace("+00:00", "Z"), "items": items}
    save_json(OUT, out)

    # Keep caches bounded.
    if len(seen) > 5000:
        seen = dict(list(seen.items())[-5000:])
    if len(dur_cache) > 5000:
        dur_cache = dict(list(dur_cache.items())[-5000:])
    save_json(SEEN_CACHE, seen)
    save_json(DUR_CACHE, dur_cache)

    cats = {}
    for it in items:
        cats[it["category"]] = cats.get(it["category"], 0) + 1
    print("watch.json: %d items from %d candidates; %s" % (
        len(items), len(candidates), ", ".join("%s %d" % kv for kv in sorted(cats.items()))))


if __name__ == "__main__":
    main()
