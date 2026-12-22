#!/usr/bin/env python3
"""Fetch the feeds in sources.json and write tonight's bedtime reading page.

Writes:
  site/index.html                 tonight's edition
  site/archive/YYYY-MM-DD.html    a copy for "Previous nights"
  data/history.json               what has been shown, so tomorrow's page leads with new stories

Standard library only, so it runs anywhere Python 3.9+ is installed (including GitHub Actions).
"""

import html
import json
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

ROOT = Path(__file__).parent
SITE = ROOT / "site"
SEARCH = SITE / "search.json"   # every story of the last couple of months, for the page's Search panel
ARCHIVE = SITE / "archive"
HISTORY = ROOT / "data" / "history.json"
HEALTH = ROOT / "data" / "feed_health.json"
STALE_DAYS = 60   # a source with nothing new for this long is reported (Undark and a blogger on holiday both go quiet for ~5 weeks)
PROBLEMS = ROOT / "data" / "source_problems.md"
TEMPLATE = ROOT / "template.html"
STATIC = ROOT / "static"

UA = "Mozilla/5.0 (compatible; BedtimeReads/1.0; personal reading page)"
MAX_PER_SOURCE = 2          # keeps each section varied
WORDS_PER_MINUTE = 230
SKIP_LINK_PATTERNS = ("/live/", "/video", "/videos/", "/av/", "/podcast")
# Adverts, webinars and newsletter round-ups that some feeds mix in with real articles.
SKIP_CATEGORY = re.compile(r"sponsor|partner|advertis|promoted|webinar|whitepaper|the download", re.I)
# Listicles, galleries and quizzes: fine elsewhere, out of place on this page.
SKIP_TITLE = re.compile(
    r"^(these |the )?\d+\s+(\w+\s+){0,2}(photos|pictures|images|things|ways|reasons|facts|places)\b"
    r"|\bphotos of\b|\bin pictures\b|\bquiz\b|\bcrossword\b|\bpuzzle\b",
    re.I,
)
# Not articles: blog housekeeping, journal notices, link round-ups, lecture/podcast posts.
SKIP_NOTICE = re.compile(
    r"^(time off|on vacation|vacation|out of (the )?office|programming note|housekeeping|blog note|site news|"
    r"a? ?note to readers|open thread|posting (note|schedule)|schedule change|back soon|holiday break|"
    r"announcement|((author|publisher|editorial)s?['’]?s? )?(correction|corrigendum|erratum|addendum|retraction( note)?|expression of concern)|"
    r"errors? in (the )?\w+|incorrect \w+|missing (\w+ ){1,3}in\b|withdrawn?|matters arising|"
    r"weekend reads|this (week|fortnight|month) in\b|lecture \d+|podcast|episode \d+|webinar)\b",
    re.I,
)
# Letters pages: a reply to someone else's letter means nothing without the letter.
SKIP_LETTER = re.compile(r"\bauthors?['’]?s? (reply|response)\s*$|^reply to\b|\|\s*(brief )?letters?\s*$", re.I)
SKIP_NOTICE_TEXT = re.compile(
    r"posting will resume|i'?ll be (away|off|taking)|taking (the rest of )?(this|next) week off|"
    r"(be )?back (on|next) (monday|tuesday|wednesday|thursday|friday|week)|i'?m on vacation|out of the office",
    re.I,
)
MIN_WORDS = 150  # anything shorter isn't worth a bedtime read

# Subjects a feed can be held to with "title_topic" in sources.json. "wildlife" = living things and wild places,
# which keeps weather, energy and politics from general environment feeds out of the Nature section.
TOPICS = {"wildlife": r"""(?x)\b(
    animals?|wildlife|species|creatures?|mammals?|birds?|birdsong|songbirds?|seabirds?|raptors?|fish(es)?|sharks?|rays?|whales?|dolphins?|orcas?|
    seals?|sea\ lions?|otters?|octopus(es)?|squids?|jellyfish|corals?|reefs?|insects?|bees?|bumblebees?|wasps?|ants?|butterfl(y|ies)|moths?|
    beetles?|fl(y|ies)|flycatchers?|mosquito(es)?|spiders?|snails?|worms?|sandworms?|frogs?|toads?|newts?|salamanders?|amphibians?|reptiles?|
    snakes?|lizards?|geckos?|turtles?|tortoises?|crocodiles?|dinosaurs?|fossils?|mammoths?|bears?|wol(f|ves)|fox(es)?|lions?|tigers?|leopards?|
    jaguars?|cougars?|cats?|dogs?|elephants?|rhinos?|giraffes?|hippos?|apes?|gorillas?|chimps?|chimpanzees?|bonobos?|orangutans?|monkeys?|
    lemurs?|bats?|rats?|mouse|mice|shrews?|squirrels?|beavers?|hedgehogs?|badgers?|rabbits?|hares?|deer|reindeer|elk|moose|bison|horses?|
    kangaroos?|wallab(y|ies)|koalas?|pangolins?|penguins?|owls?|eagles?|hawks?|falcons?|vultures?|parrots?|macaws?|crows?|ravens?|jackdaws?|
    robins?|puffins?|pigeons?|ducks?|geese|swans?|flamingos?|cranes?|storks?|hummingbirds?|salmon|eels?|trout|tuna|oysters?|crabs?|lobsters?|
    (?<!power\ )(?<!treatment\ )(?<!chemical\ )plants?|carnivorous|trees?|forests?|woodlands?|rainforests?|mangroves?|flowers?|orchids?|seeds?|moss(es)?|fung(i|us)|mushrooms?|kelp|seagrass|
    grasslands?|savannas?|wetlands?|peatlands?|biodiversity|ecosystems?|habitats?|rewilding|nature\ reserves?|extinct(ion)?|endangered|
    migration|predators?|prey|pollinators?|poach(ing|ers?)|jurassic|cretaceous
    )\b"""}

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "media": "http://search.yahoo.com/mrss/",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "dc": "http://purl.org/dc/elements/1.1/",
    "rss1": "http://purl.org/rss/1.0/",
}


# ---------- fetching & parsing ----------

BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/18.0 Safari/605.1.15")


