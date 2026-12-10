#!/usr/bin/env node
// donna-podcast-curator.js v2 — YouTube audio + curated podcast feeds
// Uses yt-dlp for reliable video listing (YouTube RSS is flaky)
//
// Usage:
//   node curator.js --youtube          Check for new videos from all channels
//   node curator.js --backfill         Backfill all videos from all channels
//   node curator.js --add-source URL   Add a podcast source to curate from
//   node curator.js --add-episode ID   Add specific episode to curated feed
//   node curator.js --publish          Generate feeds and push to GitHub Pages
//   node curator.js --all              youtube + publish (daily use)
//   node curator.js --backfill-all     backfill + publish (first time setup)

const { execSync } = require('child_process');
const fs = require('fs');
const path = require('path');

const BASE_DIR = '/Users/donna/donna-podcasts';
const CONFIG_FILE = path.join(BASE_DIR, 'config.json');
const FEEDS_DIR = path.join(BASE_DIR, 'feeds');
const AUDIO_DIR = path.join(BASE_DIR, 'audio');
const CURATED_EPISODES_FILE = path.join(BASE_DIR, 'curated-episodes.json');
const YTDLP = '/opt/homebrew/bin/yt-dlp';
const FFPROBE = '/opt/homebrew/bin/ffprobe';
const GH = '/opt/homebrew/bin/gh';

fs.mkdirSync(FEEDS_DIR, { recursive: true });

function loadConfig() {
  return JSON.parse(fs.readFileSync(CONFIG_FILE, 'utf-8'));
}

function saveConfig(config) {
  fs.writeFileSync(CONFIG_FILE, JSON.stringify(config, null, 2));
}

