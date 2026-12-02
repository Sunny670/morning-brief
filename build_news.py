"""Morning News - builds Morning_News.html: Kenya and world news, business first.

How to run (from this folder):
  python build_news.py              build the page
  python build_news.py --open       build it, then open it in the browser
  python build_news.py --open --max-age 120
                                    open it, rebuilding only if it is over 2 hours old
                                    (what the desktop shortcut does)
  python build_news.py --morning    what the scheduled task runs: rebuild if the page is
                                    over an hour old, and open it once per morning
  python build_news.py --no-ai      skip the "5 things to know" box
  python build_news.py --rerender   re-apply page_template.html to the stories already in the
                                    page (after a design change; fetches nothing)

Every build also writes the phone copy (Morning_News.artifact.html, plus style.css, app.js and
news.json in the phone folder), which the Claude scheduled task "morning-news-phone" publishes to claude.ai each morning.

Feeds, market symbols and the local AI model are set in the CONFIG section below.
No logins or API keys are needed. The "5 things to know" box is written by Gemma
running in Ollama on this PC, so the prompt never leaves the computer.
"""
import argparse
import concurrent.futures as cf
import email.utils
import functools
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

# ----------------------------------------------------------------------------- CONFIG
HERE = Path(__file__).resolve().parent
PAGE = HERE / "Morning_News.html"
TEMPLATE = HERE / "page_template.html"
STATE = HERE / "news_state.json"
LOG = HERE / "news_log.txt"
LOCK = HERE / ".building.lock"
# Phone copy, published to claude.ai each morning by the Claude scheduled task "morning-news-phone".
# The page there cannot load pictures from news sites, so the phone data leaves them out.
# The daily publish re-sends only the small page and news.json; style.css and app.js stay
# published from the last time someone republished them after a design change.
PHONE_PAGE = HERE / "Morning_News.artifact.html"   # the page without doctype/html/head/body
PHONE_DIR = HERE / "phone"
PHONE_CSS = PHONE_DIR / "style.css"
PHONE_JS = PHONE_DIR / "app.js"
PHONE_DATA = PHONE_DIR / "news.json"               # today's stories
PHONE_MAX_ITEMS = 25                               # stories per tab on the phone
PHONE_SUMMARY = 170                                # characters of summary per story

EAT = timezone(timedelta(hours=3), "EAT")  # Kenya has no daylight saving
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")

OLLAMA = "http://127.0.0.1:11434"
AI_MODEL = "gemma4:12b"


def gn(query, days=1):
    """A Google News search feed (Kenyan edition) limited to the last `days` days."""
    params = {"q": f"{query} when:{days}d", "hl": "en-KE", "gl": "KE", "ceid": "KE:en"}
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(params)