def fetch(url, timeout=20):
    """Fetch a URL. Some hosts (Substack, for one) refuse unfamiliar clients from data centres,
    so a refusal is retried once with an ordinary browser identity."""
    for ua in (UA, BROWSER_UA):
        req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*",
                                                   "Cache-Control": "no-cache", "Pragma": "no-cache"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in (401, 403) or ua == BROWSER_UA:
                raise


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.img = [], None

    def handle_starttag(self, tag, attrs):
        if tag == "br":
            self.parts.append(" ")
        if tag == "img" and not self.img:
            self.img = dict(attrs).get("src")

    def handle_endtag(self, tag):
        if tag in ("p", "div", "li", "h1", "h2", "h3", "h4", "blockquote"):
            self.parts.append(" ")  # keep paragraphs from running together

    def handle_data(self, data):
        self.parts.append(data)


def strip_html(s):
    p = _Text()
    p.feed(s or "")
    p.close()  # without this, text ending in something like "R&D" or "AT&T" is held back and lost
    text = re.sub(r"\s+", " ", html.unescape("".join(p.parts))).strip()
    return text, p.img


def shorten(text, limit=260):
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:–- ")
    return cut + "…"


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def clean_link(url):
    # Drop tracking parameters (utm_*), keep anything else.
    parts = urllib.parse.urlsplit(url.strip())
    q = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query) if not k.startswith("utm_")]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(q)))


def link_key(url):
    return url.split("?")[0].split("#")[0].rstrip("/").lower()


def first_image(el):
    # Feeds often list several sizes; take the widest so thumbnails stay sharp on the iPad's retina screen.
    best, best_w = None, -1
    for path in ("media:thumbnail", "media:content", "media:group/media:content"):
        for m in el.findall(path, NS):
            url = m.get("url")
            if url and (m.get("medium") in (None, "image") or re.search(r"\.(jpe?g|png|webp)", url, re.I)):
                w = int(m.get("width") or 0)
                if w > best_w:
                    best, best_w = url, w
    if not best:
        for enc in el.findall("enclosure"):
            if (enc.get("type") or "").startswith("image"):
                best = enc.get("url")
                break
    if best and "b-cdn.net/csz/news/tmb/" in best:  # Phys.org: swap 90px thumbnail for the 800px version
        best = best.replace("/tmb/", "/800a/")
    if best and "ichef.bbci.co.uk/ace/standard/240/" in best:  # BBC: 240px -> 976px
        best = best.replace("/240/", "/976/")
    return best


BAD_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
BARE_AMPERSAND = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")


def parse_xml(raw):
    """Read a feed. Publishers sometimes ship slightly broken XML (a stray control character or an
    unescaped &); that once took Physics World out for six nights, so retry once with those repaired."""
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        text = raw.decode("utf-8", "replace").lstrip("\ufeff \t\r\n")
        text = BARE_AMPERSAND.sub("&amp;", BAD_XML_CHARS.sub("", text))
        text = re.sub(r"^<\?xml[^>]*encoding=[^>]*\?>", "<?xml version='1.0'?>", text)  # already decoded
        return ET.fromstring(text)  # still broken: let the error through


def filename_date(el, link=""):
    """For feeds whose date field is broken: the date inside an image file name (".../_20261113_x.jpg").
    Only accepted if it is a recent, plausible date."""
    blob = " ".join([link] + [v for e in el.iter() for v in e.attrib.values()])
    m = re.search(r"[_/-](20\d\d)(\d\d)(\d\d)[_-]", blob)
    if not m:
        return None
    try:
        when = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, tzinfo=timezone.utc)
    except ValueError:
        return None
    now = datetime.now(timezone.utc)
    return when if now - timedelta(days=60) <= when <= now + timedelta(days=1) else None


def parse_feed(raw, feed):
    root = parse_xml(raw)
    items = []
    entries = (root.findall("./channel/item") or root.findall("atom:entry", NS)
               or root.findall("rss1:item", NS))
    for el in entries:
        if el.tag.startswith("{%s}" % NS["rss1"]):  # RSS 1.0 / RDF (Nature, APS, NEJM)
            title = el.findtext("rss1:title", "", NS)
            link = el.findtext("rss1:link", "", NS)
            body = el.findtext("rss1:description", "", NS) or el.findtext("content:encoded", "", NS)
            date_s = el.findtext("dc:date", "", NS) or el.findtext("rss1:pubDate", "", NS)
        elif el.tag.endswith("entry"):  # Atom
            title = el.findtext("atom:title", "", NS)
            link_el = el.find("atom:link[@rel='alternate']", NS)
            if link_el is None:
                link_el = el.find("atom:link", NS)
            link = link_el.get("href") if link_el is not None else ""
            body = el.findtext("atom:summary", "", NS) or el.findtext("atom:content", "", NS)
            date_s = el.findtext("atom:published", "", NS) or el.findtext("atom:updated", "", NS)
        else:  # RSS 2.0
            title = el.findtext("title", "")
            link = el.findtext("link", "") or el.findtext("guid", "")
            body = el.findtext("description", "") or el.findtext("content:encoded", "", NS)
            date_s = el.findtext("pubDate", "") or el.findtext("dc:date", "", NS)
        summary, body_img = strip_html(body)
        full_text = el.findtext("content:encoded", "", NS) or el.findtext("atom:content", "", NS)
        # Journal feeds lead with citation boilerplate ("Nature Medicine, Published online: ...; doi:...").
        summary = re.sub(r"^[^;]{0,80}Published online:[^;]*;\s*doi:\S+\s*", "", summary)
        # Some feeds (The Guardian) give the standfirst and then the opening paragraph, which repeats it.
        opening = " ".join(summary.split()[:5])
        if len(opening) > 20 and summary.find(opening, len(opening)) > 0:
            summary = summary[:summary.find(opening, len(opening))].strip()
        # WordPress footer: "The post <title> appeared first on <site>."
        summary = re.sub(r"\s*The post .{0,300}? appeared first on .{0,80}$", "", summary)
        if re.match(r"^New England Journal of Medicine[^.]*\.[^.]*\.?$", summary):
            summary = ""
        title, _ = strip_html(title)
        if re.match(r"\[(correspondence|corrigendum|erratum|retraction)", title, re.I):
            continue  # The Lancet labels its item types; letters to the editor aren't articles
        title = re.sub(r"^\[[^\]]{1,30}\]\s*", "", title)  # "[Comment] ..." -> "..." (The Lancet)
        if not title or not link or SKIP_TITLE.search(title) or SKIP_NOTICE.search(title) \
                or SKIP_LETTER.search(title):
            continue
        if feed.get("title_topic") and not re.search(TOPICS[feed["title_topic"]], title, re.I):
            continue  # a general feed in a section about one subject: the headline has to be about it
        if feed.get("journal") and feed["name"].lower() in title.lower():
            continue  # a journal's editorial about itself
        if SKIP_NOTICE_TEXT.search(summary[:400]):
            continue
        # Feeds that carry the whole article: a very short post is a note, a video or a link, not a read.
        if feed.get("full_text") and len(strip_html(full_text or body)[0].split()) < MIN_WORDS:
            continue
        categories = [c.text or c.get("term", "") for c in el.findall("category") + el.findall("atom:category", NS)]
        if any(SKIP_CATEGORY.search(c) for c in categories):
            continue
        link = clean_link(link)
        if any(p in link for p in SKIP_LINK_PATTERNS):
            continue
        if feed.get("link_contains") and not any(p in link for p in feed["link_contains"]):
            continue  # a mixed feed where only some sections are wanted
        items.append({
            "title": title,
            "words": title_words(title),
            "link": link,
            "key": link_key(link),
            "summary": shorten(summary),
            "image": first_image(el) or body_img,
            "date": parse_date(date_s) or (filename_date(el, link) if feed.get("date_from_filename") else None),
            "source": feed["name"],
            "badge": feed.get("badge") or ("Subscriber" if feed.get("subscriber") else ""),
            "image_pattern": feed.get("image_pattern"),    # where this site's article pictures live
            "low_priority": bool(feed.get("low_priority")),
            "featured": bool(feed.get("featured")),        # tried first in its section
            "max_age": feed.get("max_age_days"),           # per-feed override of the section's limit
            "subscriber": bool(feed.get("subscriber")),
            "journal": bool(feed.get("journal")),
            "pubmed_journal": feed.get("pubmed_journal"),          # find the paper in PubMed by title
            "prefer_conclusions": bool(feed.get("prefer_conclusions")),  # feed summaries are one-liners
            "page": None,
            "lead_ok": feed.get("lead_ok", True),
            "minutes": None,
        })
    return items


