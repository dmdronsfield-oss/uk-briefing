#!/usr/bin/env python3
"""Build a mobile-first UK news briefing as a single static page.

Reads the public RSS feeds of several UK news outlets, groups articles that
cover the same story, files each story under a section, ranks stories by how
many outlets are running them and how prominently, and writes site/index.html.

The page itself remembers, on the reader's device, which stories it has
already shown, so it can list what is new since the last visit.

Standard library only, so the GitHub Action needs no install step.
"""

import gzip
import hashlib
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

# The sections of the page, in the order they appear.
SECTIONS = ["UK", "Politics", "World", "Business", "Science", "Culture", "Sport"]
SECTION_TITLES = {
    "UK": "UK",
    "Politics": "Politics",
    "World": "World",
    "Business": "Business",
    "Science": "Science, health & tech",
    "Culture": "Culture",
    "Sport": "Sport",
}

# (outlet, feed url, section, prominence)
#   section     what the feed covers, or None for a mixed feed
#   prominence  1.0 for an edited front page, 0.4 for an edited section page,
#               0 for a feed that is simply newest-first. An item's position
#               in an edited feed says something about how big the story is.
# Outlets are listed in the order used to pick a story's lead article.
FEEDS = [
    ("BBC News", "https://feeds.bbci.co.uk/news/rss.xml", None, 1.0),
    ("BBC News", "https://feeds.bbci.co.uk/news/uk/rss.xml", "UK", 1.0),
    ("BBC News", "https://feeds.bbci.co.uk/news/politics/rss.xml", "Politics", 0.4),
    ("BBC News", "https://feeds.bbci.co.uk/news/world/rss.xml", "World", 0.4),
    ("BBC News", "https://feeds.bbci.co.uk/news/business/rss.xml", "Business", 0.4),
    ("BBC News", "https://feeds.bbci.co.uk/news/health/rss.xml", "Science", 0.4),
    ("BBC News", "https://feeds.bbci.co.uk/news/science_and_environment/rss.xml", "Science", 0.4),
    ("BBC News", "https://feeds.bbci.co.uk/news/technology/rss.xml", "Science", 0.4),
    ("BBC News", "https://feeds.bbci.co.uk/news/entertainment_and_arts/rss.xml", "Culture", 0.4),
    ("BBC News", "https://feeds.bbci.co.uk/sport/rss.xml", "Sport", 0.4),
    ("The Guardian", "https://www.theguardian.com/uk/rss", None, 1.0),
    ("The Guardian", "https://www.theguardian.com/uk-news/rss", "UK", 0),
    ("The Guardian", "https://www.theguardian.com/politics/rss", "Politics", 0),
    ("The Guardian", "https://www.theguardian.com/world/rss", "World", 0),
    ("The Guardian", "https://www.theguardian.com/uk/business/rss", "Business", 0.4),
    ("The Guardian", "https://www.theguardian.com/uk/sport/rss", "Sport", 0.4),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/home.xml", None, 1.0),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/uk.xml", "UK", 1.0),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/politics.xml", "Politics", 0.4),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/world.xml", "World", 0.4),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/business.xml", "Business", 0.4),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/technology.xml", "Science", 0.4),
    ("Sky News", "https://feeds.skynews.com/feeds/rss/entertainment.xml", "Culture", 0.4),
    ("Sky Sports", "https://www.skysports.com/rss/12040", "Sport", 0.4),
    ("The Independent", "https://www.independent.co.uk/news/uk/rss", "UK", 0),
    ("The i Paper", "https://inews.co.uk/category/news/feed", None, 0),
    ("Evening Standard", "https://www.standard.co.uk/news/uk/rss", "UK", 0),
    ("Daily Mail", "https://www.dailymail.co.uk/news/index.rss", None, 0),
    ("Mirror", "https://www.mirror.co.uk/news/uk-news/?service=rss", "UK", 0),
    ("Metro", "https://metro.co.uk/news/uk/feed/", "UK", 0),
]
OUTLET_ORDER = []
for _feed in FEEDS:
    if _feed[0] not in OUTLET_ORDER:
        OUTLET_ORDER.append(_feed[0])