# Each section: the tab it fills, how far back to look, and its feeds (name, url[, group]).
# A feed named "Google News" takes each story's real source from the feed itself, and only
# stories from publishers on the TRUSTED list below are kept from it.
# "local": sport stories found in these sections' feeds go to the Sport tab's Kenya group.
SECTIONS = [
    {"id": "kenya-biz", "name": "Kenya Business", "hours": 36, "local": True, "feeds": [
        ("Business Daily", "https://www.businessdailyafrica.com/bd/rss.xml"),
        ("Capital FM Business", "https://www.capitalfm.co.ke/business/feed/"),
        ("The Standard", "https://www.standardmedia.co.ke/rss/business.php"),
        ("Google News", gn('Kenya (business OR economy OR shilling OR "Central Bank of Kenya" OR NSE OR investors)')),
    ]},
    {"id": "trade", "name": "Trade & Industry", "hours": 120, "local": True, "feeds": [
        ("Tyrepress", "https://www.tyrepress.com/feed/"),  # tyre trade press (Tire Business refuses feed readers)
        ("Google News", gn("Kenya (tyre OR tyres OR tire OR tires OR rubber OR retread)", 7)),
        ("Google News", gn("Kenya (fuel prices OR EPRA OR diesel OR petrol)", 3)),
        ("Google News", gn('Kenya (KRA OR "Kenya Revenue Authority" OR "import duty" OR customs OR excise)', 3)),
        ("Google News", gn('("Mombasa port" OR "Kenya Ports Authority" OR "Naivasha dry port" OR freight OR shipping) Kenya', 3)),
        ("Google News", gn('("natural rubber" OR "rubber prices" OR "tyre industry" OR "tire industry" OR "tyre makers")', 3)),
    ]},
    {"id": "kenya", "name": "Kenya", "hours": 30, "local": True, "feeds": [
        ("Daily Nation", "https://nation.africa/kenya/rss.xml"),
        ("The Standard", "https://www.standardmedia.co.ke/rss/headlines.php"),
        ("Kenyans.co.ke", "https://www.kenyans.co.ke/feeds/news"),
        # PesaCheck, the fact-checker: claims going round, rated true or false. Its own feed refuses
        # GitHub's servers, so it comes through Google News.
        ("Google News", gn("site:pesacheck.org", 7)),
        ("Google News", "https://news.google.com/rss?hl=en-KE&gl=KE&ceid=KE:en"),
    ]},
    {"id": "africa", "name": "Africa", "hours": 48, "feeds": [
        ("BBC Africa", "https://feeds.bbci.co.uk/news/world/africa/rss.xml"),
        ("Business Insider Africa", "https://africa.businessinsider.com/rss"),
        ("Google News", gn('Africa (business OR economy OR investment OR trade) -Kenya')),
    ]},
    {"id": "world-biz", "name": "World Business", "hours": 30, "feeds": [
        ("BBC Business", "https://feeds.bbci.co.uk/news/business/rss.xml"),
        ("CNBC", "https://www.cnbc.com/id/10001147/device/rss/rss.html"),
        ("CNBC Economy", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
        ("The Guardian", "https://www.theguardian.com/uk/business/rss"),
        ("Financial Times", "https://www.ft.com/rss/home"),
        ("Google News", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-GB&gl=GB&ceid=GB:en"),
    ]},
    {"id": "world", "name": "World", "hours": 30, "feeds": [
        ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml"),
        ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml"),
    ]},
    {"id": "sport", "name": "Sport", "hours": 36, "groups": ["Kenya", "International"], "feeds": [
        ("The Standard", "https://www.standardmedia.co.ke/rss/sports.php", "Kenya"),
        ("Capital FM Sport", "https://www.capitalfm.co.ke/sports/feed/", "Kenya"),
        ("Google News", gn('Kenya (football OR athletics OR rugby OR "Harambee Stars" OR marathon OR FKF OR '
                           '"Gor Mahia" OR "AFC Leopards" OR "Safari Rally" OR volleyball OR boxing OR cricket)', 2), "Kenya"),
        ("BBC Sport", "https://feeds.bbci.co.uk/sport/rss.xml", "International"),
        ("Sky Sports", "https://www.skysports.com/rss/12040", "International"),
        ("The Guardian", "https://www.theguardian.com/uk/sport/rss", "International"),
        # ESPN's feed returns nothing to GitHub's servers; its stories still arrive via Google News.
        ("Google News", "https://news.google.com/rss/headlines/section/topic/SPORTS?hl=en-KE&gl=KE&ceid=KE:en", "International"),
    ]},
]
MAX_PER_SECTION = 40
MAX_PER_SOURCE = 12

# Publishers kept from Google News: established newsrooms, wire services, official sports bodies
# and trade press. Google News also carries blogs, betting tips, press releases and copy sites;
# anything not on this list is left out. Names are matched in lower case, without "www.".
TRUSTED = set("""
business daily|business daily africa|daily nation|nation|nation africa|nation.africa|the standard|standardmedia.co.ke|
the star|the star, kenya|the-star.co.ke|citizen digital|citizen.digital|capital fm|capital fm africa|capital fm business|
capitalfm.co.ke|the eastafrican|people daily|pd.co.ke|kbc digital|kbc|ntv kenya|k24 digital|kenya news agency|
kenyans.co.ke|the kenyan wall street|tv47 digital|cnbc africa|daily monitor|the citizen|new vision|
africanews|the africa report|semafor|mail & guardian|news24|iol|daily maverick|moneyweb|businesstech|engineering news|
business day|businessday ng|premium times|punch newspapers|the guardian nigeria news|thisdaylive|channels television|
news agency of nigeria|daily trust|myjoyonline|graphic online|business insider africa|african business|
bbc|bbc news|bbc sport|reuters|associated press|ap news|afp|france 24|dw|dw.com|al jazeera|al jazeera english|
financial times|the economist|bloomberg|bloomberg.com|cnbc|the guardian|the new york times|the washington post|
the wall street journal|wsj|the times|the independent|sky news|cnn|abc news|cbs news|nbc news|npr|pbs|euronews|
euronews.com|the telegraph|politico|axios|yahoo finance|nikkei asia|south china morning post|the hindu|
hindustan times|livemint|the financial express|the national|time|voice of america|un news|
tyrepress|tire business|tyres & accessories|tire review|european rubber journal|rubber news|argus media|
s&p global|lloyd's list|the loadstar|splash247|seatrade maritime|freightwaves|the maritime executive|
sky sports|espn|espn uk|espncricinfo|goal.com|the athletic|fifa|uefa|uefa.com|cafonline|caf|premier league|
world athletics|olympics.com|nba.com|formula 1|formula1.com|wrc.com|pga tour|wta tennis|atp tour|world rugby|
sports illustrated|fox sports|sportstar|cbs sports|nbc sports|talksport|yahoo sports|rugbypass|
pesacheck|africa check
""".replace("\n", "").split("|"))
FACT_CHECKERS = {"PesaCheck", "Africa Check"}
FACT_VERDICT = re.compile(r"(FALSE|FAKE|HOAX|ALTERED|MISLEADING|PARTLY FALSE|PARTLY TRUE|TRUE|SATIRE|UNPROVEN|"
                          r"MISSING CONTEXT|SCAM|IMPOSTER|DOCTORED|FABRICATED|INACCURATE|CORRECT)\b")
SPONSORED = re.compile(r"sponsored|partner content|paid post|advertorial|press release|brand ?voice|"
                       r"/partner-content/|/sponsored/|/brandvoice/", re.I)
OPINION_URL = re.compile(r"/(opinions?|blogs-opinion|commentisfree|comment|columnists?|op-?eds?|editorials?|letters)/", re.I)
OPINION_TITLE = re.compile(r"^(opinion|op-?ed|comment|editorial|letters?)\s*[:|–-]|\|\s*(opinion|comment)\b", re.I)
SPORT_URL = re.compile(r"/sports?/", re.I)


def norm_source(source):
    s = (source or "").lower().strip().strip("-|").strip()
    s = re.sub(r"^https?://", "", s).removeprefix("www.").rstrip("/")
    return s


def trusted(source):
    return norm_source(source) in TRUSTED


def outlet(source):
    """One key per news organisation, so BBC World and BBC Sport count as one outlet."""
    s = norm_source(source)
    s = {"standardmedia.co.ke": "standard", "nation.africa": "nation", "the-star.co.ke": "star",
         "citizen.digital": "citizen", "capitalfm.co.ke": "capital fm", "pd.co.ke": "people daily"}.get(s, s)
    s = re.sub(r"\b(the|world|business|africa|sport|sports|economy|news|digital|online|daily|english|uk)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip() or norm_source(source)

# Stories outside the Trade tab that mention these get a "Watch" tag.
WATCH_WORDS = re.compile(
    r"\b(tyres?|tires?|rubber|retread\w*|fuel|diesel|petrol|epra|kra|import duty|excise|"
    r"customs|levy|mombasa port|ports authority|shilling|cbk|central bank of kenya|freight|"
    r"shipping|logistics|trucks?|truckers?|transporters?)\b", re.I)

# Market tiles: label, Yahoo symbol, unit, which direction is good news for a Kenyan importer.
MARKETS = [
    ("USD / KES", "KES=X", "KES", "down"),
    # Yahoo's direct EURKES / GBPKES series go stale between days, and there is no CNYKES,
    # so the crosses are built from the liquid USD legs.
    ("EUR / KES", "KES=X*EURUSD=X", "KES", "down"),
    ("GBP / KES", "KES=X*GBPUSD=X", "KES", "down"),
    ("CNY / KES", "KES=X/CNY=X", "KES", "down"),
    ("Brent crude", "BZ=F", "$/bbl", "down"),
    ("Gold", "GC=F", "$/oz", None),
    ("S&P 500", "^GSPC", "pts", "up"),
]

NAIROBI = (-1.2864, 36.8172)

# ----------------------------------------------------------------------------- helpers
NS = {"atom": "http://www.w3.org/2005/Atom", "media": "http://search.yahoo.com/mrss/",
      "dc": "http://purl.org/dc/elements/1.1/", "content": "http://purl.org/rss/1.0/modules/content/"}
STOP = set("a an the of to in on for and or at by with from as is are be was were it its this that "
           "after over new says say said amid into up out how why what who will has have".split())


def log(msg):
    line = f"{datetime.now(EAT):%d/%m/%y %H:%M:%S}  {msg}"
    if sys.stdout:
        try:
            print(line, flush=True)
        except Exception:
            pass
    try:
        old = LOG.read_text(encoding="utf-8").splitlines()[-300:] if LOG.exists() else []
        LOG.write_text("\n".join(old + [line]) + "\n", encoding="utf-8")
    except OSError:
        pass


def fetch(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_xml(raw):
    try:
        return ET.fromstring(raw)
    except ET.ParseError:
        # Repair the usual faults: bare ampersands and stray control characters.
        text = raw.decode("utf-8", "replace")
        text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
        text = re.sub(r"&(?!#?\w+;)", "&amp;", text)
        text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)
        return ET.fromstring(text.encode("utf-8"))


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    d = None
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError):
        pass
    if d is None:
        m = re.match(r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d(?::\d\d)?)(?:\.\d+)?\s*(Z|[+-]\d\d:?\d\d)?", s)
        if m:
            tz = (m.group(3) or "").replace("Z", "+00:00")
            if tz and ":" not in tz:
                tz = tz[:3] + ":" + tz[3:]
            try:
                d = datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}{tz}")
            except ValueError:
                d = None
    if d is not None and d.tzinfo is None:
        d = d.replace(tzinfo=EAT)
    return d


def clean_text(s, limit=230):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"The post .{0,300}? appeared first on .*$", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > limit:
        s = s[:limit].rsplit(" ", 1)[0].rstrip(",;:-") + "…"
    return s


def find_image(el, desc):
    best, best_w = None, -1
    for tag in ("media:content", "media:thumbnail"):
        for m in el.findall(tag, NS):
            url = m.get("url") or ""
            if not url.startswith("http") or m.get("medium") not in (None, "image") or url.endswith((".mp4", ".mp3")):
                continue
            try:
                w = int(m.get("width") or 0)
            except ValueError:
                w = 0
            if best is None or (w <= 700 and w > best_w):
                best, best_w = url, w
    if best:
        return best
    enc = el.find("enclosure")
    if enc is not None and (enc.get("type") or "").startswith("image") and (enc.get("url") or "").startswith("http"):
        return enc.get("url")
    m = re.search(r'<img[^>]+src="(https?://[^"]+)"', desc or "")
    return m.group(1) if m else None


def parse_feed(raw, feed_name):
    root = parse_xml(raw)
    out = []
    is_gn = feed_name == "Google News"
    for it in root.iter("item"):
        title = clean_text(it.findtext("title"), 300)
        link = (it.findtext("link") or "").strip()
        desc = it.findtext("description") or it.findtext("content:encoded", namespaces=NS) or ""
        date = parse_date(it.findtext("pubDate") or it.findtext("dc:date", namespaces=NS))
        source = feed_name
        src_el = it.find("source")
        if src_el is not None and (src_el.text or "").strip():
            source = src_el.text.strip()
        if is_gn and title.endswith(" - " + source):
            title = title[: -len(" - " + source)].strip()
        out.append({"title": title, "link": link, "source": source, "date": date,
                    "summary": "" if is_gn else clean_text(desc),
                    "image": None if is_gn else find_image(it, desc)})
    for e in root.iter("{http://www.w3.org/2005/Atom}entry"):
        link_el = e.find("atom:link[@rel='alternate']", NS)
        if link_el is None:  # an Element with no children is falsy, so no `or` here
            link_el = e.find("atom:link", NS)
        out.append({"title": clean_text(e.findtext("atom:title", namespaces=NS), 300),
                    "link": link_el.get("href") if link_el is not None else "",
                    "source": feed_name,
                    "date": parse_date(e.findtext("atom:updated", namespaces=NS) or e.findtext("atom:published", namespaces=NS)),
                    "summary": clean_text(e.findtext("atom:summary", namespaces=NS)),
                    "image": find_image(e, "")})
    return [x for x in out if x["title"] and x["link"].startswith("http")]


def words(title):
    return {w for w in re.findall(r"[a-z0-9]+", title.lower()) if w not in STOP and len(w) > 1}


def is_duplicate(ws, seen):
    for other in seen:
        inter = len(ws & other)
        if inter and inter / min(len(ws), len(other)) >= 0.75:
            return True
    return False


# ----------------------------------------------------------------------------- news
def get_feed(sec_id, name, url):
    t = time.time()
    for attempt in range(3):
        try:
            items = parse_feed(fetch(url), name)
            return sec_id, name, url, items, None, time.time() - t
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 2:  # rate-limited: back off and try again
                time.sleep(8 * (attempt + 1))
                continue
            err = e
        except Exception as e:  # one bad feed must never stop the page
            err = e
        break
    return sec_id, name, url, [], f"{type(err).__name__}: {str(err)[:120]}", time.time() - t


def get_feeds_in_turn(jobs):
    """Google News refuses many searches at once (HTTP 429), so ask one at a time."""
    out = []
    for i, job in enumerate(jobs):
        if i:
            time.sleep(1.5)
        out.append(get_feed(*job))
    return out


def similar(a, b):
    """Two headlines about the same story (looser than is_duplicate, used to count outlets)."""
    inter = len(a & b)
    return inter >= 3 and inter / min(len(a), len(b)) >= 0.6


def collect_news(now):
    jobs = [(s["id"], f[0], f[1]) for s in SECTIONS for f in s["feeds"]]
    group_of = {(s["id"], f[0], f[1]): (f[2] if len(f) > 2 else None) for s in SECTIONS for f in s["feeds"]}
    local = {s["id"] for s in SECTIONS if s.get("local")}
    gn_jobs = [j for j in jobs if "news.google.com" in j[2]]
    other_jobs = [j for j in jobs if "news.google.com" not in j[2]]
    results = {}
    status = []
    with cf.ThreadPoolExecutor(max_workers=8) as ex:
        gn_future = ex.submit(get_feeds_in_turn, gn_jobs)
        fetched = list(ex.map(lambda j: get_feed(*j), other_jobs)) + gn_future.result()
        order = {j: n for n, j in enumerate(jobs)}
        fetched.sort(key=lambda r: order[(r[0], r[1], r[2])])
        for sec_id, name, url, items, err, secs in fetched:
            got = len(items)
            # Verified sources only: Google News stories must come from a trusted publisher,
            # and sponsored posts and press releases are dropped from every feed.
            items = [x for x in items if (name != "Google News" or trusted(x["source"]))
                     and not SPONSORED.search(x["title"] + " " + x["link"])]
            for x in items:
                x["grp"] = group_of[(sec_id, name, url)]
                dest = sec_id
                if sec_id != "sport" and SPORT_URL.search(urllib.parse.urlparse(x["link"]).path):
                    dest, x["grp"] = "sport", ("Kenya" if sec_id in local else "International")
                results.setdefault(dest, []).append(x)
            label = name
            if name == "Google News":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query).get("q", ["top stories"])[0]
                label = "Google News: " + re.sub(r" when:\d+d$", "", q)
            status.append({"section": sec_id, "feed": label, "ok": err is None, "count": len(items),
                           "dropped": got - len(items), "error": err, "secs": round(secs, 1)})
            if err:
                log(f"  feed failed: {label[:60]} ({err})")

    seen = []  # word sets of stories already placed, so a story appears once across the page
    everything = []  # (words, outlet, source) of every recent story, to count who reported what
    sections = []
    for s in SECTIONS:
        cutoff = now - timedelta(hours=s["hours"])
        pool = []
        for x in results.get(s["id"], []):
            d = x["date"]
            if d is not None and d > now + timedelta(minutes=10):
                d = now  # some feeds stamp stories in the future
            if d is not None and d < cutoff and not (x["source"] in FACT_CHECKERS and d > now - timedelta(days=7)):
                continue  # fact-checks stay for a week: a rumour keeps going round
            if x["source"] in FACT_CHECKERS and not FACT_VERDICT.match(x["title"]):
                continue  # PesaCheck also writes in Somali, Swahili and Amharic; keep the English ones
            x["date"] = d
            pool.append(x)
            if x["source"] not in FACT_CHECKERS:
                everything.append((words(x["title"]), outlet(x["source"]), x["source"]))
        pool.sort(key=lambda x: x["date"] or datetime(1970, 1, 1, tzinfo=EAT), reverse=True)
        groups = s.get("groups")
        cap = MAX_PER_SECTION // len(groups) if groups else MAX_PER_SECTION
        picked, per_source, per_group, n_news = [], {}, {}, 0
        for x in pool:
            fc = x["source"] in FACT_CHECKERS  # fact-checks come on top of the tab's 40 stories, up to 6
            if not fc and n_news >= MAX_PER_SECTION:
                continue
            ws = words(x["title"])
            if not ws or is_duplicate(ws, seen):
                continue
            if per_source.get(x["source"], 0) >= (6 if fc else MAX_PER_SOURCE):
                continue
            g = x.get("grp") if groups else None
            if groups and per_group.get(g, 0) >= cap:  # Sport: 20 Kenyan + 20 international
                continue
            per_source[x["source"]] = per_source.get(x["source"], 0) + 1
            per_group[g] = per_group.get(g, 0) + 1
            seen.append(ws)
            item = {
                "title": x["title"], "link": x["link"], "source": x["source"],
                "date": x["date"].astimezone(EAT).isoformat() if x["date"] else None,
                "summary": x["summary"] if x["summary"].lower() != x["title"].lower() else "",
                "image": x["image"],
                "watch": s["id"] not in ("trade", "sport") and bool(WATCH_WORDS.search(x["title"] + " " + x["summary"])),
            }
            if groups:
                item["grp"] = g or groups[-1]
            if x["source"] in FACT_CHECKERS:
                item["factcheck"] = True
            if OPINION_URL.search(urllib.parse.urlparse(x["link"]).path) or OPINION_TITLE.search(x["title"]):
                item["opinion"] = True
            item["_ws"] = ws
            picked.append(item)
            n_news += not fc
        if groups:  # Kenya first, then international; newest first within each
            picked.sort(key=lambda it: groups.index(it["grp"]) if it["grp"] in groups else len(groups))
        if any(it.get("factcheck") for it in picked):  # fact-checks together at the end, under a heading
            for it in picked:
                if it.get("factcheck"):
                    it["grp"] = "Fact checks"
            picked.sort(key=lambda it: bool(it.get("factcheck")))
        sections.append({"id": s["id"], "name": s["name"], "items": picked})

    # Which other outlets carried the same story: a sign it is not a one-source rumour.
    for s in sections:
        for it in s["items"]:
            ws, me = it.pop("_ws"), outlet(it["source"])
            also = {}
            for ws2, key, src in everything:
                if key != me and key not in also and similar(ws, ws2):
                    also[key] = src
            if also:
                it["also"] = sorted(also.values())[:6]
    return sections, status


