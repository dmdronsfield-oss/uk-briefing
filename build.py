#!/usr/bin/env python3
"""Build a mobile-first UK news briefing as a single static page.

Reads the public RSS feeds of several UK news outlets, groups articles that
cover the same story, ranks stories by how many outlets are running them and
how prominently, and writes site/index.html.

Standard library only, so the GitHub Action needs no install step.
"""

import gzip
import html
import math
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse

try:
    from zoneinfo import ZoneInfo
    LONDON = ZoneInfo("Europe/London")
except Exception:  # pragma: no cover - tzdata missing
    LONDON = timezone.utc

# (outlet, feed url, front) - "front" feeds are edited front pages, so an
# item's position in them says something about how big the story is.
# Outlets are listed in the order used to pick a story's lead article.
FEEDS = [
    ("BBC News", "https://feeds.bbci.co.uk/news/rss.xml", True),
    ("BBC News", "https://feeds.bbci.co.uk/news/uk/rss.xml", True),
    ("BBC News", "https://feeds.bbci.co.uk/news/politics/rss.xml", False),
    ("The Guardian", "https://www.theguardian.com/uk/rss", True),
    ("The Guardian", "https://www.theguardian.com/uk-news/rss", False),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/home.xml", True),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/uk.xml", True),
    ("The Independent", "https://www.independent.co.uk/news/uk/rss", False),
    ("The i Paper", "https://inews.co.uk/category/news/feed", False),
    ("Evening Standard", "https://www.standard.co.uk/news/uk/rss", False),
    ("Daily Mail", "https://www.dailymail.co.uk/news/index.rss", False),
    ("Mirror", "https://www.mirror.co.uk/news/uk-news/?service=rss", False),
    ("Metro", "https://metro.co.uk/news/uk/feed/", False),
]
OUTLET_ORDER = []
for _name, _url, _front in FEEDS:
    if _name not in OUTLET_ORDER:
        OUTLET_ORDER.append(_name)

MAX_AGE_HOURS = 30      # ignore anything older than this
TOP_STORIES = 10        # stories shown with a summary
MORE_STORIES = 18       # stories shown as a headline only
MAX_SINGLES = 3         # single-outlet headlines allowed per outlet
MIN_ITEMS = 25          # fewer than this and we assume the fetch went wrong
SIMILARITY = 0.30       # how alike two articles must be to count as one story
NAME_BOOST = 2.0        # extra weight for names and numbers when comparing
USER_AGENT = "uk-news-briefing/1.0 (personal RSS reader)"

# Sections that are not news: skip them wherever they appear in a link.
SKIP_PATHS = re.compile(
    r"/(sport|football|cricket|rugby-union|formula1|tennis|golf|boxing|"
    r"lifeandstyle|commentisfree|tv-and-radio|tvshowbiz|showbiz|celebs|"
    r"femail|food|fashion|travel|games|crosswords|culture|music|film|books|"
    r"stage|artanddesign|voices|opinion|puzzles|horoscopes|lifestyle|"
    r"entertainment|sounds|iplayer|videos?|galleries|wires|money/saving|"
    r"shopping|deals|quiz|tv|soaps|lottery|weather/horoscope)(/|$)"
)
SKIP_TITLES = re.compile(
    r"(winning numbers|lottery results|horoscope|quiz of the|crossword|"
    r"in pictures|cartoon|letters:|corrections and clarifications|"
    r"what's on tv|puzzle|wordle)",
    re.I,
)

STOPWORDS = set(
    """a about after again against all also am an and any are as at be because
    been before being between both but by can could did do does doing down
    during each few for from further had has have having he her here hers him
    his how i if in into is it its just me more most my new no nor not now of
    off on once only or other our out over own s same she should so some such
    t than that the their them then there these they this those through to
    too under until up very was we were what when where which while who whom
    why will with would you your says say said after amid over live latest
    news update updates first year years day days week people man woman
    one two uk britain british""".split()
)

MEDIA = "{http://search.yahoo.com/mrss/}"
ATOM = "{http://www.w3.org/2005/Atom}"