function escapeXml(str) {
  return (str || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&apos;');
}

function formatDuration(seconds) {
  const h = Math.floor(seconds / 3600);
  const m = Math.floor((seconds % 3600) / 60);
  const s = seconds % 60;
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

// ── YouTube via yt-dlp ────────────────────────────────────────────
// Listing uses --flat-playlist (fast) with approximate dates, which is only
// good enough to pre-filter. The real upload time comes from a per-video
// metadata fetch, done only for videos we are about to add.

const DAY_MS = 24 * 60 * 60 * 1000;

function ytSettings(config) {
  return Object.assign(
    { window_days: 30, min_duration_sec: 300, max_new_per_channel_per_run: 3, scan_per_channel: 20 },
    config.youtube || {}
  );
}

function youtubeFeedIds(config) {
  return Object.keys(config.feeds).filter(id => Array.isArray(config.feeds[id].channels));
}

function isValidDate(s) {
  return !!s && !isNaN(new Date(s).getTime());
}

function parseYmd(s) {
  return /^\d{8}$/.test(s || '') ? `${s.slice(0, 4)}-${s.slice(4, 6)}-${s.slice(6, 8)}T12:00:00Z` : null;
}

function listChannelVideos(channelHandle, limit) {
  try {
    const raw = execSync(
      `${YTDLP} --no-update --flat-playlist --extractor-args "youtubetab:approximate_date" --print "%(id)s|||%(upload_date)s|||%(duration)s|||%(url)s|||%(title)s" --playlist-items 1-${limit} "https://www.youtube.com/@${channelHandle}/videos"`,
      { encoding: 'utf-8', timeout: 120000, maxBuffer: 10 * 1024 * 1024, stdio: ['pipe', 'pipe', 'pipe'] }
    );
    return raw.trim().split('\n').filter(Boolean).map(line => {
      const [id, uploadDate, duration, url, title] = line.split('|||');
      return {
        id: (id || '').trim(),
        approxPublished: parseYmd((uploadDate || '').trim()),
        duration: parseFloat(duration) || 0,
        isShort: /\/shorts\//.test(url || ''),
        title: (title || '').trim(),
      };
    }).filter(e => e.id && e.title);
  } catch (e) {
    console.error(`  yt-dlp list failed: ${e.message.split('\n')[0]}`);
    return [];
  }
}

// Full (non-flat) metadata for one video: exact upload timestamp, duration, description.
function fetchVideoMeta(videoId) {
  try {
    const raw = execSync(
      `${YTDLP} --no-update --skip-download --no-playlist -j 'https://www.youtube.com/watch?v=${videoId}'`,
      { encoding: 'utf-8', timeout: 120000, maxBuffer: 50 * 1024 * 1024, stdio: ['pipe', 'pipe', 'pipe'] }
    );
    const j = JSON.parse(raw);
    let published = null;
    if (j.timestamp) published = new Date(j.timestamp * 1000).toISOString();
    else if (j.release_timestamp) published = new Date(j.release_timestamp * 1000).toISOString();
    else published = parseYmd(j.upload_date);
    return {
      id: j.id,
      title: j.title || '',
      published,
      duration: Math.round(j.duration || 0),
      description: (j.description || '').slice(0, 1000).trim(),
      liveStatus: j.live_status || 'not_live',
      isShort: /\/shorts\//.test(j.webpage_url || '') || (j.duration || 0) < 61 && (j.height || 0) > (j.width || 0),
    };
  } catch (e) {
    console.error(`  yt-dlp metadata failed for ${videoId}: ${e.message.split('\n')[0]}`);
    return null;
  }
}

function downloadAudio(videoId, channelDir) {
  const outFile = path.join(channelDir, `${videoId}.m4a`);
  if (fs.existsSync(outFile)) return outFile;
  console.log(`  Downloading: ${videoId}...`);
  try {
    execSync(
      `${YTDLP} --no-update -f 'bestaudio[ext=m4a]/bestaudio' --no-playlist -o '${outFile}' 'https://www.youtube.com/watch?v=${videoId}'`,
      { encoding: 'utf-8', timeout: 900000, stdio: 'pipe' }
    );
    return outFile;
  } catch (e) {
    console.error(`  Download failed: ${e.message.split('\n')[0]}`);
    return null;
  }
}

function getFileInfo(filePath) {
  const stats = fs.statSync(filePath);
  let duration = 0;
  try {
    const out = execSync(
      `${FFPROBE} -v error -show_entries format=duration -of csv=p=0 '${filePath}'`,
      { encoding: 'utf-8', timeout: 10000 }
    ).trim();
    duration = Math.round(parseFloat(out));
  } catch (e) {}
  return { size: stats.size, duration };
}

function uploadReleaseAsset(channelId, videoId, filePath) {
  const tag = `${channelId}-audio`;
  try {
    try {
      execSync(`${GH} release view ${tag} --repo breaknbad/donna-podcasts`, { stdio: 'pipe' });
    } catch {
      execSync(`${GH} release create ${tag} --title "${channelId} Audio" --notes "Audio files" --repo breaknbad/donna-podcasts`, { stdio: 'pipe' });
    }
    const filename = path.basename(filePath);
    execSync(`${GH} release upload ${tag} '${filePath}' --clobber --repo breaknbad/donna-podcasts`, { stdio: 'pipe', timeout: 900000 });
    return `https://github.com/breaknbad/donna-podcasts/releases/download/${tag}/${filename}`;
  } catch (e) {
    console.error(`  Upload failed: ${e.message.split('\n')[0]}`);
    return null;
  }
}

function getReleaseAssetUrl(channelId, videoId) {
  return `https://github.com/breaknbad/donna-podcasts/releases/download/${channelId}-audio/${videoId}.m4a`;
}

// Older runs stored "NA--T12:00:00Z" as the date. For anything added inside the
// window, look up the real upload time. Anything added before the window was
// uploaded before it too, so it can never be in the feed and is left alone.
function repairDates(episodes, s) {
  const cutoff = Date.now() - s.window_days * DAY_MS;
  let fixed = 0;
  for (const ep of episodes) {
    if (isValidDate(ep.published)) continue;
    if (!isValidDate(ep.addedAt) || new Date(ep.addedAt).getTime() < cutoff) continue;
    const meta = fetchVideoMeta(ep.id);
    if (!meta || !meta.published) continue;
    ep.published = meta.published;
    if (!ep.description || ep.description === 'NA') ep.description = meta.description;
    fixed++;
  }
  return fixed;
}

async function processYouTube(config, backfill = false) {
  const s = ytSettings(config);
  const cutoff = Date.now() - s.window_days * DAY_MS;
  // Approximate dates are coarse ("1 month ago"), so pre-filter with slack.
  const approxCutoff = cutoff - 3 * DAY_MS;
  let totalNew = 0;

  for (const feedId of youtubeFeedIds(config)) {
    console.log(`\n== Feed: ${config.feeds[feedId].title} (${feedId})`);
    for (const channel of config.feeds[feedId].channels) {
      console.log(`\nChecking: ${channel.name} (@${channel.youtube_handle})`);
      const channelDir = path.join(AUDIO_DIR, channel.id);
      fs.mkdirSync(channelDir, { recursive: true });

      const metaFile = path.join(channelDir, 'episodes.json');
      let episodes = fs.existsSync(metaFile) ? JSON.parse(fs.readFileSync(metaFile, 'utf-8')) : [];
      const existingIds = new Set(episodes.map(e => e.id));

      const fixed = repairDates(episodes, s);
      if (fixed) console.log(`  Repaired ${fixed} missing upload dates`);

      const entries = listChannelVideos(channel.youtube_handle, backfill ? 40 : s.scan_per_channel);
      const candidates = entries.filter(e =>
        !existingIds.has(e.id) &&
        !e.isShort &&
        !(e.duration && e.duration < s.min_duration_sec) &&
        !(e.approxPublished && new Date(e.approxPublished).getTime() < approxCutoff)
      );

      let added = 0;
      for (const entry of candidates) {
        if (added >= s.max_new_per_channel_per_run) {
          console.log(`  Cap of ${s.max_new_per_channel_per_run} new per run reached, rest next run`);
          break;
        }
        const meta = fetchVideoMeta(entry.id);
        if (!meta || !meta.published) continue;
        if (meta.liveStatus !== 'not_live' && meta.liveStatus !== 'was_live') continue;
        if (meta.isShort || meta.duration < s.min_duration_sec) continue;
        if (new Date(meta.published).getTime() < cutoff) continue;

        console.log(`  Processing: ${meta.title} (${meta.published.slice(0, 10)})`);
        const audioPath = downloadAudio(entry.id, channelDir);
        if (!audioPath) continue;
        const { size, duration } = getFileInfo(audioPath);
        console.log(`  Uploading to GitHub release...`);
        const releaseUrl = uploadReleaseAsset(channel.id, entry.id, audioPath);
        if (!releaseUrl) continue;
        episodes.push({
          id: entry.id,
          title: meta.title,
          published: meta.published,
          description: meta.description,
          downloaded: true,
          releaseUrl,
          size,
          duration: duration || meta.duration,
          channel: channel.id,
          channelName: channel.name,
          addedAt: new Date().toISOString(),
        });
        // The GitHub release is the hosted copy; drop the local file to keep disk small.
        try { fs.unlinkSync(audioPath); } catch (e) {}
        added++;
        totalNew++;
      }
      if (!added) console.log('  No new videos');

      fs.writeFileSync(metaFile, JSON.stringify(episodes, null, 2));
    }
  }

  return totalNew;
}

function generateYouTubeFeed(config, feedId) {
  const feedConfig = config.feeds[feedId];
  const s = ytSettings(config);
  const cutoff = Date.now() - s.window_days * DAY_MS;
  const base = config.github_pages_base || 'https://breaknbad.github.io/donna-podcasts';
  let allEpisodes = [];

  for (const channel of feedConfig.channels) {
    const metaFile = path.join(AUDIO_DIR, channel.id, 'episodes.json');
    if (!fs.existsSync(metaFile)) continue;
    const episodes = JSON.parse(fs.readFileSync(metaFile, 'utf-8'));
    allEpisodes = allEpisodes.concat(episodes.map(e => ({
      ...e,
      channel: e.channel || channel.id,
      channelName: e.channelName || channel.name,
    })));
  }

  allEpisodes = allEpisodes.filter(e =>
    e.downloaded &&
    isValidDate(e.published) &&
    new Date(e.published).getTime() >= cutoff &&
    !(e.duration && e.duration < s.min_duration_sec)
  );
  allEpisodes.sort((a, b) => new Date(b.published) - new Date(a.published));

  const coverImage = feedConfig.image || `${base}/covers/${feedId}.png`;
  const selfUrl = `${base}/feeds/${feedId}.xml`;
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const fmtDate = (d) => `${months[d.getUTCMonth()]} ${d.getUTCDate()}`;

  const items = allEpisodes.map(e => {
    const audioUrl = e.releaseUrl || getReleaseAssetUrl(e.channel, e.id);
    const pub = new Date(e.published);
    const desc = (e.description && e.description !== 'NA') ? e.description : e.title;
    return `    <item>
      <title>${escapeXml(`${e.channelName} - ${fmtDate(pub)} | ${e.title}`)}</title>
      <description>${escapeXml(e.channelName + ': ' + desc)}</description>
      <link>https://www.youtube.com/watch?v=${escapeXml(e.id)}</link>
      <enclosure url="${escapeXml(audioUrl)}" length="${e.size || 0}" type="audio/mp4"/>
      <guid isPermaLink="false">yt-${escapeXml(e.id)}</guid>
      <pubDate>${pub.toUTCString()}</pubDate>
      <itunes:duration>${formatDuration(e.duration || 0)}</itunes:duration>
      <itunes:author>${escapeXml(e.channelName)}</itunes:author>
      <itunes:explicit>false</itunes:explicit>
      <itunes:episodeType>full</itunes:episodeType>
    </item>`;
  }).join('\n');

  return `<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>${escapeXml(feedConfig.title)}</title>
    <description>${escapeXml(feedConfig.description)}</description>
    <link>https://github.com/breaknbad/donna-podcasts</link>
    <atom:link href="${escapeXml(selfUrl)}" rel="self" type="application/rss+xml"/>
    <language>en-us</language>
    <lastBuildDate>${new Date().toUTCString()}</lastBuildDate>
    <image>
      <url>${escapeXml(coverImage)}</url>
      <title>${escapeXml(feedConfig.title)}</title>
      <link>https://github.com/breaknbad/donna-podcasts</link>
    </image>
    <itunes:author>Donna</itunes:author>
    <itunes:summary>${escapeXml(feedConfig.description)}</itunes:summary>
    <itunes:owner>
      <itunes:name>Donna</itunes:name>
    </itunes:owner>
    <itunes:image href="${escapeXml(coverImage)}"/>
    <itunes:category text="${escapeXml(feedConfig.category || 'Technology')}"/>
    <itunes:explicit>false</itunes:explicit>
    <itunes:type>episodic</itunes:type>
${items}
  </channel>
</rss>`;
}

// ── Curated Feed ──────────────────────────────────────────────────

function fetchPodcastRSS(url) {
  try {
    const xml = execSync(`curl -sL '${url}'`, { encoding: 'utf-8', timeout: 30000, maxBuffer: 50 * 1024 * 1024 });
    const showTitle = xml.match(/<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?<\/title>/)?.[1] || 'Unknown Show';
    const episodes = [];
    const re = /<item>([\s\S]*?)<\/item>/g;
    let match;
    while ((match = re.exec(xml)) !== null) {
      const item = match[1];
      const title = item.match(/<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?<\/title>/)?.[1] || '';
      const description = (item.match(/<description>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?<\/description>/)?.[1] || '').slice(0, 500);
      const audioUrl = item.match(/<enclosure[^>]+url="([^"]+)"/)?.[1] || '';
      const size = item.match(/<enclosure[^>]+length="(\d+)"/)?.[1] || '0';
      const type = item.match(/<enclosure[^>]+type="([^"]+)"/)?.[1] || 'audio/mpeg';
      const pubDate = item.match(/<pubDate>(.*?)<\/pubDate>/)?.[1] || '';
      const duration = item.match(/<itunes:duration>(.*?)<\/itunes:duration>/)?.[1] || '';
      const guid = item.match(/<guid[^>]*>(?:<!\[CDATA\[)?([\s\S]*?)(?:\]\]>)?<\/guid>/)?.[1] || audioUrl;
      if (audioUrl) episodes.push({ title, description, audioUrl, size: parseInt(size), type, pubDate, duration, guid, showTitle });
    }
    return { showTitle, episodes };
  } catch (e) {
    console.error(`  Failed to fetch ${url}: ${e.message.split('\n')[0]}`);
    return { showTitle: '', episodes: [] };
  }
}