MAX_AGE_HOURS = 36      # ignore anything older than this
TOP_STORIES = 8         # stories in the lead list, drawn from every section but sport
PER_SECTION = 6         # further stories listed under each section
MAX_SINGLES = 2         # per section, stories only one outlet is running, per outlet
MIN_ITEMS = 25          # fewer than this and we assume the fetch went wrong
SIMILARITY = 0.22       # how alike two groups of articles must be, on average, to merge
SINGLE_WORD_CAP = 0.10  # the most one shared word can add to a similarity
NAME_BOOST = 2.0        # extra weight for names and numbers when comparing
USER_AGENT = "uk-news-briefing/1.0 (personal RSS reader)"

# Sections that are not news: skip them wherever they appear in a link.
SKIP_PATHS = re.compile(
    r"/(lifeandstyle|commentisfree|tv-and-radio|tvshowbiz|showbiz|celebs|"
    r"femail|food|fashion|travel|games|crosswords|culture|music|film|books|"
    r"stage|artanddesign|voices|opinion|puzzles|horoscopes|lifestyle|"
    r"life-style|entertainment|sounds|iplayer|videos?|galleries|gallery|"
    r"wires|shopping|deals|quiz|tv|soaps|lottery|live-blog|transfer-centre)(/|$)"
)
SKIP_TITLES = re.compile(
    r"(winning numbers|lottery results|horoscope|quiz of the|crossword|"
    r"in pictures|photos of|cartoon|letters:|corrections and clarifications|"
    r"what's on tv|puzzle|wordle|^papers:|transfer rumours|\bquiz\b|"
    r"\s\|\s)",  # "Headline | Writer" marks opinion pieces and letters
    re.I,
)

# A folder name in an article's address that tells us its section.
PATH_SECTIONS = {}
for _section, _folders in {
    "UK": "uk-news uk home-news crime royals education society law london "
          "transport scotland wales northern-ireland england",
    "Politics": "politics",
    "World": "world world-news us-news americas europe asia africa middle-east "
             "australia-news global-development us",
    "Business": "business money economy finance markets",
    "Science": "science technology tech health environment climate "
               "climate-change sciencetech",
    "Sport": "sport football cricket rugby-union rugby-league tennis golf "
             "formula1 f1 boxing athletics cycling racing darts snooker nfl nba",
}.items():
    for _folder in _folders.split():
        PATH_SECTIONS[_folder] = _section

# Words that point to a section when the feed and the address do not.
def _pattern(words, phrases=()):
    terms = sorted(set(words.split()) | set(phrases), key=len, reverse=True)
    return re.compile(r"\b(%s)\b" % "|".join(re.escape(term) for term in terms))


SECTION_PATTERNS = {
    "Politics": _pattern(
        "mp mps minister ministers chancellor labour tory tories conservatives "
        "snp commons lords parliament downing westminster cabinet election "
        "by-election manifesto whitehall holyrood senedd stormont",
        ["prime minister", "home secretary", "foreign secretary", "reform uk",
         "lib dem", "lib dems", "shadow cabinet"],
    ),
    "World": _pattern(
        "trump american americans washington russia russian ukraine putin "
        "zelensky china chinese beijing israel israeli gaza iran eu european "
        "france french germany german india pakistan australia australian "
        "sydney canada mexico japan korea nato pope vatican texas florida "
        "california boston chicago oregon republican democrat hollywood",
        ["white house", "new york", "los angeles"],
    ),
    "Business": _pattern(
        "economy inflation ftse shares profits retailer retailers unemployment "
        "mortgage mortgages takeover investors investor ceo shareholders",
        ["bank of england", "interest rates", "energy bills", "high street",
         "stock market"],
    ),
    "Science": _pattern(
        "nhs cancer patients vaccine scientists researchers climate ai openai "
        "nasa species chatbot chatbots dementia virus supermoon asteroid"
    ),
    "Culture": _pattern(
        "film album singer actor actress netflix bafta oscars eurovision "
        "musical strictly",
        ["box office", "number one", "tv show", "west end"],
    ),
    "Sport": _pattern(
        "striker goalkeeper wicket ashes wimbledon",
        ["premier league", "champions league", "grand prix", "six nations"],
    ),
}
US_PATTERN = re.compile(r"\bUS\b|\bU\.S\.")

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