# ---------------------------------------------------------------- fetching

def fetch(url):
    """Return the feed body as bytes, or None if the outlet is unavailable."""
    for agent in (USER_AGENT, "curl/8.7.1"):
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": agent,
                    "Accept": "application/rss+xml, application/xml, text/xml, */*",
                    "Accept-Encoding": "gzip",
                },
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                body = resp.read()
            if body[:2] == b"\x1f\x8b":
                body = gzip.decompress(body)
            return body
        except Exception as exc:  # network errors, 4xx/5xx, bad gzip
            last = exc
    print("  ! %s: %s" % (url, last), file=sys.stderr)
    return None


TAG = re.compile(r"<[^>]+>")
SPACE = re.compile(r"\s+")


def clean(text):
    """Feed text to plain text: drop markup, decode entities, tidy spaces."""
    if not text:
        return ""
    text = re.sub(r"(?i)</p>|<br\s*/?>", " \n ", text)
    text = TAG.sub(" ", text)
    text = html.unescape(html.unescape(text))
    text = text.replace("\u00a0", " ")
    text = re.sub(r"(?i)continue reading\.*\s*$", "", text.strip())
    return SPACE.sub(" ", text).strip()


def summarise(text, limit=230):
    """Trim a standfirst to a couple of sentences that fit on a phone."""
    text = clean(text)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    if stop >= 90:
        return cut[: stop + 1]
    return cut[: cut.rfind(" ")].rstrip(",;:- ") + "\u2026"


def parse_date(text):
    if not text:
        return None
    try:
        when = parsedate_to_datetime(text.strip())
    except Exception:
        try:
            when = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
        except Exception:
            return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc)


def parse_feed(body, outlet, front):
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        print("  ! %s: unreadable feed (%s)" % (outlet, exc), file=sys.stderr)
        return []
    items = []
    for pos, node in enumerate(root.iter("item")):
        title = clean(node.findtext("title"))
        link = (node.findtext("link") or "").strip()
        if not link:
            atom = node.find(ATOM + "link")
            link = atom.get("href", "") if atom is not None else ""
        when = parse_date(
            node.findtext("pubDate")
            or node.findtext("{http://purl.org/dc/elements/1.1/}date")
        )
        if not title or not when or urlparse(link).scheme not in ("http", "https"):
            continue
        desc = node.findtext("description") or node.findtext(MEDIA + "description")
        items.append(
            {
                "outlet": outlet,
                "title": title,
                "link": link,
                "summary": summarise(desc),
                "when": when,
                "pos": pos,
                "front": front,
            }
        )
    return items


def collect(now):
    with ThreadPoolExecutor(max_workers=8) as pool:
        bodies = list(pool.map(lambda feed: fetch(feed[1]), FEEDS))

    items, seen, live = [], set(), []
    cutoff = now - timedelta(hours=MAX_AGE_HOURS)
    for (outlet, url, front), body in zip(FEEDS, bodies):
        if body is None:
            continue
        parsed = parse_feed(body, outlet, front)
        print("  %-17s %3d items  %s" % (outlet, len(parsed), url))
        if parsed and outlet not in live:
            live.append(outlet)
        for item in parsed:
            path = urlparse(item["link"]).path.lower()
            key = item["link"].split("?")[0].split("#")[0].rstrip("/")
            if key in seen:
                continue
            if item["when"] < cutoff or item["when"] > now + timedelta(minutes=30):
                continue
            if SKIP_PATHS.search(path) or SKIP_TITLES.search(item["title"]):
                continue
            seen.add(key)
            items.append(item)
    return items, live


# -------------------------------------------------------------- clustering

WORD = re.compile(r"[a-z0-9][a-z0-9'\u2019-]*")


def stem(word):
    word = word.replace("\u2019", "'")
    if word.endswith("'s"):
        word = word[:-2]
    word = word.strip("'-")
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def words(text):
    out = []
    for raw in WORD.findall(text.lower()):
        word = stem(raw)
        if len(word) > 1 and word not in STOPWORDS:
            out.append(word)
    return out