def load(feed):
    err = None
    for _ in range(2):  # news sites sometimes hiccup; one retry is enough
        raw = b""
        try:
            raw = fetch(feed["url"])
            return feed, parse_feed(raw, feed), None
        except Exception as e:  # one broken feed should never break the page
            err = f"{type(e).__name__}: {e}"
            if raw:
                err += f" | got: {raw[:120]!r}"
            time.sleep(3)
    return feed, [], err


# ---------- choosing tonight's stories ----------

STOPWORDS = set("""a an and are as at be been but by can could did do does for from had has have he her his how i if
in into is it its may more most new not of on or our out over says say she so than that the their them they this
to up was we were what when where which who why will with would you your after about just now could first one two
year years study research scientists finds find found show shows reveal reveals
randomized randomised controlled placebo trial trials systematic review meta analysis network cohort phase
patients adults children effect effects efficacy safety intervention interventions treatment non pharmacological
association associated risk among versus using based long term condition conditions people health care
clinical disease outcomes""".split())


def title_words(t):
    """The meaningful words of a headline, lightly normalised (plurals folded), for spotting the same story."""
    words = set()
    for w in re.findall(r"[a-z0-9]+", t.lower().replace("’", "'")):
        if len(w) < 3 or w in STOPWORDS:
            continue
        words.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return words


def same_story(a, b):
    """Two headlines about the same news: share 3+ meaningful words covering most of the shorter one."""
    shared = len(a & b)
    return shared >= 3 and shared / max(1, min(len(a), len(b))) >= 0.6


class Seen:
    """Stories already on tonight's page, matched by link or by a near-identical headline."""
    def __init__(self):
        self.keys, self.titles = set(), []

    def has(self, item):
        return item["key"] in self.keys or any(same_story(item["words"], t) for t in self.titles)

    def add(self, item):
        self.keys.add(item["key"])
        self.titles.append(item["words"])


def pick(items, count, max_age_days, seen, shown_before, now, shown_today=frozenset(), rested=frozenset()):
    """Choose a section's candidates: new to the reader first, varied across sources, nothing already on the page."""
    dated = [i for i in items if i["date"]]
    age = lambda i: now - i["date"]
    is_new = lambda i: i["key"] not in shown_before
    limit = lambda i, k=1: timedelta(days=(i["max_age"] or max_age_days) * k)
    tiers = [
        # A second build on the same evening keeps what the first one chose.
        [i for i in dated if i["key"] in shown_today],
        [i for i in dated if is_new(i) and age(i) <= limit(i)],
        # A quiet day: reach further back for something not seen before repeating anything.
        [i for i in dated if is_new(i) and age(i) <= limit(i, 3)],
        # Repeats: first those not on the page for a while, so the same ones don't come back two nights running.
        [i for i in dated if i["key"] in rested and age(i) <= limit(i, 3)],
        [i for i in dated if age(i) <= limit(i)],
        dated,
    ]

    chosen, per_source, local = [], {}, Seen()

    def take(i, cap=True):
        if seen.has(i) or local.has(i) or (cap and per_source.get(i["source"], 0) >= MAX_PER_SOURCE):
            return False
        local.add(i)
        per_source[i["source"]] = per_source.get(i["source"], 0) + 1
        chosen.append(i)
        return True

    for n, tier in enumerate(tiers):
        by_source = {}
        for i in sorted(tier, key=lambda x: x["date"], reverse=True):
            by_source.setdefault(i["source"], []).append(i)
        # Proper reporting before press-release sites; within that, the freshest source first.
        order = sorted(by_source, key=lambda s: (not by_source[s][0]["featured"], by_source[s][0]["low_priority"],
                                                 -by_source[s][0]["date"].timestamp()))
        progress = True
        while len(chosen) < count and progress:
            progress = False
            for src in order:
                queue = by_source[src]
                while queue and len(chosen) < count:
                    if take(queue.pop(0), cap=(n < len(tiers) - 1)):
                        progress = True
                        break

    return chosen


def page_words(page):
    """Article length: the publisher's stated word count, else the <article> body, else the whole page.
    Returns (words, reliable) — only the first two are trustworthy enough to call something too short."""
    def count(fragment):
        n = 0
        for p in re.findall(r"<p[^>]*>(.*?)</p>", fragment, re.S | re.I):
            w = len(re.sub(r"<[^>]+>", " ", p).split())
            if w >= 8:  # skip captions, bylines and buttons
                n += w
        return n

    stated = re.search(r'"wordCount"\s*:\s*"?(\d+)', page)
    if stated and int(stated.group(1)) > 0:
        return int(stated.group(1)), True
    words = max((count(a) for a in re.findall(r"<article\b.*?</article>", page, re.S | re.I)), default=0)
    if words >= MIN_WORDS:
        return words, True
    return count(page), False