def parse_feed(body, outlet):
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
            }
        )
    return items


def path_section(path):
    """The section named by the folders of an article's address, if any."""
    folders = path.strip("/").split("/")[:-1]
    for folder in reversed(folders):
        if folder in PATH_SECTIONS:
            return PATH_SECTIONS[folder]
    return None


def word_section(text):
    """The section an article's wording points to, and how strongly."""
    low = text.lower()
    best, best_hits = None, 0
    for section in SECTIONS:
        pattern = SECTION_PATTERNS.get(section)
        if pattern is None:
            continue
        hits = len(set(pattern.findall(low)))
        if section == "World" and US_PATTERN.search(text):
            hits += 1
        if hits > best_hits:
            best, best_hits = section, hits
    return best, best_hits


def collect(now):
    with ThreadPoolExecutor(max_workers=10) as pool:
        bodies = list(pool.map(lambda feed: fetch(feed[1]), FEEDS))

    found, live = {}, []
    cutoff = now - timedelta(hours=MAX_AGE_HOURS)
    for (outlet, url, section, weight), body in zip(FEEDS, bodies):
        if body is None:
            continue
        parsed = parse_feed(body, outlet)
        print("  %-17s %3d items  %s" % (outlet, len(parsed), url))
        if parsed and outlet not in live:
            live.append(outlet)
        for item in parsed:
            if item["when"] < cutoff or item["when"] > now + timedelta(minutes=30):
                continue
            path = urlparse(item["link"]).path.lower()
            if SKIP_PATHS.search(path) or SKIP_TITLES.search(item["title"]):
                continue
            key = item["link"].split("?")[0].split("#")[0].rstrip("/")
            known = found.get(key)
            if known is None:
                known = found[key] = item
                item["id"] = hashlib.sha1(key.encode("utf-8")).hexdigest()[:7]
                item["prominence"] = 0.0
                # Each clue to the article's section gets a vote. A named
                # section outweighs the catch-all "UK".
                item["votes"] = Counter()
                where = path_section(path)
                if where:
                    item["votes"][where] += 2 if where == "UK" else 3
                guess, hits = word_section(item["title"] + " " + item["summary"])
                if guess:
                    item["votes"][guess] += (0.75, 1.5, 2.5)[min(hits, 3) - 1]
            # The same article can sit in several feeds: pool what they say.
            if section:
                known["votes"][section] += 1 if section == "UK" else 3
            known["prominence"] = max(
                known["prominence"], weight * max(0.0, 1 - item["pos"] / 12.0)
            )
    return list(found.values()), live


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


def similarities(items):
    """Cosine similarity for every pair of articles that share a word.

    No single shared word may count for more than SINGLE_WORD_CAP, so two
    articles need several words in common to look alike. Otherwise one place
    name ("Scotland", "London") is enough to link unrelated stories."""
    index = {}
    for n, item in enumerate(items):
        for word, weight in item["vec"].items():
            index.setdefault(word, []).append((n, weight))
    link = [dict() for _ in items]
    for postings in index.values():
        for i, (a, weight_a) in enumerate(postings):
            row = link[a]
            for b, weight_b in postings[i + 1:]:
                row[b] = row.get(b, 0.0) + min(weight_a * weight_b, SINGLE_WORD_CAP)
    return link


def cluster(items):
    """Group articles into stories by average-link clustering.

    Every article starts as its own story. The two most alike stories merge,
    again and again, until no two are alike enough. "Alike" is the average
    similarity across all their articles, so one article that mentions two
    stories cannot pull them together, and the result does not depend on the
    order the articles arrived in."""
    vectorise(items)
    half = similarities(items)

    # link[a][b]: summed similarity between the articles of stories a and b.
    link = {n: {} for n in range(len(items))}
    for a, row in enumerate(half):
        for b, sim in row.items():
            if sim >= 0.05:
                link[a][b] = sim
                link[b][a] = sim
    members = {n: [n] for n in range(len(items))}

    while True:
        best, best_avg = None, SIMILARITY
        for a, row in link.items():
            size_a = len(members[a])
            for b, total in row.items():
                if a < b:
                    avg = total / (size_a * len(members[b]))
                    if avg > best_avg:
                        best, best_avg = (a, b), avg
        if best is None:
            break
        a, b = best
        for c, total in link.pop(b).items():
            del link[c][b]
            if c != a:
                link[a][c] = link[c][a] = link[a].get(c, 0.0) + total
        members[a].extend(members.pop(b))

    return [[items[n] for n in group] for group in members.values()]


