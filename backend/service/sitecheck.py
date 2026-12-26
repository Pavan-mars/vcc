"""Website check: can answer engines reach, read and trust the client's own site?

It reads robots.txt, the sitemap and a handful of pages, and reports what it found with the
evidence. It proposes fixes; it never changes the site. Findings are things a person can verify,
not a promise that fixing them earns a citation: Google says no special file or markup is required
for its AI features, so llms.txt is reported for information only.

The check fetches pages from a domain a user typed, so every request is held to that domain, to
public addresses and to small responses.
"""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import time
import urllib.robotparser
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

try:
    import certifi
    _CA = certifi.where()
except Exception:   # the system store is used when certifi is not installed
    _CA = None

AGENT = "AEO-site-check/1.0"
TIMEOUT, MAX_BYTES, MAX_REQUESTS, MAX_PAGES, MAX_LINKS, BUDGET = 6, 600_000, 24, 5, 8, 40
STALE_DAYS = 365

# (robots.txt token, what it serves, whether blocking it removes the site from live answers)
CRAWLERS = [
    ("OAI-SearchBot", "ChatGPT search", True), ("ChatGPT-User", "ChatGPT fetching a page for a user", True),
    ("PerplexityBot", "Perplexity", True), ("Claude-SearchBot", "Claude search", True),
    ("Googlebot", "Google Search and AI Overviews", True), ("Bingbot", "Bing and Microsoft Copilot", True),
    ("GPTBot", "OpenAI model training", False), ("ClaudeBot", "Anthropic model training", False),
    ("Google-Extended", "Gemini model training", False),
]


class Blocked(Exception):
    pass


class _Http(http.client.HTTPConnection):
    """Connects to the address that was checked, not to whatever the name resolves to next."""
    def __init__(self, host, ip, **kw):
        super().__init__(host, **kw)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class _Https(http.client.HTTPSConnection):
    def __init__(self, host, ip, **kw):
        super().__init__(host, context=ssl.create_default_context(cafile=_CA), **kw)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def clean_domain(value):
    host = re.sub(r"^[a-z]+://", "", str(value or "").strip().lower()).split("/")[0].split(":")[0].strip(".")
    return host[4:] if host.startswith("www.") else host