def is_paywalled(item):
    """Open the article; publishers mark locked pages with isAccessibleForFree: false."""
    if item["subscriber"]:  # a reader's own subscription (New Scientist) is allowed through
        return False
    try:
        item["page"] = fetch(item["link"], timeout=15).decode("utf-8", "replace")
    except Exception:
        return False  # can't tell (some free sites block automated visits); keep it
    return bool(re.search(r'"isAccessibleForFree"\s*:\s*"?false', item["page"], re.I))


def is_thin(item):
    """Too short to be a real read (a notice, a photo caption, a one-paragraph brief)."""
    if not item["page"]:
        return False
    words, reliable = page_words(item["page"])
    return reliable and words < MIN_WORDS


# A site-wide default picture (logo, share card, placeholder) is not a picture of the story.
IMG_GENERIC = re.compile(r"(^|[-_/.])(logo|default|placeholder|fallback|favicon|sprite|avatar|share|social|"
                         r"opengraph|og-image|site-image|brand)([-_/.]|$)", re.I)
MIN_IMAGE_WIDTH = 400
_home_image_cache = {}


def meta_image(page, base_url):
    """The article's own preview picture (og:image / twitter:image) and its declared width, if any."""
    found, width = {}, None
    for tag in re.findall(r"<meta\b[^>]*>", page[:200000], re.I):
        attrs = {k.lower(): v for k, v in re.findall(r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"):
            found.setdefault("url", attrs.get("content"))
        elif key == "og:image:width":
            try:
                width = int(attrs.get("content", ""))
            except ValueError:
                pass
    if not found.get("url"):
        return None, None
    return urllib.parse.urljoin(base_url, html.unescape(found["url"].strip())), width


def home_image(url):
    """The picture a site's own front page uses to represent itself (so we can recognise and skip it)."""
    parts = urllib.parse.urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}/"
    if origin not in _home_image_cache:
        try:
            _home_image_cache[origin] = meta_image(fetch(origin, timeout=15).decode("utf-8", "replace"), origin)[0]
        except Exception:
            _home_image_cache[origin] = None
    return _home_image_cache[origin]


def image_loads(url):
    """True if the picture really downloads and is an image."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*", "Range": "bytes=0-1023"})
        with urllib.request.urlopen(req, timeout=15) as r:
            r.read(1024)
            return r.status in (200, 206) and (r.headers.get("Content-Type") or "").startswith("image")
    except Exception:
        return False


def add_preview_images(stories):
    """Give picture-less stories their article's own preview picture. Skipped for journals, whose
    preview pictures tend to be figures or journal covers rather than anything about the paper."""
    need = [i for i in stories if not i["image"] and i["page"] and not i["journal"] and not i["subscriber"]]
    candidates = {}
    for i in need:
        url, width = meta_image(i["page"], i["link"])
        if not url and i.get("image_pattern"):  # no preview tag: use the site's own picture host
            m = re.search(i["image_pattern"], i["page"])
            url, width = (urllib.parse.urljoin(i["link"], html.unescape(m.group(0))), None) if m else (None, None)
        if url and not IMG_GENERIC.search(urllib.parse.urlsplit(url).path) and (width is None or width >= MIN_IMAGE_WIDTH):
            candidates[i["key"]] = url
    # The same picture on more than one story from a source is that source's default, not the story's.
    uses = {}
    for i in stories:
        u = i["image"] or candidates.get(i["key"])
        if u:
            uses.setdefault((i["source"], u), []).append(i["key"])
    added = []
    for i in need:
        url = candidates.get(i["key"])
        if not url or len(uses.get((i["source"], url), [])) > 1 or url == home_image(i["link"]) or not image_loads(url):
            continue
        i["image"], i["image_from_page"] = url, True
        added.append(i)
    return added


def finish(candidates, count):
    """Drop anything behind a sign-up wall or too slight to read; keep the best `count`, newest first, a photo on top."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        locked = list(pool.map(is_paywalled, candidates))
    thin = [is_thin(i) for i in candidates]
    chosen = [i for i, lock, t in zip(candidates, locked, thin) if not lock and not t][:count]
    for i in add_preview_images(chosen):
        print(f"  picture taken from the article page: {i['source']}: {i['title'][:50]} -> {i['image']}")
    chosen.sort(key=lambda x: x["date"], reverse=True)
    # Lead with a real photo: prefer sources whose pictures aren't charts or figures.
    leads = [i for i in chosen if i["image"] and i["lead_ok"] and not i["low_priority"]] or \
            [i for i in chosen if i["image"]]
    if leads:
        chosen.remove(leads[0])
        chosen.insert(0, leads[0])
    return chosen, sum(locked), sum(1 for l, t in zip(locked, thin) if t and not l)


# ---------- extra detail for the chosen stories ----------

def reading_minutes(item):
    """Estimate reading time from the article. Subscriber-only sources are skipped."""
    if item["subscriber"]:
        return
    page = item["page"]
    if page is None:
        try:
            page = fetch(item["link"], timeout=15).decode("utf-8", "replace")
        except Exception:
            return
    words, _ = page_words(page)
    if MIN_WORDS <= words <= 15000:
        item["minutes"] = max(1, round(words / WORDS_PER_MINUTE))


def pubmed_summary(item):
    """Journal feeds often give no summary, or a one-liner. Use the abstract's conclusion from PubMed.

    Finds the paper by DOI when the link has one, otherwise by title within the journal. Several results
    can match a short title (the study and an editorial about it), so the one with a matching title and
    an abstract wins."""
    m = re.search(r"10\.\d{4,9}/[^\s?#&]+", urllib.parse.unquote(item["link"]))
    if m:
        term = m.group(0).rstrip(".") + "[doi]"
    elif item.get("pubmed_journal"):
        words = " ".join(f"{w}[ti]" for w in re.findall(r"[A-Za-z0-9]{3,}", item["title"]) if w.lower() not in STOPWORDS)
        term = f'{words} AND "{item["pubmed_journal"]}"[ta]'
    else:
        return
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"
    try:
        q = urllib.parse.quote(term)
        ids = json.loads(fetch(f"{base}esearch.fcgi?db=pubmed&retmode=json&retmax=5&term={q}"))["esearchresult"]["idlist"]
        if not ids:
            return
        time.sleep(0.4)  # PubMed asks for at most 3 requests a second
        xml = fetch(f"{base}efetch.fcgi?db=pubmed&rettype=abstract&retmode=xml&id={','.join(ids)}").decode("utf-8", "replace")
    except Exception:
        return
    want = norm_words = re.sub(r"[^a-z0-9]+", " ", item["title"].lower()).strip()
    best = None
    for art in re.findall(r"<PubmedArticle>.*?</PubmedArticle>", xml, re.S):
        title = strip_html(re.search(r"<ArticleTitle>(.*?)</ArticleTitle>", art, re.S).group(1) if "<ArticleTitle>" in art else "")[0]
        parts = re.findall(r'<AbstractText(?:[^>]*Label="([^"]*)")?[^>]*>(.*?)</AbstractText>', art, re.S)
        if not parts:
            continue
        starts = re.sub(r"[^a-z0-9]+", " ", title.lower()).strip().startswith(want)
        if best is None or (starts and not best[0]):
            best = (starts, parts)
    if not best:
        return
    parts = best[1]
    conclusions = [t for label, t in parts if label.upper().startswith("CONCLUSION")]
    text = strip_html(conclusions[0] if conclusions else parts[0][1])[0]
    item["summary"] = shorten(("Conclusions: " if conclusions else "") + text, 320)


def enrich(stories):
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(reading_minutes, stories))
    for i in stories:
        if i["journal"] and (not i["summary"] or i["prefer_conclusions"]):
            pubmed_summary(i)
            time.sleep(0.4)