def rank(clusters, now):
    stories = []
    for group in clusters:
        by_outlet, votes = {}, Counter()
        for item in group:
            votes.update(item["votes"])
            current = by_outlet.get(item["outlet"])
            if current is None or item["prominence"] > current["prominence"]:
                by_outlet[item["outlet"]] = item

        section = "UK"
        if votes:
            section = max(SECTIONS, key=lambda name: votes[name])

        newest = max(item["when"] for item in group)
        age = max(0.0, (now - newest).total_seconds() / 3600)
        prominence = sum(item["prominence"] for item in by_outlet.values())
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
                "ids": sorted(item["id"] for item in group),
                "section": section,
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


def attrs(story):
    # data-ids lists every article in the story, so the page can tell on the
    # reader's phone whether they have seen any of them before.
    return 'data-ids="%s" data-sec="%s"' % (" ".join(story["ids"]), esc(story["section"]))


def render_lead(index, story):
    lead = story["lead"]
    parts = [
        '<li class="story lead" %s>' % attrs(story),
        '<span class="rank">%d</span>' % index,
        "<div>",
        '<p class="kick">%s</p>' % esc(story["section"]),
        '<h3><a class="hl" href="%s" rel="noopener">%s</a></h3>'
        % (esc(lead["link"]), esc(lead["title"])),
    ]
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


def render_item(story):
    lead = story["lead"]
    extra = ""
    if story["others"]:
        count = len(story["others"])
        extra = " \u00b7 +%d other outlet%s" % (count, "" if count == 1 else "s")
    summary = ""
    if lead["summary"]:
        summary = '<p class="sum">%s</p>' % esc(lead["summary"])
    return (
        '<li class="story item" %s>'
        '<h3><a class="hl" href="%s" rel="noopener">%s</a></h3>%s'
        '<p class="meta"><span class="src">%s</span> \u00b7 %s%s</p></li>'
        % (
            attrs(story),
            esc(lead["link"]),
            esc(lead["title"]),
            summary,
            esc(lead["outlet"]),
            stamp(story["when"]),
            extra,
        )
    )


def anchor(section):
    return "sec-" + section.lower()


def render_section(section, picked):
    extra = ' sport-only' if section == "Sport" else ""
    return (
        '<section id="%s" class="sec%s" aria-labelledby="%s-h">\n'
        '  <h2 id="%s-h">%s</h2>\n  <ul>\n%s\n  </ul>\n</section>'
        % (
            anchor(section),
            extra,
            anchor(section),
            anchor(section),
            esc(SECTION_TITLES[section]),
            "\n".join(render_item(story) for story in picked),
        )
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
<script>
// Before the page draws, so the sport section never flashes on or off.
try { if (localStorage.getItem("ukb.sport") === "1") document.documentElement.classList.add("sport"); } catch (e) {}
</script>
<style>
:root {
  --bg: #f6f4ef; --ink: #17191c; --soft: #4a4f57; --faint: #6b7079;
  --rule: #e2ded5; --accent: #b3261e; --chip: #ebe7df; --new: #0b6b4f; --newbg: #e3f1ea;
  --serif: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, serif;
  color-scheme: light dark;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #14161a; --ink: #eceae6; --soft: #b9bcc2; --faint: #8f949c;
    --rule: #2c3037; --accent: #ff8a7a; --chip: #262a31; --new: #7fd6b3; --newbg: #17302a;
  }
}
* { box-sizing: border-box; }
[hidden] { display: none !important; }
html:not(.sport) .sport-only { display: none !important; }
html { -webkit-text-size-adjust: 100%; scroll-behavior: smooth; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
  padding: env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
}
main { max-width: 680px; margin: 0 auto; padding: 0 16px 48px; }
a { color: inherit; text-decoration: none; }
a:focus-visible, input:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 4px; }
ol, ul { list-style: none; margin: 0; padding: 0; }
p { margin: 0; }