# ----------------------------------------------------------------------------- markets & weather
@functools.lru_cache(maxsize=None)
def yahoo_chart(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range=1mo&interval=1d"
    return json.loads(fetch(url, 15))["chart"]["result"][0]


def yahoo(symbol):
    m = re.fullmatch(r"(.+?)([*/])(.+)", symbol)
    if m:  # a cross rate, e.g. "KES=X/CNY=X" or "KES=X*EURUSD=X"
        a, b = yahoo(m.group(1)), yahoo(m.group(3))
        op = (lambda x, y: x / y) if m.group(2) == "/" else (lambda x, y: x * y)
        n = min(len(a[2]), len(b[2]))
        trend = [op(x, y) for x, y in zip(a[2][-n:], b[2][-n:])] if n else []
        prev = op(a[1], b[1]) if a[1] and b[1] else None
        return op(a[0], b[0]), prev, trend
    r = yahoo_chart(symbol)
    closes = [c for c in r["indicators"]["quote"][0]["close"] if c is not None]
    price = r["meta"].get("regularMarketPrice") or (closes[-1] if closes else None)
    prev = closes[-2] if len(closes) >= 2 else r["meta"].get("chartPreviousClose")
    return price, prev, closes[-22:]


def collect_markets():
    out = []
    with cf.ThreadPoolExecutor(max_workers=7) as ex:
        futures = [(label, unit, good, ex.submit(yahoo, sym)) for label, sym, unit, good in MARKETS]
        for label, unit, good, fut in futures:
            try:
                price, prev, trend = fut.result()
                if unit == "KES":  # Yahoo's shilling series has one-day glitches: smooth lone spikes
                    for i in range(1, len(trend) - 1):
                        a, b = trend[i - 1], trend[i + 1]
                        mid = (a + b) / 2
                        if abs(a / b - 1) < 0.005 and abs(trend[i] / mid - 1) > 0.015:
                            trend[i] = mid
                if unit == "KES" and prev and abs(price / prev - 1) > 0.02:
                    log(f"  {label}: {price:.2f} vs {prev:.2f} looks like a bad quote - change not shown")
                    prev = None  # the shilling rarely moves 2% in a day; a bad quote is likelier
                out.append({"label": label, "unit": unit, "good": good, "price": price, "prev": prev, "trend": trend})
            except Exception as e:
                log(f"  market failed: {label} ({type(e).__name__})")
    if not any(m["unit"] == "KES" for m in out):  # fall back to a daily FX source
        try:
            rates = json.loads(fetch("https://open.er-api.com/v6/latest/USD", 15))["rates"]
            for cur in ("USD", "EUR", "GBP", "CNY"):
                out.insert(0, {"label": f"{cur} / KES", "unit": "KES", "good": "down",
                               "price": rates["KES"] / rates[cur], "prev": None, "trend": []})
        except Exception as e:
            log(f"  FX fallback failed ({type(e).__name__})")
    return out


WMO = {0: "Clear", 1: "Mostly clear", 2: "Partly cloudy", 3: "Cloudy", 45: "Fog", 48: "Fog",
       51: "Light drizzle", 53: "Drizzle", 55: "Drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain",
       80: "Showers", 81: "Showers", 82: "Heavy showers", 95: "Thunderstorms", 96: "Thunderstorms", 99: "Thunderstorms"}


def collect_weather():
    try:
        q = urllib.parse.urlencode({"latitude": NAIROBI[0], "longitude": NAIROBI[1], "timezone": "Africa/Nairobi",
                                    "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
                                    "forecast_days": 1})
        d = json.loads(fetch("https://api.open-meteo.com/v1/forecast?" + q, 15))["daily"]
        return {"max": round(d["temperature_2m_max"][0]), "min": round(d["temperature_2m_min"][0]),
                "rain": d["precipitation_probability_max"][0], "sky": WMO.get(d["weather_code"][0], "")}
    except Exception as e:
        log(f"  weather failed ({type(e).__name__})")
        return None


# ----------------------------------------------------------------------------- local AI brief
AI_PROMPT = """You are preparing a morning news briefing for a business manager in Nairobi, Kenya, \
who works in tyre retreading, tyre imports and fleet services.

Below are this morning's headlines, each with an id number. Pick the 5 stories that matter most to a \
Kenyan business reader. Favour the economy, markets, the shilling, interest rates, taxes, fuel prices, \
trade, transport, ports and big company news. Include at least two Kenyan stories and at least one \
international story. Each pick must be about a different topic: never pick two stories about the \
same event or trend. Skip crime, sport, celebrity and opinion pieces.

For each pick, write ONE plain sentence of no more than 30 words saying what happened. Use only the \
headline and summary given: do not add numbers, names or facts that are not in the text.

Reply with JSON only, in exactly this shape:
{"items": [{"id": 12, "text": "..."}, ...]}

Headlines:
"""
AI_TAKE = {"kenya-biz": 12, "trade": 6, "kenya": 6, "africa": 5, "world-biz": 10, "world": 5, "sport": 0}


def ai_brief(sections):
    try:
        tags = json.loads(urllib.request.urlopen(OLLAMA + "/api/tags", timeout=4).read())
        if not any(m.get("name") == AI_MODEL for m in tags.get("models", [])):
            log(f"  AI brief skipped: model {AI_MODEL} is not installed")
            return None
    except Exception:
        log("  AI brief skipped: Ollama is not running")
        return None

    pool, lines = {}, []
    for s in sections:
        for i, it in enumerate(s["items"][: AI_TAKE.get(s["id"], 5)]):
            n = len(pool) + 1
            pool[n] = (s["id"], i)
            extra = f" - {it['summary'][:160]}" if it["summary"] else ""
            lines.append(f"[{n}] ({s['name']} | {it['source']}) {it['title']}{extra}")
    if len(pool) < 5:
        return None

    payload = {"model": AI_MODEL, "stream": False, "think": False, "format": "json",
               "options": {"temperature": 0.2, "num_ctx": 8192},
               "messages": [{"role": "user", "content": AI_PROMPT + "\n".join(lines)}]}
    t = time.time()
    try:
        req = urllib.request.Request(OLLAMA + "/api/chat", data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        reply = json.loads(urllib.request.urlopen(req, timeout=300).read())
        data = json.loads(reply["message"]["content"])
    except Exception as e:
        log(f"  AI brief failed ({type(e).__name__}: {str(e)[:100]})")
        return None

    picks, used = [], set()
    for p in data.get("items", []) if isinstance(data, dict) else []:
        try:
            n = int(p.get("id"))
        except (TypeError, ValueError, AttributeError):
            continue
        text = re.sub(r"\s+", " ", str(p.get("text") or "")).strip()
        if n in pool and n not in used and text:
            used.add(n)
            sec_id, idx = pool[n]
            picks.append({"text": text, "section": sec_id, "index": idx})
        if len(picks) == 5:
            break
    log(f"  AI brief: {len(picks)} points from {len(pool)} headlines in {time.time() - t:.0f}s")
    return {"model": AI_MODEL, "points": picks} if picks else None


# ----------------------------------------------------------------------------- page
def build(use_ai=True):
    blob = collect(use_ai)
    return write_page(blob) if blob else False


def collect(use_ai=True):
    """Fetch everything and return the page data as a JSON string, or None if too little came back."""
    now = datetime.now(EAT)
    log("Building Morning News")
    with cf.ThreadPoolExecutor(max_workers=3) as ex:
        f_news = ex.submit(collect_news, now)
        f_mk = ex.submit(collect_markets)
        f_wx = ex.submit(collect_weather)
        sections, status = f_news.result()
        markets, weather = f_mk.result(), f_wx.result()

    ok_feeds = sum(1 for s in status if s["ok"])
    total = sum(len(s["items"]) for s in sections)
    log(f"  {ok_feeds}/{len(status)} feeds OK, {total} stories, {len(markets)} market prices")
    if ok_feeds < 5 or total < 20:
        log("  Too few feeds answered (no internet?) - keeping the previous page")
        return None

    brief = ai_brief(sections) if use_ai else None
    data = {"generated": now.isoformat(), "sections": sections, "markets": markets,
            "weather": weather, "brief": brief, "status": status}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


# ----------------------------------------------------------------------------- web app
# The web app is built on GitHub (see .github/workflows/build.yml), not on this PC.
WEB_DIR = HERE / "web"  # app icons, manifest and the offline worker, copied next to index.html
WEB_HEAD = """<link rel="manifest" href="manifest.webmanifest">
<link rel="apple-touch-icon" href="icon-180.png">
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f5f2ea">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#121417">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Morning Brief">"""
WEB_SCRIPT = """<script>
// Installed app: keep a copy for when there is no signal, and reload when reopened after 30 minutes.
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(function () {});
(function () {
  var loadedAt = Date.now();
  document.addEventListener("visibilitychange", function () {
    var p = window.__morningNewsPlayer;
    if (document.visibilityState === "visible" && Date.now() - loadedAt > 30 * 60 * 1000 && !(p && p.state.active)) location.reload();
  });
})();
</script>"""


def build_site(out_dir):
    """Build the web app into out_dir: index.html with today's stories, plus the files in web/."""
    blob = collect(use_ai=False)  # the local AI is on the PC, not on GitHub's servers
    if not blob:
        return False
    data = json.loads(blob)
    data["web"] = True
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    page = TEMPLATE.read_text(encoding="utf-8")
    page = page.replace("</title>", "</title>\n" + WEB_HEAD, 1).replace("</body>", WEB_SCRIPT + "\n</body>", 1)
    page = page.replace("__DATA__", blob)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(page, encoding="utf-8")
    for f in WEB_DIR.iterdir():
        if f.is_file():
            (out / f.name).write_bytes(f.read_bytes())
    (out / ".nojekyll").write_text("", encoding="utf-8")  # serve the files as they are
    log(f"  Saved the web app to {out}")
    return True


DATA_RE = re.compile(r'<script type="application/json" id="news-data">(.*?)</script>', re.S)


def rerender():
    """Apply the current page_template.html to the stories already in the page (no fetching)."""
    m = DATA_RE.search(PAGE.read_text(encoding="utf-8")) if PAGE.exists() else None
    if not m:
        log("No existing page to re-render - run a normal build")
        return False
    log("Re-rendering the page with the current template")
    return write_page(m.group(1))


def save_file(path, text):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for attempt in range(5):  # OneDrive can hold the file for a moment while it syncs
        try:
            os.replace(tmp, path)
            return True
        except PermissionError:
            time.sleep(2)
    log(f"  Could not replace {path.name} (file locked)")
    return False


def phone_files(template):
    """Split the page for claude.ai into a small page (the viewer adds doctype/html/head/body
    itself), style.css and app.js. With no stories inside it, the page loads news.json."""
    title = re.search(r"<title>.*?</title>", template, re.S).group(0)
    style = re.search(r"<style>(.*?)</style>", template, re.S).group(1)
    body = re.search(r"<body>(.*)</body>", template, re.S).group(1)
    app = re.search(r"<script>(.*?)</script>", body, re.S)  # the JSON block has a type= attribute
    body = body[:app.start()] + '<script src="app.js"></script>' + body[app.end():]
    page = title + '\n<link rel="stylesheet" href="style.css">\n' + body.replace("__DATA__", "null").strip() + "\n"
    return page, style.strip() + "\n", app.group(1).strip() + "\n"


def short_link(url):
    """Drop tracking parameters. Google News article links are long coded strings, so the phone
    copy leaves them out and the page links to a Google News search for the headline instead."""
    if url.startswith("https://news.google.com/"):
        return ""
    p = urllib.parse.urlsplit(url)
    q = [(k, v) for k, v in urllib.parse.parse_qsl(p.query, keep_blank_values=True) if not k.startswith("utm_")]
    return urllib.parse.urlunsplit(p._replace(query=urllib.parse.urlencode(q)))


def phone_data(blob):
    """Today's stories for the phone, kept small: the daily Claude task reads it all before publishing.
    No pictures, fewer stories per tab, shorter summaries, no empty fields."""
    d = json.loads(blob)
    need = {}  # keep every story the "5 things" box points at
    for p in (d.get("brief") or {}).get("points", []):
        need[p["section"]] = max(need.get(p["section"], 0), p["index"] + 1)
    for s in d["sections"]:
        s["items"] = s["items"][:max(PHONE_MAX_ITEMS, need.get(s["id"], 0))]
        for it in s["items"]:
            it.pop("image", None)
            it["link"] = short_link(it.get("link") or "")
            summary = it.pop("summary", "") or ""
            if len(summary) > PHONE_SUMMARY:
                summary = summary[:PHONE_SUMMARY].rsplit(" ", 1)[0] + "…"
            if summary:
                it["summary"] = summary
            if not it.get("watch"):
                it.pop("watch", None)
    d["phone"] = True
    return json.dumps(d, ensure_ascii=False, separators=(",", ":"))


def write_page(blob):
    template = TEMPLATE.read_text(encoding="utf-8")
    if not save_file(PAGE, template.replace("__DATA__", blob)):
        return False
    log(f"  Saved {PAGE.name}")
    try:
        PHONE_DIR.mkdir(exist_ok=True)
        page, css, js = phone_files(template)
        if all(save_file(p, t) for p, t in ((PHONE_PAGE, page), (PHONE_CSS, css), (PHONE_JS, js),
                                             (PHONE_DATA, phone_data(blob)))):
            log(f"  Saved the phone copy ({PHONE_PAGE.name} + phone folder)")
    except Exception as e:  # the PC page is already saved; the phone copy is a bonus
        log(f"  Phone copy not written: {e}")
    return True


# ----------------------------------------------------------------------------- run modes
def page_age_minutes():
    return (time.time() - PAGE.stat().st_mtime) / 60 if PAGE.exists() else None


def load_state():
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state):
    try:
        STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")
    except OSError:
        pass


def take_lock():
    """Stop the 06:00 run and the log-on run from building at the same moment."""
    for _ in range(90):
        try:
            fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - LOCK.stat().st_mtime > 600:  # left behind by a crashed run
                    LOCK.unlink()
                    continue
            except OSError:
                pass
            time.sleep(2)
    return False


def open_page():
    webbrowser.open(PAGE.as_uri())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--open", action="store_true", help="open the page when done")
    ap.add_argument("--max-age", type=float, help="only rebuild if the page is older than this many minutes")
    ap.add_argument("--morning", action="store_true", help="scheduled-task mode")
    ap.add_argument("--no-ai", action="store_true", help="skip the local-AI summary")
    ap.add_argument("--rerender", action="store_true",
                    help="apply page_template.html to the stories already in the page, without fetching")
    ap.add_argument("--site", metavar="DIR",
                    help="build the web app into DIR (what GitHub runs); leaves the PC page alone")
    args = ap.parse_args()
    if args.site:
        return 0 if build_site(args.site) else 1
    if args.rerender:
        ok = rerender()
        if ok and args.open:
            open_page()
        return 0 if ok else 1
    if sys.stdout:
        try:
            sys.stdout.reconfigure(errors="replace")
        except Exception:
            pass

    max_age = 60 if args.morning else args.max_age
    if not take_lock():
        log("Another build is still running - giving up")
        return 1
    try:
        age = page_age_minutes()
        if max_age is None or age is None or age > max_age:
            tries = 3 if args.morning else 1
            for n in range(tries):
                if build(use_ai=not args.no_ai):
                    break
                if n + 1 < tries:
                    log("  Retrying in 60 s")
                    time.sleep(60)
        else:
            log(f"Page is {age:.0f} min old - not rebuilding")
    finally:
        try:
            LOCK.unlink()
        except OSError:
            pass

    if not PAGE.exists():
        return 1
    if args.morning:
        now = datetime.now(EAT)
        state = load_state()
        if state.get("last_opened") != now.strftime("%d/%m/%y") and 5 <= now.hour < 12:
            open_page()
            state["last_opened"] = now.strftime("%d/%m/%y")
            save_state(state)
    elif args.open:
        open_page()
    return 0


if __name__ == "__main__":
    sys.exit(main())