# ---------- rendering ----------

def esc(s):
    return html.escape(s or "", quote=True)


def slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def nasa_sized(url, width=1600):
    # nasa.gov serves resized copies on request, ~150 KB instead of several MB.
    if url and "nasa.gov/wp-content/uploads" in url and "?" not in url:
        return f"{url}?w={width}"
    return url


def long_date(d):
    return f"{d:%A} {d.day} {d:%B}"


def render_story(i, kind="", label=""):
    img = ""
    if i["image"]:
        img = f'<div class="thumb"><img src="{esc(i["image"])}" alt="" loading="lazy" decoding="async"></div>'
    badge = f'<span class="badge">{esc(i["badge"])}</span>' if i["badge"] else ""
    minutes = f'<span class="mins">{i["minutes"]} min read</span>' if i["minutes"] else ""
    iso = i["date"].isoformat() if i["date"] else ""
    eyebrow = f'<div class="pick-label">{esc(label)}</div>' if label else ""
    return f"""
      <article class="story{' ' + kind if kind else ''}{'' if i['image'] else ' no-image'}" data-k="{esc(i["key"])}">
        {img}
        <div class="text">
          {eyebrow}
          <div class="meta"><span class="source">{esc(i["source"])}</span>{badge}<time datetime="{iso}"></time>{minutes}</div>
          <h3><a href="{esc(i["link"])}" target="_blank" rel="noopener">{esc(i["title"])}</a></h3>
          {f'<p>{esc(i["summary"])}</p>' if i["summary"] else ''}
          <div class="story-actions">
            <button class="save" type="button" aria-pressed="false">Save for later</button>
            <button class="share" type="button">Share</button>
          </div>
        </div>
      </article>"""


def section_head(name, sid):
    """Section title with a Hide button (sections can be hidden and reordered on the device)."""
    return (f'<div class="section-head"><h2 class="section-title">{esc(name)}</h2>'
            f'<button class="hide-sec" type="button" data-sec="{sid}" aria-label="Hide {esc(name)}">Hide</button></div>')


def moon_svg(lit, waxing):
    """The moon as it looks tonight: a dark disc with the lit part drawn on top (northern-hemisphere view)."""
    r = 30
    rx = r * abs(2 * lit - 1)
    sweep = 1 if lit > 0.5 else 0  # gibbous adds the far lobe; crescent carves it away
    path = f"M0,{-r} A{r},{r} 0 0 1 0,{r} A{rx:.2f},{r} 0 0 {sweep} 0,{-r} Z"
    flip = "" if waxing else ' transform="scale(-1,1)"'
    return (f'<svg class="moon" viewBox="-34 -34 68 68" role="img" aria-label="{round(lit * 100)}% of the moon lit">'
            f'<circle r="{r}" class="moon-dark"/><path d="{path}" class="moon-lit"{flip}/></svg>')