header { padding: 28px 0 14px; }
.date { font-size: 13px; font-weight: 600; letter-spacing: .08em; text-transform: uppercase; color: var(--accent); }
h1 { margin: 2px 0 6px; font: 700 34px/1.1 var(--serif); letter-spacing: -.01em; }
.updated { font-size: 14px; color: var(--faint); }
.stale { color: var(--accent); font-weight: 600; }

.tabs {
  position: sticky; top: 0; z-index: 5; display: flex; gap: 6px;
  margin: 0 -16px; padding: 8px 16px; overflow-x: auto; white-space: nowrap;
  background: var(--bg); border-top: 3px solid var(--ink); border-bottom: 1px solid var(--rule);
  scrollbar-width: none;
}
.tabs::-webkit-scrollbar { display: none; }
.tabs a {
  display: inline-flex; align-items: center; min-height: 36px; padding: 0 13px;
  border-radius: 18px; background: var(--chip); color: var(--soft); font-size: 14px; font-weight: 600;
}
.tabs a:active { color: var(--accent); }
.tabs #tab-new { background: var(--newbg); color: var(--new); }

section { scroll-margin-top: 60px; }
h2 { margin: 30px 0 0; padding-top: 10px; border-top: 2px solid var(--ink); font: 700 22px/1.2 var(--serif); }
#top h2, #new h2 { border-top: 0; margin-top: 18px; }