def _public_ip(host, wait=TIMEOUT):
    """The address to connect to. The lookup runs on a worker thread so it can be given up on:
    the system resolver takes no timeout of its own."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        infos = pool.submit(socket.getaddrinfo, host, None, proto=socket.IPPROTO_TCP).result(timeout=max(wait, 0.1))
    except FutureTimeout as exc:
        raise Blocked(f"{host} took too long to resolve") from exc
    except OSError as exc:
        raise Blocked(f"{host} does not resolve") from exc
    finally:
        pool.shutdown(wait=False)
    ips = [i[4][0] for i in infos]
    if not ips or not all(ipaddress.ip_address(ip.split("%")[0]).is_global for ip in ips):
        raise Blocked(f"{host} does not resolve to a public address")
    return ips[0]


class Fetcher:
    def __init__(self, domain):
        self.domain, self.count, self.started = domain, 0, time.time()
        self.error = None   # why the last get() returned nothing, in words for the report

    def left(self):
        """Seconds of the check's time budget still unspent."""
        return BUDGET - (time.time() - self.started)

    def allowed(self, url):
        try:
            parts = urlsplit(url)
            host, port = (parts.hostname or "").lower(), parts.port
        except ValueError:   # a malformed address (a bad port or bracketed host) is simply not followed
            return False
        return (parts.scheme in ("http", "https") and port in (None, 80, 443) and not parts.username
                and (host == self.domain or host.endswith("." + self.domain)))

    def _read(self, response):
        """The body, read in pieces so the time budget is checked while a slow site trickles data."""
        chunks, size = [], 0
        while size <= MAX_BYTES:
            if self.left() <= 0:
                raise TimeoutError("time budget reached")
            piece = response.read(min(16_384, MAX_BYTES + 1 - size))
            if not piece:
                break
            chunks.append(piece)
            size += len(piece)
        return b"".join(chunks)[:MAX_BYTES]

    def get(self, url, hops=3):
        """One page, following redirects that stay on the client's domain. Returns a dict, or
        None when no answer was obtained; self.error then says why, so a caller can tell a
        resource that is missing (an answer with a 404) from one that could not be reached."""
        self.error = None
        for _ in range(hops + 1):
            if not self.allowed(url):
                self.error = "the address is outside the client's domain"
                return None
            if self.count >= MAX_REQUESTS:
                self.error = f"the check's limit of {MAX_REQUESTS} requests was reached"
                return None
            if self.left() <= 0:
                self.error = f"the check's time budget of {BUDGET} seconds was reached"
                return None
            self.count += 1
            parts = urlsplit(url)
            try:
                ip = _public_ip(parts.hostname, min(TIMEOUT, self.left()))
                cls = _Https if parts.scheme == "https" else _Http
                # Each socket operation waits no longer than what is left of the budget.
                conn = cls(parts.hostname, ip, timeout=max(min(TIMEOUT, self.left()), 0.1))
                try:
                    conn.request("GET", (parts.path or "/") + ("?" + parts.query if parts.query else ""),
                                 headers={"User-Agent": AGENT, "Accept": "text/html,*/*;q=0.8"})
                    r = conn.getresponse()
                    body = self._read(r)
                    headers = {k.lower(): v for k, v in r.getheaders()}
                finally:
                    conn.close()
            except Blocked as exc:
                self.error = str(exc)
                return None
            except (OSError, http.client.HTTPException, ValueError) as exc:
                slow = isinstance(exc, (TimeoutError, socket.timeout))
                self.error = "the site did not answer in time" if slow else f"the request failed ({type(exc).__name__})"
                return None
            if r.status in (301, 302, 303, 307, 308) and headers.get("location"):
                try:
                    url = urljoin(url, headers["location"])
                except ValueError:
                    self.error = "the site redirected to a malformed address"
                    return None
                continue
            charset = re.search(r"charset=([\w-]+)", headers.get("content-type", ""))
            try:
                text = body.decode(charset.group(1) if charset else "utf-8", "replace")
            except LookupError:
                text = body.decode("utf-8", "replace")
            return {"url": url, "status": r.status, "headers": headers, "text": text}
        self.error = "too many redirects"
        return None


def _unreached(fid, area, title, fetch, url, pillar="Schema and markup"):
    """A finding for something that could not be read. It is not a fault of the site's set-up: the
    check has no answer either way, and says so."""
    return finding(fid, area, title, "info",
                   f"Not checked: {fetch.error or 'no answer was received'}. This says nothing about whether it exists.",
                   "Run the check again; if it keeps failing, confirm the site answers automated requests.", url, pillar)


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title, self.meta, self.canonical, self.h1, self.links, self.ld = "", {}, None, 0, [], []
        self.chars, self._skip, self._in, self._buf = 0, 0, None, []

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "noscript", "template"):
            self._skip += 1
            if tag == "script" and a.get("type", "").lower() == "application/ld+json":
                self._in, self._buf = "ld", []
        elif tag == "title":
            self._in, self._buf = "title", []
        elif tag == "meta":
            name = (a.get("name") or a.get("property") or "").lower()
            if name:
                self.meta[name] = a.get("content", "")
        elif tag == "link" and "canonical" in a.get("rel", "").lower():
            self.canonical = a.get("href")
        elif tag == "h1":
            self.h1 += 1
        elif tag == "a" and a.get("href"):
            self.links.append(a["href"])

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "template"):
            self._skip = max(0, self._skip - 1)
            if tag == "script" and self._in == "ld":
                self.ld.append("".join(self._buf))
                self._in = None
        elif tag == "title" and self._in == "title":
            self.title, self._in = " ".join("".join(self._buf).split()), None

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)
        elif not self._skip:
            self.chars += len(data.strip())


def _schema_types(blocks):
    """Types declared in the page's JSON-LD, and how many blocks do not parse."""
    types, broken = set(), 0

    def walk(node):
        if isinstance(node, dict):
            t = node.get("@type")
            for name in t if isinstance(t, list) else [t]:
                if isinstance(name, str):
                    types.add(name)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    for raw in blocks:
        try:
            walk(json.loads(raw))
        except ValueError:
            broken += 1
    return sorted(types), broken