def render_sky(sky, place):
    if not sky:
        return ""
    m = sky["moon"]
    moon_bits = [f"{round(m['lit'] * 100)}% lit"] + [f"{verb} {t}" for verb, t in m["events"]]
    if m["up_at_9"]:
        moon_bits.append(f"in the {m['dir_at_9']} at 21:00")
    blocks = []
    w = sky.get("weather")
    if w:
        chips = "".join(
            f'<span class="cloud-chip" style="--c:{x["cloud"]}"><b>{x["hour"]}:00</b>{x["cloud"]}%<span> cloud</span></span>'
            for x in w["hours"])
        notes = f'<span>{esc("; ".join(w["notes"]).capitalize())}.</span>' if w["notes"] else ""
        blocks.append(f"""
        <div class="sky-weather rating-{w['rating']}">
          <div class="sky-label">Stargazing outlook</div>
          <strong>{esc(w['verdict'])}</strong>{notes}
          <div class="cloud-row" aria-label="Cloud cover by hour">{chips}</div>
        </div>""")
    blocks.append(f"""
        <div class="sky-moon">{moon_svg(m['lit'], m['waxing'])}
          <div><div class="sky-label">Moon</div><strong>{esc(m['phase'])}</strong><span>{esc(' · '.join(moon_bits))}</span></div>
        </div>""")
    small = []
    sun = []
    if sky["sunset"]:
        sun.append(f"Sunset {sky['sunset']}")
    if sky["dark"]:
        sun.append(f"fully dark from {sky['dark']}")
    if sun:
        small.append(f'<div class="sky-item"><div class="sky-label">Sun</div><p>{esc(" · ".join(sun))}</p></div>')
    if sky["planets"]:
        items = "".join(
            f"<li><strong>{esc(p['name'])}</strong> {esc(p['brightness'])}{', ' if p['brightness'] else ''}"
            f"in the {esc(p['dir'])}, {esc(p['height'])} ({p['alt']}°) at {p['time']}</li>" for p in sky["planets"])
        small.append(f'<div class="sky-item"><div class="sky-label">Planets to see</div><ul>{items}</ul></div>')
    else:
        small.append('<div class="sky-item"><div class="sky-label">Planets to see</div><p>No bright planets up this evening.</p></div>')
    if sky["iss"] is not None:
        if sky["iss"]:
            items = "".join(
                f"<li><strong>{p['time']}</strong> appears in the {esc(p['from'])}, climbs to {p['top_alt']}° in the "
                f"{esc(p['top_dir'])}, fades in the {esc(p['to'])} · {p['minutes']} min</li>" for p in sky["iss"])
            iss = f"<ul>{items}</ul><p class=\"sky-note\">Looks like a bright, steady star moving quickly, with no blinking lights.</p>"
        elif sky.get("iss_next"):
            p = sky["iss_next"][0]
            iss = (f"<p>No visible passes tonight. Next: <strong>{esc(p['day'])}, {p['time']}</strong>, "
                   f"climbing to {p['top_alt']}° in the {esc(p['top_dir'])}.</p>")
        elif sky.get("iss_morning"):
            p = sky["iss_morning"]
            iss = (f"<p>No evening passes this week; at the moment it's only visible before dawn "
                   f"(next: {esc(p['day'])}, {p['time']}).</p>")
        else:
            iss = "<p>No visible passes this week.</p>"
        small.append(f'<div class="sky-item"><div class="sky-label">Space station</div>{iss}</div>')
    if sky["showers"]:
        items = "".join(f"<li><strong>{esc(x['name'])}</strong> {esc(x['when'])}: {esc(x['note'])}.</li>"
                        for x in sky["showers"])
        small.append(f'<div class="sky-item"><div class="sky-label">Meteors</div><ul>{items}</ul></div>')
    blocks.append(f'<div class="sky-items">{"".join(small)}</div>')
    if sky.get("coming"):
        items = "".join(f"<li><strong>{esc(c['when'])}</strong> {esc(c['text'])}</li>" for c in sky["coming"])
        blocks.append(f'<div class="sky-item sky-coming"><div class="sky-label">Coming up</div><ul>{items}</ul></div>')
    name = f"Tonight’s sky over {place}"
    return f"""
    <section class="section sky" id="tonights-sky" data-sec="tonights-sky" data-name="{esc(name)}">
      {section_head(name, "tonights-sky")}
      <div class="sky-grid">{''.join(blocks)}
      </div>
      <p class="sky-foot">Times are local to {esc(place)}. Away from city lights you’ll see much more.</p>
    </section>"""


def render_nights(edition, editions, latest, is_archive):
    """The "Previous nights" buttons: Tonight plus every kept night, the one being viewed highlighted.
    The page refreshes this row from archive/editions.json, so older editions also link to newer ones."""
    tonight_href = "../" if is_archive else "./"
    to_archive = "" if is_archive else "archive/"
    links = []
    viewing_latest = edition == latest and not is_archive
    links.append('<span class="current" aria-current="page">Tonight</span>' if viewing_latest
                 else f'<a href="{tonight_href}">Tonight</a>')
    for d in editions:
        if d == latest:
            continue  # that's Tonight
        label = f"{d:%a} {d.day} {d:%b}"
        if d == edition and is_archive:
            links.append(f'<span class="current" aria-current="page">{label}</span>')
        else:
            links.append(f'<a href="{to_archive}{d.isoformat()}.html">{label}</a>')
    if len(links) < 2:
        return ""
    return ('<nav class="previous" id="nights" aria-label="Previous nights"><span class="nights-label">Previous nights</span>'
            + "".join(links) + "</nav>")


def render(cfg, edition, built, potd, picks, sections, editions, base, is_archive, sky=None):
    place = (cfg.get("location") or {}).get("name", "")
    nav_items = []
    if sky:
        nav_items.append(("tonights-sky", "Tonight’s sky"))
    if picks:
        nav_items.append(("tonights-picks", "Tonight’s picks"))
    nav_items += [(slug(s["name"]), s["name"]) for s, stories in sections if stories]
    nav = "".join(f'<a href="#{sid}" data-sec="{sid}">{esc(name)}</a>' for sid, name in nav_items)

    hero = ""
    if potd:
        hero = f"""
    <section class="potd">
      <a href="{esc(potd["link"])}" target="_blank" rel="noopener">
        <img src="{esc(nasa_sized(potd["image"]))}" alt="{esc(potd["title"])}" decoding="async">
      </a>
      <div class="potd-text">
        <div class="eyebrow">Tonight’s picture · NASA Image of the Day</div>
        <h2>{esc(potd["title"])}</h2>
        <p>{esc(potd["summary"])}</p>
      </div>
    </section>"""

    picks_html = ""
    if picks:
        cards = "".join(render_story(i, "pick", label) for label, i in picks)
        picks_html = f"""
    <section class="section picks" id="tonights-picks" data-sec="tonights-picks" data-name="Tonight’s picks">
      {section_head("Tonight’s picks", "tonights-picks")}
      <div class="pick-grid">{cards}
      </div>
    </section>"""

    body = ""
    for s, stories in sections:
        if not stories:
            continue
        # Only a real photo gets the big lead spot; a chart or figure stays a small thumbnail.
        cards = "".join(render_story(i, "lead" if n == 0 and i["image"] and i["lead_ok"] else "")
                        for n, i in enumerate(stories))
        weekend = s.get("weekend_count") and edition.weekday() in cfg.get("weekend_days", [])
        note = '\n      <p class="section-note">More for the weekend: new ones, and good ones from recent weeks you may have missed.</p>' if weekend else ""
        body += f"""
    <section class="section" id="{slug(s["name"])}" data-sec="{slug(s["name"])}" data-name="{esc(s["name"])}">
      {section_head(s["name"], slug(s["name"]))}{note}
      <div class="stories">{cards}
      </div>
    </section>"""

    archive = render_nights(edition, editions, editions[0] if editions else edition, is_archive)

    banner = ""
    if is_archive:
        banner = f'<p class="banner">This is the edition from {long_date(edition)}. <a href="../">Go to tonight’s →</a></p>'

    sources = sorted({f["name"] for s, _ in sections for f in s["feeds"]} | ({"NASA"} if potd else set()))
    page = TEMPLATE.read_text(encoding="utf-8")
    for key, val in {
        "{{TITLE}}": esc(cfg.get("title", "Bedtime Reads")),
        "{{BASE}}": base,
        "{{EDITION}}": long_date(edition) + (" · Weekend edition" if edition.weekday() in cfg.get("weekend_days", []) else ""),
        "{{BANNER}}": banner,
        "{{BUILT}}": built,
        "{{EDITION_ISO}}": edition.isoformat(),
        "{{TZ}}": esc(cfg.get("timezone", "UTC")),
        "{{LIVE}}": "" if is_archive else "1",
        "{{NAV}}": nav,
        "{{HERO}}": hero,
        "{{SKY}}": render_sky(sky, place),
        "{{PICKS}}": picks_html,
        "{{SECTIONS}}": body,
        "{{ARCHIVE}}": archive,
        "{{SOURCES}}": esc(" · ".join(sources)),
    }.items():
        page = page.replace(key, val)
    return page