.story { padding: 16px 0; border-bottom: 1px solid var(--rule); }
.lead { display: grid; grid-template-columns: 30px 1fr; gap: 0 8px; padding: 18px 0; }
.rank { font: 700 22px/1.25 var(--serif); color: var(--accent); font-variant-numeric: tabular-nums; padding-top: 18px; }
.kick { font-size: 12px; font-weight: 700; letter-spacing: .08em; text-transform: uppercase; color: var(--accent); margin-bottom: 2px; line-height: 16px; }
h3 { margin: 0; text-wrap: balance; }
.lead h3 { font: 700 21px/1.25 var(--serif); }
.item h3 { font-size: 17px; font-weight: 600; line-height: 1.35; }
.hl:active { color: var(--accent); }
.sum { margin-top: 8px; color: var(--soft); }
.item .sum { margin-top: 4px; font-size: 15px; line-height: 1.45; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
.meta { margin-top: 8px; font-size: 13px; color: var(--faint); }
.item .meta, .newlist .meta { margin-top: 5px; }
.src { font-weight: 600; color: var(--soft); }
.new { display: inline-block; margin-right: 6px; padding: 0 7px; border-radius: 9px; background: var(--newbg); color: var(--new); font-size: 11px; font-weight: 700; letter-spacing: .05em; text-transform: uppercase; line-height: 18px; }
.also { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-top: 10px; font-size: 13px; color: var(--faint); }
.also span { margin-right: 2px; }
.also a { display: inline-flex; align-items: center; min-height: 32px; padding: 0 11px; border-radius: 16px; background: var(--chip); color: var(--soft); font-weight: 500; }

#new { margin-top: 16px; padding: 0 14px 4px; border-radius: 12px; background: var(--newbg); }
#new h2 { margin-top: 0; padding-top: 14px; font-size: 19px; color: var(--new); }
.since { font-size: 13px; color: var(--soft); margin-top: 2px; padding-bottom: 10px; }
.newlist li { padding: 12px 0; border-top: 1px solid color-mix(in srgb, var(--new) 22%, transparent); }
.newlist a { display: block; font-size: 16px; font-weight: 600; line-height: 1.35; }
.newlist .rest { font-size: 13px; color: var(--soft); }

footer { margin-top: 32px; font-size: 13px; line-height: 1.6; color: var(--faint); }
footer p { margin-bottom: 8px; }
.toggle { display: flex; align-items: center; gap: 10px; min-height: 44px; margin-bottom: 12px; font-size: 15px; font-weight: 600; color: var(--ink); }
.toggle input { width: 20px; height: 20px; margin: 0; accent-color: var(--accent); }
@media (min-width: 600px) { h1 { font-size: 42px; } .lead h3 { font-size: 24px; } main { padding-top: 12px; } }
</style>
</head>
<body>
<main>
<header>
  <p class="date">__DATE__</p>
  <h1>UK Briefing</h1>
  <p class="updated">Updated <time id="built" datetime="__BUILT_ISO__">__BUILT_TIME__</time><span id="age"></span></p>
</header>

<nav class="tabs" aria-label="Sections">
  <a href="#new" id="tab-new" hidden>New</a><a href="#top">Top</a>__TABS__
</nav>

<section id="new" aria-labelledby="new-h" hidden>
  <h2 id="new-h">New since you last looked</h2>
  <p class="since" id="since"></p>
  <ul class="newlist" id="new-list"></ul>
</section>

<section id="top" aria-labelledby="top-h">
  <h2 id="top-h">Top stories</h2>
  <ol>
__TOP__
  </ol>
</section>

__SECTIONS__

<footer>
  <label class="toggle"><input type="checkbox" id="sport"> Show the sport section</label>
  <p>Stories are ranked by how many outlets are covering them and how prominently. Headlines and summaries belong to their publishers; every link opens the original article.</p>
  <p>Sources this update: __SOURCES__.</p>
  <p>Rebuilt automatically about every 30 minutes. What counts as new is remembered on this device only.</p>
</footer>
</main>
<script>
(function () {
  var root = document.documentElement;
  var MIN = 60000;

  function ago(then, now) {
    var mins = Math.round((now - then) / MIN);
    if (mins < 1) return "just now";
    if (mins < 60) return mins + " min ago";
    var hours = Math.round(mins / 60);
    if (hours < 24) return hours + (hours === 1 ? " hr ago" : " hrs ago");
    return "1 day ago";
  }
  var built = new Date(document.getElementById("built").dateTime);
  var loaded = Date.now();
  function paint() {
    var now = Date.now();
    document.querySelectorAll("time[data-rel]").forEach(function (el) {
      el.textContent = ago(new Date(el.dateTime), now);
    });
    var age = document.getElementById("age");
    age.textContent = " \u00b7 " + ago(built, now);
    age.className = (now - built) / MIN > 180 ? "stale" : "";
  }

  function load(key) { try { return localStorage.getItem(key); } catch (e) { return null; } }
  function save(key, value) { try { localStorage.setItem(key, value); } catch (e) {} }

  // ---- New since you last looked -------------------------------------
  // A "visit" lasts until the page has been left alone for half an hour.
  // A story is new if none of its articles had been shown before this visit
  // began, so it stays marked while you read and clears next time.
  var GAP = 30 * MIN, KEEP = 4 * 24 * 60 * MIN;
  var now = Date.now();
  var state = null;
  try { state = JSON.parse(load("ukb.state")); } catch (e) {}
  var first = !state || !state.seen;
  if (first) state = { seen: {}, active: 0, visit: 0, prev: 0 };
  if (now - state.active > GAP) { state.prev = state.active; state.visit = now; }

  var fresh = [];
  document.querySelectorAll("li.story").forEach(function (li) {
    var ids = li.getAttribute("data-ids").split(" ");
    var known = first || ids.some(function (id) {
      return state.seen[id] && state.seen[id] < state.visit;
    });
    ids.forEach(function (id) {
      if (!state.seen[id]) state.seen[id] = first ? now - 1 : now;
    });
    if (!known) fresh.push(li);
  });
  Object.keys(state.seen).forEach(function (id) {
    if (now - state.seen[id] > KEEP) delete state.seen[id];
  });
  function touch() { state.active = Date.now(); save("ukb.state", JSON.stringify(state)); }
  touch();

  function clock(ts) {
    var then = new Date(ts), today = new Date();
    var time = then.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
    var days = Math.round(
      (new Date(today.getFullYear(), today.getMonth(), today.getDate()) -
        new Date(then.getFullYear(), then.getMonth(), then.getDate())) / (24 * 60 * MIN));
    if (days === 0) return time;
    if (days === 1) return "yesterday at " + time;
    return then.toLocaleDateString("en-GB", { weekday: "long" }) + " at " + time;
  }

  fresh.forEach(function (li) {
    var badge = document.createElement("span");
    badge.className = "new";
    badge.textContent = "New";
    var meta = li.querySelector(".meta");
    meta.insertBefore(badge, meta.firstChild);
  });

  function showNew() {
    var box = document.getElementById("new");
    var tab = document.getElementById("tab-new");
    var list = document.getElementById("new-list");
    var since = document.getElementById("since");
    if (!state.prev) { box.hidden = true; tab.hidden = true; return; }
    var sportOn = root.classList.contains("sport");
    var shown = fresh.filter(function (li) {
      return sportOn || li.getAttribute("data-sec") !== "Sport";
    });
    list.textContent = "";
    shown.slice(0, 10).forEach(function (li) {
      var row = document.createElement("li");
      var link = li.querySelector(".hl").cloneNode(true);
      link.className = "";
      var meta = document.createElement("p");
      meta.className = "meta";
      var src = li.querySelector(".src").cloneNode(true);
      meta.appendChild(document.createTextNode(li.getAttribute("data-sec") + " \u00b7 "));
      meta.appendChild(src);
      meta.appendChild(document.createTextNode(" \u00b7 "));
      meta.appendChild(li.querySelector("time").cloneNode(true));
      row.appendChild(link);
      row.appendChild(meta);
      list.appendChild(row);
    });
    if (shown.length > 10) {
      var rest = document.createElement("li");
      rest.className = "rest";
      rest.textContent = "And " + (shown.length - 10) + " more below, each marked New.";
      list.appendChild(rest);
    }
    since.textContent = shown.length
      ? shown.length + (shown.length === 1 ? " story" : " stories") + " since " + clock(state.prev)
      : "Nothing new since " + clock(state.prev) + ".";
    box.hidden = false;
    tab.hidden = !shown.length;
    paint();
  }

  // ---- Sport on or off -----------------------------------------------
  var sport = document.getElementById("sport");
  sport.checked = root.classList.contains("sport");
  sport.addEventListener("change", function () {
    root.classList.toggle("sport", sport.checked);
    save("ukb.sport", sport.checked ? "1" : "0");
    showNew();
    if (sport.checked) {
      var section = document.getElementById("sec-sport");
      if (section) section.scrollIntoView();
    }
  });

  showNew();
  paint();
  setInterval(function () {
    paint();
    if (!document.hidden) touch();
  }, MIN);
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { touch(); return; }
    // Reopening the page from the home screen should show fresh news.
    if (Date.now() - loaded > 15 * MIN) location.reload();
  });
})();
</script>
</body>
</html>
"""


def render(stories, live, now):
    local = now.astimezone(LONDON)
    top = [story for story in stories if story["section"] != "Sport"][:TOP_STORIES]
    in_top = set(id(story) for story in top)

    blocks, tabs = [], []
    for section in SECTIONS:
        # Stories only one outlet is running are capped per outlet, so a feed
        # that publishes a lot cannot fill a section on its own.
        picked, singles = [], Counter()
        for story in stories:
            if story["section"] != section or id(story) in in_top:
                continue
            outlet = story["lead"]["outlet"]
            if story["outlets"] == 1:
                if singles[outlet] >= MAX_SINGLES:
                    continue
                singles[outlet] += 1
            picked.append(story)
            if len(picked) == PER_SECTION:
                break
        if not picked:
            continue
        blocks.append(render_section(section, picked))
        tabs.append(
            '<a href="#%s"%s>%s</a>'
            % (anchor(section), ' class="sport-only"' if section == "Sport" else "", esc(section))
        )

    page = PAGE
    replacements = {
        "__DATE__": esc("%s %d %s" % (local.strftime("%A"), local.day, local.strftime("%B %Y"))),
        "__BUILT_ISO__": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "__BUILT_TIME__": local.strftime("%H:%M"),
        "__TABS__": "".join(tabs),
        "__TOP__": "\n".join(render_lead(n, s) for n, s in enumerate(top, 1)),
        "__SECTIONS__": "\n\n".join(blocks),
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
    for story in stories[:12]:
        print(
            "  %5.1f  %d outlets  %-8s %s"
            % (story["score"], story["outlets"], story["section"], story["lead"]["title"][:70])
        )

    out = Path(__file__).resolve().parent / "site"
    out.mkdir(exist_ok=True)
    (out / "index.html").write_text(render(stories, live, now), encoding="utf-8")
    print("Wrote %s" % (out / "index.html"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