SENTENCE = re.compile(r"(?<=[.!?:])\s+")
RAW_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\u2019-]*")


def find_names(items):
    """Words that are usually capitalised mid-sentence: people, places,
    organisations. They tell two similar-sounding stories apart, such as two
    unrelated stabbings, far better than the verbs do."""
    upper, lower = Counter(), Counter()
    for item in items:
        for text in (item["title"], item["summary"]):
            for sentence in SENTENCE.split(text):
                for raw in RAW_WORD.findall(sentence)[1:]:
                    word = stem(raw.lower())
                    if raw[0].isupper():
                        upper[word] += 1
                    elif raw[0].islower():
                        lower[word] += 1
    return set(word for word, count in upper.items() if count > lower[word])


def vectorise(items):
    """TF-IDF vectors. Headline words count for more than summary words, and
    names and numbers count for more than ordinary words."""
    names = find_names(items)
    bags = []
    for item in items:
        bag = Counter()
        for word in words(item["title"]):
            bag[word] += 1.5
        for word in set(words(item["summary"])):
            bag[word] += 1.0
        for word in bag:
            if word in names or word[0].isdigit():
                bag[word] *= NAME_BOOST
        bags.append(bag)

    seen_in = Counter()
    for bag in bags:
        seen_in.update(bag.keys())
    total = len(bags)

    for item, bag in zip(items, bags):
        vec = {
            word: weight * math.log((total + 1) / (seen_in[word] + 0.5))
            for word, weight in bag.items()
        }
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        item["vec"] = {word: v / norm for word, v in vec.items()}