OLD_NIGHTS_CSS = ".previous span { width: 100%; color: var(--ink-faint); margin-bottom: 4px; }"
NEW_NIGHTS_CSS = (".previous .nights-label { width: 100%; color: var(--ink-faint); margin-bottom: 4px; }\n"
                  "  .previous .current { color: var(--bg); background: var(--accent); border-color: var(--accent); "
                  "font-weight: 600; padding: 10px 14px; border: 1px solid var(--accent); border-radius: 20px; }")


def refresh_archive_nights(editions, latest):
    """Rewrite the date buttons inside every kept edition, so each one links to all the others
    (including nights added after it was built)."""
    for f in ARCHIVE.glob("*.html"):
        try:
            d = date.fromisoformat(f.stem)
        except ValueError:
            continue
        page = f.read_text(encoding="utf-8")
        row = render_nights(d, editions, latest, is_archive=True)
        if re.search(r'<nav class="previous".*?</nav>', page, re.S):
            page = re.sub(r'<nav class="previous".*?</nav>', lambda m: row, page, count=1, flags=re.S)
        else:
            page = re.sub(r'(<p class="goodnight">.*?</p>)', lambda m: m.group(1) + "\n      " + row, page, count=1, flags=re.S)
        page = page.replace(OLD_NIGHTS_CSS, NEW_NIGHTS_CSS)  # editions built before the highlighted button
        f.write_text(page, encoding="utf-8")


# ---------- search ----------

def update_search(shown, edition, keep_days):
    """Add tonight's stories to the list the Search panel looks through. shown: [(section, story)].

    One story per line, each kept under the first night it appeared. A rebuild replaces that night's entries."""
    old = json.loads(SEARCH.read_text(encoding="utf-8")) if SEARCH.exists() else []
    today, cutoff = edition.isoformat(), (edition - timedelta(days=keep_days)).isoformat()
    kept = [x for x in old if cutoff <= x["n"] < today]
    have = {x["k"] for x in kept}
    for section, i in shown:
        if i["key"] not in have:
            have.add(i["key"])
            kept.append({"n": today, "k": i["key"], "l": i["link"], "t": i["title"], "s": i["source"],
                         "c": section, "d": (i["summary"] or "")[:200]})
    kept.sort(key=lambda x: x["n"], reverse=True)
    SEARCH.write_text("[\n" + ",\n".join(json.dumps(x, ensure_ascii=False) for x in kept) + "\n]\n", encoding="utf-8")
    return len(kept)


# ---------- source health ----------

def track_health(jobs, results, edition):
    """Count consecutive failures per source and write a report of any that need attention.

    data/source_problems.md exists only while something is wrong; the GitHub workflow turns it into an
    issue on the repository (which emails the owner) and closes the issue once everything works again.
    """
    health = json.loads(HEALTH.read_text()) if HEALTH.exists() else {}
    today = edition.isoformat()
    broken, stale = [], []
    for f in jobs:
        items, err = results[id(f)]
        h = health.setdefault(f["url"], {"name": f["name"], "fails": 0, "last_ok": None, "newest": None})
        h["name"] = f["name"]
        if err:
            h["fails"] += 1
            h["last_error"] = err[:200]
        else:
            h["fails"], h["last_ok"] = 0, today
            h.pop("last_error", None)
            dates = [i["date"] for i in items if i["date"]]
            if dates:
                # Never move backwards: one stale cached copy of a feed must not look like months of silence.
                h["newest"] = max(filter(None, [h.get("newest"), max(dates).date().isoformat()]))
        if h["fails"] >= 3:
            broken.append(h | {"url": f["url"]})
        elif h["newest"] and (edition - date.fromisoformat(h["newest"])).days > f.get("stale_days", STALE_DAYS):
            stale.append(h | {"url": f["url"], "limit": f.get("stale_days", STALE_DAYS)})
    active = {f["url"] for f in jobs}
    health = {u: h for u, h in sorted(health.items()) if u in active}
    HEALTH.write_text(json.dumps(health, indent=1) + "\n")

    if not broken and not stale:
        PROBLEMS.unlink(missing_ok=True)
        return []
    lines = ["Some sources for Bedtime Reads need attention. The page still builds without them.", ""]
    if broken:
        lines += ["**Not working for 3+ nights in a row**", ""]
        lines += [f"- **{h['name']}** ({h['fails']} nights; last worked {h['last_ok'] or 'never'}): "
                  f"`{h['url']}`  \n  Error: `{h.get('last_error', '')[:140]}`" for h in broken]
        lines.append("")
    if stale:
        lines += ["**Nothing new for a long time** (the feed may have moved or stopped)", ""]
        lines += [f"- **{h['name']}** (newest story {h['newest']}, over {h['limit']} days ago): `{h['url']}`" for h in stale]
        lines.append("")
    lines.append("Fix or replace them in `sources.json`. This issue closes itself once every source works again.")
    PROBLEMS.write_text("\n".join(lines) + "\n")
    return broken + stale


# ---------- main ----------