function loadCuratedEpisodes() {
  return fs.existsSync(CURATED_EPISODES_FILE) ? JSON.parse(fs.readFileSync(CURATED_EPISODES_FILE, 'utf-8')) : [];
}

function saveCuratedEpisodes(episodes) {
  fs.writeFileSync(CURATED_EPISODES_FILE, JSON.stringify(episodes, null, 2));
}

function addSource(rssUrl) {
  const config = loadConfig();
  if (config.feeds.curated.sources.find(s => s.rss === rssUrl)) return console.log('Already tracking');
  console.log(`Fetching: ${rssUrl}`);
  const { showTitle } = fetchPodcastRSS(rssUrl);
  config.feeds.curated.sources.push({ name: showTitle, rss: rssUrl, addedAt: new Date().toISOString() });
  saveConfig(config);
  console.log(`Added source: ${showTitle}`);
}

function addEpisodeById(episodeGuid) {
  const config = loadConfig();
  const curated = loadCuratedEpisodes();
  for (const source of config.feeds.curated.sources) {
    const { episodes } = fetchPodcastRSS(source.rss);
    const ep = episodes.find(e => e.guid === episodeGuid || e.title.toLowerCase().includes(episodeGuid.toLowerCase()));
    if (ep) {
      if (curated.find(c => c.guid === ep.guid)) return console.log(`Already in feed: ${ep.title}`);
      curated.push({ ...ep, curatedAt: new Date().toISOString(), source: source.name });
      saveCuratedEpisodes(curated);
      return console.log(`Added: ${ep.title} (from ${source.name})`);
    }
  }
  console.log(`Episode not found: ${episodeGuid}`);
}