def cosine(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(weight * b.get(word, 0.0) for word, weight in a.items())


def cluster(items):
    """Average-link grouping: an article joins the story it most resembles,
    judged against the whole story so unrelated ones cannot chain together."""
    vectorise(items)
    clusters = []
    for item in sorted(items, key=lambda i: i["when"]):
        best, best_sim = None, SIMILARITY
        for group in clusters:
            sims = [cosine(item["vec"], other["vec"]) for other in group]
            sim = 0.5 * max(sims) + 0.5 * (sum(sims) / len(sims))
            if sim > best_sim:
                best, best_sim = group, sim
        if best is None:
            clusters.append([item])
        else:
            best.append(item)
    return clusters


def rank(clusters, now):
    stories = []
    for group in clusters:
        by_outlet = {}
        for item in group:
            current = by_outlet.get(item["outlet"])
            better = current is None or (item["front"], -item["pos"]) > (
                current["front"],
                -current["pos"],
            )
            if better:
                by_outlet[item["outlet"]] = item

        newest = max(item["when"] for item in group)
        age = max(0.0, (now - newest).total_seconds() / 3600)
        prominence = sum(
            max(0.0, 1 - item["pos"] / 12.0)
            for item in by_outlet.values()
            if item["front"]
        )
        score = (
            3.0 * (len(by_outlet) - 1)
            + 2.0 * prominence
            + 2.0 * math.exp(-age / 8.0)
        )

        ordered = sorted(by_outlet.values(), key=lambda i: OUTLET_ORDER.index(i["outlet"]))
        lead = next((i for i in ordered if i["summary"]), ordered[0])
        stories.append(
            {
                "lead": lead,
                "others": [i for i in ordered if i is not lead],
                "when": newest,
                "outlets": len(by_outlet),
                "score": score,
            }
        )
    stories.sort(key=lambda s: s["score"], reverse=True)
    return stories


# --------------------------------------------------------------- rendering

def esc(text):
    return html.escape(text, quote=True)


def stamp(when):
    local = when.astimezone(LONDON)
    return '<time datetime="%s" data-rel>%s</time>' % (
        when.strftime("%Y-%m-%dT%H:%M:%SZ"),
        local.strftime("%H:%M"),
    )


def render_top(index, story):
    lead = story["lead"]
    parts = ['<li class="story">', '<span class="rank">%d</span>' % index, "<div>"]
    parts.append(
        '<h3><a href="%s" rel="noopener">%s</a></h3>' % (esc(lead["link"]), esc(lead["title"]))
    )
    if lead["summary"]:
        parts.append('<p class="sum">%s</p>' % esc(lead["summary"]))
    parts.append(
        '<p class="meta"><span class="src">%s</span> \u00b7 %s</p>'
        % (esc(lead["outlet"]), stamp(story["when"]))
    )
    if story["others"]:
        links = "".join(
            '<a href="%s" rel="noopener">%s</a>' % (esc(i["link"]), esc(i["outlet"]))
            for i in story["others"]
        )
        parts.append('<p class="also"><span>Also in</span>%s</p>' % links)
    parts.append("</div></li>")
    return "".join(parts)


def render_more(story):
    lead = story["lead"]
    extra = ""
    if story["others"]:
        count = len(story["others"])
        extra = " \u00b7 +%d other outlet%s" % (count, "" if count == 1 else "s")
    return (
        '<li><a href="%s" rel="noopener">%s</a>'
        '<p class="meta"><span class="src">%s</span> \u00b7 %s%s</p></li>'
        % (esc(lead["link"]), esc(lead["title"]), esc(lead["outlet"]), stamp(story["when"]), extra)
    )


PAGE = """<!doctype html>
<html lang="en-GB">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>UK Briefing</title>
<meta name="description" content="The main UK news stories, refreshed automatically through the day.">
<meta name="robots" content="noindex">
<meta name="theme-color" content="#f6f4ef" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#14161a" media="(prefers-color-scheme: dark)">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="UK Briefing">
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%23b3261e'/%3E%3Cpath d='M16 20h32M16 32h32M16 44h20' stroke='%23fff' stroke-width='6' stroke-linecap='round'/%3E%3C/svg%3E">
<style>
:root {
  --bg: #f6f4ef; --card: #ffffff; --ink: #17191c; --soft: #4a4f57;
  --faint: #6b7079; --rule: #e2ded5; --accent: #b3261e; --chip: #efece5;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14161a; --card: #1c1f24; --ink: #eceae6; --soft: #b9bcc2;
    --faint: #8f949c; --rule: #2c3037; --accent: #ff8a7a; --chip: #262a31;
  }
}
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
}
main { max-width: 680px; margin: 0 auto; padding: 0 16px 48px; }
a { color: inherit; text-decoration: none; }
a:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 4px; }

header { padding: 28px 0 18px; border-bottom: 3px solid var(--ink); }
header p { margin: 0; }
.kicker { font-size: 13px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: var(--accent); }
h1 { margin: 2px 0 6px; font: 700 34px/1.1 "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif; letter-spacing: -.01em; }
.updated { font-size: 14px; color: var(--faint); }
.stale { color: var(--accent); font-weight: 600; }

h2 { margin: 28px 0 4px; font-size: 13px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--faint); }
ol, ul { list-style: none; margin: 0; padding: 0; }

.story { display: grid; grid-template-columns: 30px 1fr; gap: 0 8px; padding: 18px 0; border-bottom: 1px solid var(--rule); }
.rank { font: 700 22px/1.25 "Iowan Old Style", Palatino, Georgia, serif; color: var(--accent); font-variant-numeric: tabular-nums; }
h3 { margin: 0; font: 700 21px/1.25 "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif; text-wrap: balance; }
h3 a:active, .more a:active { color: var(--accent); }
.sum { margin: 8px 0 0; color: var(--soft); font-size: 16px; line-height: 1.5; }
.meta { margin: 8px 0 0; font-size: 13px; color: var(--faint); }
.src { font-weight: 600; color: var(--soft); }
.also { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin: 10px 0 0; font-size: 13px; color: var(--faint); }
.also span { margin-right: 2px; }
.also a { display: inline-flex; align-items: center; min-height: 32px; padding: 0 11px; border-radius: 16px; background: var(--chip); color: var(--soft); font-weight: 500; }

.more li { padding: 14px 0; border-bottom: 1px solid var(--rule); }
.more a { display: block; font-size: 17px; font-weight: 600; line-height: 1.35; }
.more .meta { margin-top: 4px; }

footer { margin-top: 32px; font-size: 13px; line-height: 1.6; color: var(--faint); }
footer p { margin: 0 0 8px; }
@media (min-width: 600px) { h1 { font-size: 42px; } h3 { font-size: 24px; } main { padding-top: 12px; } }
</style>
</head>
<body>
<main>
<header>
  <p class="kicker">__DATE__</p>
  <h1>UK Briefing</h1>
  <p class="updated">Updated <time id="built" datetime="__BUILT_ISO__">__BUILT_TIME__</time><span id="age"></span></p>
</header>

<section aria-labelledby="top">
  <h2 id="top">Top stories</h2>
  <ol>
__TOP__
  </ol>
</section>

<section aria-labelledby="more">
  <h2 id="more">More headlines</h2>
  <ul class="more">
__MORE__
  </ul>
</section>

<footer>
  <p>Stories are ranked by how many outlets are covering them and how prominently. Headlines and summaries belong to their publishers; every link opens the original article.</p>
  <p>Sources this update: __SOURCES__.</p>
  <p>Rebuilt automatically about every 30 minutes.</p>
</footer>
</main>
<script>
(function () {
  function ago(then, now) {
    var mins = Math.round((now - then) / 60000);
    if (mins < 1) return "just now";
    if (mins < 60) return mins + " min ago";
    var hours = Math.round(mins / 60);
    if (hours < 24) return hours + (hours === 1 ? " hr ago" : " hrs ago");
    return "yesterday";
  }
  var built = new Date(document.getElementById("built").dateTime);
  var loaded = Date.now();
  function paint() {
    var now = Date.now();
    document.querySelectorAll("time[data-rel]").forEach(function (el) {
      el.textContent = ago(new Date(el.dateTime), now);
    });
    var age = document.getElementById("age");
    var mins = (now - built) / 60000;
    age.textContent = " \\u00b7 " + ago(built, now);
    age.className = mins > 180 ? "stale" : "";
  }
  paint();
  setInterval(paint, 60000);
  // Reopening the page from the home screen should show fresh news.
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && Date.now() - loaded > 15 * 60000) location.reload();
  });
})();
</script>
</body>
</html>
"""


def render(stories, live, now):
    local = now.astimezone(LONDON)
    top = stories[:TOP_STORIES]
    # Stories only one outlet is running are capped per outlet, so a feed
    # that publishes a lot cannot fill the list on its own.
    more, singles = [], Counter()
    for story in stories[TOP_STORIES:]:
        outlet = story["lead"]["outlet"]
        if story["outlets"] == 1:
            if singles[outlet] >= MAX_SINGLES:
                continue
            singles[outlet] += 1
        more.append(story)
        if len(more) == MORE_STORIES:
            break
    page = PAGE
    replacements = {
        "__DATE__": esc("%s %d %s" % (local.strftime("%A"), local.day, local.strftime("%B %Y"))),
        "__BUILT_ISO__": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "__BUILT_TIME__": local.strftime("%H:%M"),
        "__TOP__": "\n".join(render_top(n, s) for n, s in enumerate(top, 1)),
        "__MORE__": "\n".join(render_more(s) for s in more),
        "__SOURCES__": esc(", ".join(live)),
    }
    for key, value in replacements.items():
        page = page.replace(key, value)
    return page


def main():
    now = datetime.now(timezone.utc)
    print("Fetching feeds")
    items, live = collect(now)
    print("%d recent articles from %d outlets" % (len(items), len(live)))
    if len(items) < MIN_ITEMS or len(live) < 2:
        print("Too little came back; keeping the previous page.", file=sys.stderr)
        return 1

    stories = rank(cluster(items), now)
    for story in stories[:TOP_STORIES]:
        print("  %5.1f  %d outlets  %s" % (story["score"], story["outlets"], story["lead"]["title"][:80]))

    out = Path(__file__).resolve().parent / "site"
    out.mkdir(exist_ok=True)
    (out / "index.html").write_text(render(stories, live, now), encoding="utf-8")
    print("Wrote %s" % (out / "index.html"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