def main():
    cfg = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    tz = timezone.utc
    if ZoneInfo and cfg.get("timezone"):
        try:
            tz = ZoneInfo(cfg["timezone"])
        except Exception:
            pass
    now = datetime.now(timezone.utc)
    # GitHub sometimes starts the evening build hours late; a run in the small hours still belongs to
    # the previous evening's edition, so a late start can never skip a date.
    edition = (now.astimezone(tz) - timedelta(hours=cfg.get("edition_rollover_hours", 6))).date()

    sections_cfg = cfg["sections"]
    # Weekend edition (Friday and Saturday in Jordan): sections with "weekend_count" show more, right after the picks.
    weekend = edition.weekday() in cfg.get("weekend_days", [])
    if weekend:
        for s in sections_cfg:
            if s.get("weekend_count"):
                s["count"] = s["weekend_count"]
                s["max_age_days"] = s.get("weekend_max_age_days", s.get("max_age_days", 4))
    if not cfg.get("include_new_scientist", True):
        for s in sections_cfg:
            s["feeds"] = [f for f in s["feeds"] if not f.get("subscriber")]

    all_feeds = [f for s in sections_cfg for f in s["feeds"]]
    potd_feed = {"name": "NASA", "url": cfg["picture_of_the_day"]} if cfg.get("picture_of_the_day") else None
    jobs = all_feeds + ([potd_feed] if potd_feed else [])

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = {id(f): (items, err) for f, items, err in pool.map(load, jobs)}
    failures = [(f["name"], f["url"], results[id(f)][1]) for f in jobs if results[id(f)][1]]
    HISTORY.parent.mkdir(exist_ok=True)
    problems = track_health(jobs, results, edition)

    potd = None
    if potd_feed:
        potd_items = [i for i in results[id(potd_feed)][0] if i["image"]]
        potd = potd_items[0] if potd_items else None

    # History: stories first shown on an earlier night count as "seen". Same-day rebuilds stay stable.
    history = json.loads(HISTORY.read_text()) if HISTORY.exists() else {}
    shown_before = {k for k, d in history.items() if d < edition.isoformat()}
    shown_today = {k for k, d in history.items() if d == edition.isoformat()}
    rested = {k for k, d in history.items() if d < (edition - timedelta(days=6)).isoformat()}

    seen, sections, locked, thin_total = Seen(), [], 0, 0
    for s in sections_cfg:
        items = [i for f in s["feeds"] for i in results[id(f)][0]]
        count = s.get("count", 4)
        # Take spares, so stories dropped for being behind a sign-up wall can be replaced.
        candidates = pick(items, count * 2 + 2, s.get("max_age_days", 4), seen, shown_before, now, shown_today, rested)
        stories, n_locked, n_thin = finish(candidates, count)
        thin_total += n_thin
        for i in stories:
            seen.add(i)
        locked += n_locked
        sections.append((s, stories))

    # Tonight's picks: the lead story of chosen sections, moved to the top (not shown twice).
    picks = []
    for name in cfg.get("picks", []):
        for s, stories in sections:
            if s["name"] == name and stories:
                recent = [i for i in stories if now - i["date"] <= timedelta(days=s.get("max_age_days", 4))]
                pool = recent or stories  # a story inside the section's age limit, if there is one
                best = next((i for i in pool if i["image"] and i["lead_ok"]), pool[0])
                stories.remove(best)
                picks.append((name, best))

    if weekend:  # after choosing, so moving a section up doesn't change which one gets a shared story
        sections.sort(key=lambda x: not x[0].get("weekend_count"))

    shown = [i for _, i in picks] + [i for _, stories in sections for i in stories]
    enrich(shown)

    for i in shown:
        history[i["key"]] = edition.isoformat()  # the last night it was shown
    cutoff = (edition - timedelta(days=cfg.get("history_days", 30))).isoformat()
    history = {k: d for k, d in sorted(history.items()) if d >= cutoff}
    HISTORY.parent.mkdir(exist_ok=True)
    HISTORY.write_text(json.dumps(history, indent=0, sort_keys=True) + "\n")

    searchable = update_search(picks + [(s["name"], i) for s, stories in sections for i in stories],
                               edition, cfg.get("search_days", 60))

    # Previous nights: keep a week or so of editions.
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    keep_from = edition - timedelta(days=cfg.get("archive_days", 7))
    for f in ARCHIVE.glob("*.html"):
        try:
            if date.fromisoformat(f.stem) < keep_from:
                f.unlink()
        except ValueError:
            pass
    editions = sorted({date.fromisoformat(f.stem) for f in ARCHIVE.glob("*.html")} | {edition}, reverse=True)

    sky_tonight = None
    loc = cfg.get("location")
    if loc:
        try:
            import sky as skymod
            sky_tonight = skymod.tonight(loc["lat"], loc["lon"], loc.get("elevation_m", 0), tz, edition, fetch=fetch)
        except Exception as e:  # e.g. Skyfield not installed locally; the rest of the page still builds
            print(f"  ! sky panel skipped: {type(e).__name__}: {e}", file=sys.stderr)

    (ARCHIVE / "editions.json").write_text(
        json.dumps({"latest": edition.isoformat(), "editions": [d.isoformat() for d in editions]}) + "\n")

    built = now.isoformat()
    (SITE / "index.html").write_text(
        render(cfg, edition, built, potd, picks, sections, editions, base="", is_archive=False, sky=sky_tonight),
        encoding="utf-8")
    (ARCHIVE / f"{edition.isoformat()}.html").write_text(
        render(cfg, edition, built, potd, picks, sections, editions, base="../", is_archive=True, sky=sky_tonight),
        encoding="utf-8")
    # A tiny file the open page checks, to notice when a newer edition is out.
    (SITE / "edition.json").write_text(json.dumps({"built": built, "edition": edition.isoformat()}) + "\n")
    refresh_archive_nights(editions, edition)
    for f in STATIC.glob("*"):
        shutil.copy(f, SITE / f.name)

    print(f"Edition {edition}  ({len(shown_before)} stories remembered from earlier nights)")
    for label, i in picks:
        print(f"Pick      {label}: {i['title'][:70]}")
    for s, stories in sections:
        new = sum(1 for i in stories if i["key"] not in shown_before)
        print(f"{s['name']:<20} {len(stories)} stories, {new} new  ({', '.join(sorted({i['source'] for i in stories}))})")
    print(f"Search covers {searchable} stories{'; weekend edition' if weekend else ''}")
    print(f"Skipped {locked} stories that need a sign-up or subscription, and {thin_total} too short to be a real read")
    timed = sum(1 for i in shown if i["minutes"])
    print(f"Reading times found for {timed} of {len(shown)} stories")
    print(f"Picture of the day: {potd['title'] if potd else 'none'}")
    if sky_tonight:
        print(f"Sky: {sky_tonight['moon']['phase']}, planets: {', '.join(p['name'] for p in sky_tonight['planets']) or 'none'}, "
              f"space station passes: {len(sky_tonight['iss']) if sky_tonight['iss'] is not None else 'unavailable'}")
    if problems:
        print(f"Sources needing attention: {', '.join(h['name'] for h in problems)} (see data/source_problems.md)")
    for name, url, err in failures:
        print(f"  ! skipped {name} ({url}): {err}", file=sys.stderr)


if __name__ == "__main__":
    main()