function generateCuratedFeed(config) {
  const curated = loadCuratedEpisodes();
  const curConfig = config.feeds.curated;
  curated.sort((a, b) => new Date(b.curatedAt) - new Date(a.curatedAt));
  const coverImage = curConfig.image || 'https://github.com/breaknbad/donna-podcasts/releases/download/covers/donnas-picks.png';
  const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
  const fmtDate2 = (s) => { const d = new Date(s); return isNaN(d) ? '' : `${months[d.getMonth()]} ${d.getDate()}`; };
  const items = curated.map(e => {
    const dt = fmtDate2(e.pubDate || e.curatedAt);
    const prefix = dt ? `${e.showTitle} — ${dt}` : e.showTitle;
    return `    <item>
      <title>${escapeXml(`${prefix} | ${e.title}`)}</title>
      <description>${escapeXml('[' + e.showTitle + '] ' + e.description)}</description>
      <enclosure url="${escapeXml(e.audioUrl)}" length="${e.size}" type="${e.type}"/>
      <guid isPermaLink="false">${escapeXml(e.guid)}</guid>
      <pubDate>${e.pubDate || new Date(e.curatedAt).toUTCString()}</pubDate>
      ${e.duration ? `<itunes:duration>${e.duration}</itunes:duration>` : ''}
      <itunes:author>${escapeXml(e.showTitle)}</itunes:author>
    </item>`;
  }).join('\n');

  return `<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>${escapeXml(curConfig.title)}</title>
    <description>${escapeXml(curConfig.description)}</description>
    <link>https://github.com/breaknbad/donna-podcasts</link>
    <language>en-us</language>
    <itunes:author>Donna</itunes:author>
    <itunes:image href="${coverImage}"/>
${items}
  </channel>
</rss>`;
}

