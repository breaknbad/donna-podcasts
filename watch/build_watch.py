#!/usr/bin/python3
"""Build watch/watch.json: a ranked list of worthwhile YouTube videos to watch while eating.

Reads watch/sources.json (channels) and watch/feedback.json (optional), pulls each
channel's RSS feed, drops Shorts and obvious clickbait, scores and ranks, then writes
watch/watch.json. Publishing (git commit + push) is done by watch/cron-watch.sh.

feedback.json format (all keys optional):
  {"down": [videoId], "watched": [videoId], "down_channels": {channelId: count}}
A thumbs-down on a video also counts against its channel. 3+ downs on a channel weights it down.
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

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCES = os.path.join(HERE, "sources.json")
FEEDBACK = os.path.join(HERE, "feedback.json")
OUT = os.path.join(HERE, "watch.json")
CACHE_DIR = os.path.join(HERE, ".cache")
DUR_CACHE = os.path.join(CACHE_DIR, "durations.json")
SEEN_CACHE = os.path.join(CACHE_DIR, "seen_channels.json")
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
        items.append({
            "id": vid,
            "title": (e.findtext("a:title", default="", namespaces=NS) or "").strip(),
            "published": e.findtext("a:published", default="", namespaces=NS),
            "href": href,
            "views": views,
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


def main():
    cfg = load_json(SOURCES, None)
    if not cfg:
        sys.exit("sources.json missing or invalid")
    sources = cfg["sources"]
    cat_w = cfg.get("category_weights", {})

    fb = load_json(FEEDBACK, {})
    down = set(fb.get("down", []))
    watched = set(fb.get("watched", []))
    down_channels = dict(fb.get("down_channels", {}))

    dur_cache = load_json(DUR_CACHE, {})
    seen = load_json(SEEN_CACHE, {})  # videoId -> channelId, lets a video thumbs-down count against its channel

    # Count video thumbs-downs against their channel too (uses the larger of the two counts).
    derived = {}
    for vid in down:
        ch = seen.get(vid)
        if ch:
            derived[ch] = derived.get(ch, 0) + 1
    for ch, n in derived.items():
        down_channels[ch] = max(int(down_channels.get(ch, 0)), n)

    with ThreadPoolExecutor(max_workers=8) as ex:
        rss = list(ex.map(pull_rss, sources))

    now = datetime.now(timezone.utc)
    candidates = []
    need_dur = set()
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
            candidates.append((src, it, age))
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
            * float(src.get("weight", 1.0))
            * (0.35 + 0.65 * recency)
            * length_fit(minutes)
            * hype_factor(it["title"])
        )
        downs = int(down_channels.get(src["channel_id"], 0))
        if downs >= 3:
            score *= max(0.15, 0.5 ** (downs - 2))
        why = "%s, %s from %s" % (WHY_CAT.get(cat, cat), age_text(age), src["name"])
        if minutes:
            why += ", %d min" % minutes
        if downs >= 3:
            why += " (ranked lower, you passed on this channel)"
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