def _age_days(value):
    """Days since an ISO date or an HTTP date, or None when it cannot be read."""
    if not value:
        return None
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", value.strip())
    try:
        if m:
            then = time.mktime((int(m.group(1)), int(m.group(2)), int(m.group(3)), 12, 0, 0, 0, 0, -1))
        else:
            from email.utils import parsedate_to_datetime
            then = parsedate_to_datetime(value).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None
    return max(0, int((time.time() - then) // 86400))


def finding(fid, area, title, status, detail, fix="", evidence="", pillar="Schema and markup"):
    return {"id": fid, "area": area, "title": title, "status": status, "detail": detail, "fix": fix,
            "evidence": evidence, "pillar": pillar}


def _robots(fetch, base, out):
    r = fetch.get(base + "/robots.txt")
    sitemaps = []
    if not r:
        out.append(_unreached("robots", "Crawler access", "robots.txt could not be read", fetch, base + "/robots.txt"))
        return sitemaps
    if r["status"] != 200 or "<html" in r["text"][:300].lower():
        out.append(finding("robots", "Crawler access", "robots.txt", "warn",
                           "No robots.txt was found, so every crawler is allowed by default.",
                           "Publish a robots.txt that names the sitemap, so the access policy is a decision and not an accident.",
                           base + "/robots.txt"))
        return sitemaps
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(r["text"].splitlines())
    sitemaps = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", r["text"])
    blocked_live = [f"{bot} ({what})" for bot, what, live in CRAWLERS if live and not rp.can_fetch(bot, base + "/")]
    blocked_train = [f"{bot} ({what})" for bot, what, live in CRAWLERS if not live and not rp.can_fetch(bot, base + "/")]
    if blocked_live:
        out.append(finding("robots-live", "Crawler access", "Answer engines blocked in robots.txt", "fail",
                           "These crawlers may not read the home page: " + "; ".join(blocked_live) + ".",
                           "Allow the crawlers of the engines the client wants to be named by. Access is set per crawler: one rule does not cover all of them.",
                           base + "/robots.txt"))
    else:
        out.append(finding("robots-live", "Crawler access", "Answer engines allowed in robots.txt", "pass",
                           "The crawlers that fetch pages for live answers may read the home page: "
                           + ", ".join(b for b, _, live in CRAWLERS if live) + ".", evidence=base + "/robots.txt"))
    if blocked_train:
        out.append(finding("robots-train", "Crawler access", "Model-training crawlers blocked", "info",
                           "Blocked: " + "; ".join(blocked_train) + ". This is a choice for the client to make. "
                           "It keeps pages out of model training; it does not by itself remove the site from live answers.",
                           evidence=base + "/robots.txt"))
    return sitemaps


def _sitemap(fetch, base, listed, out):
    urls, dates, seen, unreached = [], [], None, None
    for target in (listed or [base + "/sitemap.xml"])[:2]:
        r = fetch.get(target)
        if not r:
            unreached = unreached or (target, fetch.error)
            continue
        if r["status"] != 200:
            continue
        seen = target
        locs = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r["text"])
        if "<sitemapindex" in r["text"] and locs:   # an index: read its first child
            child = fetch.get(locs[0])
            if child and child["status"] == 200:
                r, locs = child, re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", child["text"])
        urls = [u for u in locs if fetch.allowed(u)]
        dates = [d for d in (_age_days(x) for x in re.findall(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", r["text"])) if d is not None]
        break
    if not seen and unreached:
        fetch.error = unreached[1]
        out.append(_unreached("sitemap", "Crawler access", "XML sitemap could not be read", fetch, unreached[0]))
        return urls
    if not seen:
        out.append(finding("sitemap", "Crawler access", "XML sitemap", "warn", "No XML sitemap was found.",
                           "Publish a sitemap and name it in robots.txt, so new and changed pages are found.",
                           base + "/sitemap.xml"))
        return urls
    out.append(finding("sitemap", "Crawler access", "XML sitemap", "pass",
                       f"Found, listing {len(urls)} page(s) on this domain.", evidence=seen))
    if dates:
        stale = sum(d > STALE_DAYS for d in dates)
        share = round(100 * stale / len(dates))
        out.append(finding("freshness-sitemap", "Freshness", "Pages changed in the last 12 months",
                           "warn" if share > 50 else "pass",
                           f"{len(dates) - stale} of {len(dates)} dated pages changed in the last 12 months; the newest change was {min(dates)} day(s) ago.",
                           "Review the oldest pages: update specifications, service areas and certifications, and retire what is obsolete." if share > 50 else "",
                           seen, pillar="Continuous monitoring"))
    else:
        out.append(finding("freshness-sitemap", "Freshness", "Change dates in the sitemap", "info",
                           "The sitemap carries no change dates, so freshness cannot be read from it.",
                           "Add lastmod dates that reflect real content changes.", seen, pillar="Continuous monitoring"))
    return urls


def _pick(urls, home):
    """A few pages worth reading: those a buyer's question is most likely to land on."""
    want = ("product", "service", "solution", "case", "about", "faq", "industr", "pricing")
    def page(u):   # the same page whatever the scheme or a trailing slash (callers pass only allowed URLs)
        parts = urlsplit(u)
        return ((parts.hostname or "").removeprefix("www."), parts.path.rstrip("/"))
    first = {}
    for u in urls:
        first.setdefault(page(u), u)
    first.pop(page(home), None)
    ranked = sorted(first.values(), key=lambda u: (not any(w in u.lower() for w in want), len(u)))
    return ranked[:MAX_PAGES - 1]


def _page(fetch, url, out, pages, is_home=False):
    r = fetch.get(url)
    label = urlsplit(url).path or "/"
    if not r:
        if is_home:
            out.append(finding("home", "Crawler access", "Home page reachable", "fail",
                               f"The home page could not be fetched: {fetch.error or 'no answer was received'}. "
                               "Nothing else could be checked.",
                               "Check that the site answers over HTTPS without a login or a bot challenge.", url))
        else:
            out.append(_unreached("unread:" + label, "Crawler access", f"{label} could not be read", fetch, url))
        return None
    if r["status"] != 200:
        out.append(finding("status:" + label, "Crawler access", f"Page returns {r['status']}", "fail",
                           f"{label} answered with HTTP {r['status']}.", "Fix or redirect the page, and remove it from the sitemap if it is gone.", url))
        return None
    p = _Page()
    try:
        p.feed(r["text"])
    except Exception:   # a malformed page is read as far as it parses
        pass
    types, broken = _schema_types(p.ld)
    robots_meta = (p.meta.get("robots", "") + " " + r["headers"].get("x-robots-tag", "")).lower()
    modified = p.meta.get("article:modified_time") or (re.search(r'"dateModified"\s*:\s*"([^"]+)"', r["text"]) or [None, None])[1] \
        or r["headers"].get("last-modified")
    page = {"url": r["url"], "path": label, "title": p.title, "description": p.meta.get("description", ""),
            "canonical": p.canonical, "h1": p.h1, "text_chars": p.chars, "schema": types, "schema_broken": broken,
            "noindex": "noindex" in robots_meta, "https": r["url"].startswith("https://"),
            "age_days": _age_days(modified), "links": p.links}
    pages.append(page)
    return page


def _page_findings(pages, out):
    def paths(test):
        return [p["path"] for p in pages if test(p)]

    def add(fid, area, title, bad, ok_detail, bad_detail, fix, pillar="Schema and markup", level="warn"):
        out.append(finding(fid, area, title, level if bad else "pass",
                           (bad_detail + " " + ", ".join(bad[:5])) if bad else ok_detail, fix if bad else "",
                           ", ".join(bad[:5]), pillar))
    add("noindex", "Crawler access", "Pages open to indexing", paths(lambda p: p["noindex"]),
        "None of the pages read carries a noindex instruction.", "Marked noindex, so engines are told to leave them out:",
        "Remove noindex from pages that should be found.", level="fail")
    add("https", "Crawler access", "Served over HTTPS", paths(lambda p: not p["https"]),
        "Every page read is served over HTTPS.", "Not served over HTTPS:", "Redirect HTTP to HTTPS.", level="fail")
    add("nojs", "Readable content", "Content readable without JavaScript", paths(lambda p: p["text_chars"] < 600),
        "Every page read carries its text in the HTML itself.",
        "Little or no text in the HTML as served (under 600 characters), which suggests the content is drawn by JavaScript:",
        "Render the main content on the server. Most AI crawlers read the HTML as served and do not run scripts.",
        pillar="Answer-first content", level="fail")
    add("title", "Readable content", "Page titles", paths(lambda p: not 10 <= len(p["title"]) <= 70),
        "Every page read has a title of a sensible length.", "Missing, very short or over 70 characters:",
        "Give each page a specific title that says what it answers.", pillar="Answer-first content")
    add("description", "Readable content", "Meta descriptions", paths(lambda p: not 50 <= len(p["description"]) <= 170),
        "Every page read has a description of a sensible length.", "Missing, or outside 50 to 170 characters:",
        "Write a description that states the page's answer in a sentence or two.", pillar="Answer-first content")
    add("h1", "Readable content", "One main heading per page", paths(lambda p: p["h1"] != 1),
        "Every page read has exactly one main heading.", "No main heading, or more than one:",
        "Use one h1 that states the page's subject.", pillar="Answer-first content")
    add("canonical", "Crawler access", "Canonical URLs", paths(lambda p: not p["canonical"]),
        "Every page read names its canonical URL.", "No canonical URL:",
        "Add a canonical link so duplicates are counted as one page.")
    add("schema-valid", "Structured data", "Structured data parses", paths(lambda p: p["schema_broken"]),
        "No broken structured data was found on the pages read.", "JSON-LD that does not parse:",
        "Fix the JSON-LD; a block that does not parse is ignored.", level="fail")
    home = pages[0]
    org = {"Organization", "Corporation", "LocalBusiness"} & set(home["schema"])
    out.append(finding("schema-org", "Structured data", "Organisation described on the home page", "pass" if org else "warn",
                       f"The home page declares {', '.join(sorted(org))}." if org else
                       "The home page declares no Organization structured data.",
                       "" if org else "Describe the company once, accurately: name, logo, address, the same profiles used everywhere else. "
                       "It helps engines tell the company from others with similar names; it does not earn a citation by itself.",
                       home["path"]))
    every = sorted({t for p in pages for t in p["schema"]})
    out.append(finding("schema-types", "Structured data", "Structured data types in use", "info",
                       ("Found: " + ", ".join(every[:12]) + ".") if every else "No structured data was found on the pages read.",
                       evidence=", ".join(p["path"] for p in pages)))
    aged = [p for p in pages if p["age_days"] is not None]
    old = [p["path"] for p in aged if p["age_days"] > STALE_DAYS]
    if aged:
        out.append(finding("freshness-pages", "Freshness", "Pages read are current", "warn" if old else "pass",
                           ("Last changed over 12 months ago: " + ", ".join(old[:5])) if old else
                           f"All {len(aged)} dated page(s) changed in the last 12 months.",
                           "Bring these pages up to date and show the date of the change." if old else "",
                           ", ".join(old[:5]), "Continuous monitoring"))


def _links(fetch, home, out):
    seen, broken, checked, unread = set(), [], 0, []
    for href in home["links"]:
        try:
            url = urljoin(home["url"], href).split("#")[0]
        except ValueError:   # a malformed link on the page is not followed
            continue
        if url in seen or not fetch.allowed(url) or url.rstrip("/") == home["url"].rstrip("/"):
            continue
        seen.add(url)
        if checked >= MAX_LINKS:
            break
        r = fetch.get(url)
        if r is None:
            unread.append(urlsplit(url).path or "/")
            continue
        checked += 1
        if r["status"] >= 400:
            broken.append(f"{urlsplit(url).path} ({r['status']})")
    if checked:
        out.append(finding("links", "Crawler access", "Links from the home page", "fail" if broken else "pass",
                           ("Broken: " + ", ".join(broken)) if broken else f"{checked} internal link(s) checked, none broken.",
                           "Fix or redirect the broken links." if broken else "", ", ".join(broken)))
    if unread:
        out.append(finding("links-unread", "Crawler access", "Links that could not be checked", "info",
                           f"{len(unread)} link(s) got no answer ({fetch.error or 'no answer was received'}): "
                           + ", ".join(unread[:5]) + ". They are not counted as broken.",
                           evidence=", ".join(unread[:5])))


def summarise(checks):
    return {s: sum(c["status"] == s for c in checks) for s in ("pass", "warn", "fail", "info")}


def run(domain):
    """Check a live site. Raises Blocked when the domain may not be fetched at all."""
    domain = clean_domain(domain)
    if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}", domain):
        raise Blocked("That is not a website domain")
    _public_ip(domain)
    fetch, out, pages = Fetcher(domain), [], []
    base = "https://" + domain
    home = _page(fetch, base + "/", out, pages, is_home=True)
    if home:
        base = "{0.scheme}://{0.netloc}".format(urlsplit(home["url"]))
        listed = _robots(fetch, base, out)
        for url in _pick(_sitemap(fetch, base, listed, out), home["url"]):
            _page(fetch, url, out, pages)
        _page_findings(pages, out)
        _links(fetch, home, out)
        r = fetch.get(base + "/llms.txt")
        has = bool(r and r["status"] == 200 and "<html" not in r["text"][:300].lower())
        out.append(finding("llms", "For information", "llms.txt", "info",
                           ("Present. " if has else "Not present. " if r else "Could not be read. ") + "Google says no special file is needed for its AI features, "
                           "and no engine has confirmed that it reads this one, so its absence is not a fault.",
                           evidence=base + "/llms.txt"))
    for p in pages:
        p.pop("links", None)
    return {"domain": domain, "mode": "live", "at": int(time.time()), "requests": fetch.count,
            "pages": pages, "checks": out, "summary": summarise(out),
            "note": f"Read robots.txt, the sitemap and {len(pages)} page(s) as a crawler would, without running scripts. "
                    "It is a sample of the site, not a full crawl."}


def illustrative(client):
    """Demo clients have no real website, so their check is a fixed example, marked as such."""
    d = clean_domain(client.get("domain") or "client.example")
    out = [
        finding("robots-live", "Crawler access", "Answer engines blocked in robots.txt", "fail",
                "These crawlers may not read the home page: PerplexityBot (Perplexity); OAI-SearchBot (ChatGPT search).",
                "Allow the crawlers of the engines the client wants to be named by. Access is set per crawler: one rule does not cover all of them.",
                f"https://{d}/robots.txt"),
        finding("sitemap", "Crawler access", "XML sitemap", "pass", "Found, listing 64 page(s) on this domain.",
                evidence=f"https://{d}/sitemap.xml"),
        finding("freshness-sitemap", "Freshness", "Pages changed in the last 12 months", "warn",
                "21 of 64 dated pages changed in the last 12 months; the newest change was 38 day(s) ago.",
                "Review the oldest pages: update specifications, service areas and certifications, and retire what is obsolete.",
                f"https://{d}/sitemap.xml", "Continuous monitoring"),
        finding("nojs", "Readable content", "Content readable without JavaScript", "fail",
                "Little or no text in the HTML as served (under 600 characters), which suggests the content is drawn by JavaScript: /case-studies",
                "Render the main content on the server. Most AI crawlers read the HTML as served and do not run scripts.",
                "/case-studies", "Answer-first content"),
        finding("description", "Readable content", "Meta descriptions", "warn",
                "Missing, or outside 50 to 170 characters: /services/line-retrofit, /about",
                "Write a description that states the page's answer in a sentence or two.",
                "/services/line-retrofit, /about", "Answer-first content"),
        finding("h1", "Readable content", "One main heading per page", "pass", "Every page read has exactly one main heading.",
                pillar="Answer-first content"),
        finding("schema-org", "Structured data", "Organisation described on the home page", "warn",
                "The home page declares no Organization structured data.",
                "Describe the company once, accurately: name, logo, address, the same profiles used everywhere else. "
                "It helps engines tell the company from others with similar names; it does not earn a citation by itself.", "/"),
        finding("schema-valid", "Structured data", "Structured data parses", "pass",
                "No broken structured data was found on the pages read."),
        finding("links", "Crawler access", "Links from the home page", "fail", "Broken: /resources/retrofit-guide (404)",
                "Fix or redirect the broken links.", "/resources/retrofit-guide (404)"),
        finding("llms", "For information", "llms.txt", "info",
                "Not present. Google says no special file is needed for its AI features, and no engine has confirmed "
                "that it reads this one, so its absence is not a fault.", evidence=f"https://{d}/llms.txt"),
    ]
    return {"domain": d, "mode": "illustrative", "at": int(time.time()), "requests": 0, "pages": [], "checks": out,
            "summary": summarise(out),
            "note": "An example for a demo client with no real website. Onboard a real brand to check a live site."}