// ── Publish ───────────────────────────────────────────────────────

function publish(config) {
  for (const feedId of youtubeFeedIds(config)) {
    console.log(`\nGenerating ${config.feeds[feedId].title} (${feedId}.xml)...`);
    fs.writeFileSync(path.join(FEEDS_DIR, `${feedId}.xml`), generateYouTubeFeed(config, feedId));
  }

  console.log('Generating Curated feed...');
  fs.writeFileSync(path.join(FEEDS_DIR, 'curated.xml'), generateCuratedFeed(config));

  console.log('Pushing to GitHub Pages...');
  try {
    execSync('git add feeds/ *.png covers/ && git diff --cached --quiet || git commit -m "Update feeds ' + new Date().toISOString().split('T')[0] + '"', {
      cwd: BASE_DIR, encoding: 'utf-8', stdio: 'pipe'
    });
    execSync('git push 2>&1', { cwd: BASE_DIR, encoding: 'utf-8', stdio: 'pipe' });
    console.log('Published!');
  } catch (e) {
    if (e.message.includes('nothing to commit')) console.log('No changes to publish');
    else console.error('Push failed:', e.message.split('\n')[0]);
  }
}

// ── Main ──────────────────────────────────────────────────────────

async function main() {
  const args = process.argv.slice(2);
  const config = loadConfig();

  if (args.includes('--add-source')) {
    return addSource(args[args.indexOf('--add-source') + 1]);
  }
  if (args.includes('--add-episode')) {
    return addEpisodeById(args[args.indexOf('--add-episode') + 1]);
  }

  const backfill = args.includes('--backfill') || args.includes('--backfill-all');

  if (args.includes('--youtube') || args.includes('--all') || backfill) {
    const newCount = await processYouTube(config, backfill);
    console.log(`\nYouTube: ${newCount} new episodes`);
  }

  if (args.includes('--publish') || args.includes('--all') || args.includes('--backfill-all')) {
    publish(config);
  }
}

main().catch(e => { console.error(e); process.exit(1); });
