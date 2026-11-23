#!/usr/bin/env python3
"""Read live Reddit through the background endpoints reddit.com's own site uses.

  reddit.py search "query" [--sub SUBREDDIT] [--sort top] [--t year] [--pages 2]
  reddit.py posts SUBREDDIT [--sort top|hot|new] [--t year] [--pages 2]
  reddit.py thread SUBREDDIT POST_ID            # or a full thread URL
No login, no key. Stdlib only. One request about every 1.2 s.
"""
import argparse, html, http.client, json, re, sys, time, urllib.parse, urllib.request
from html.parser import HTMLParser

BASE = "https://www.reddit.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/141.0 Safari/537.36"
PAUSE = 1.2
_last = [0.0]
CALLS = [0]


def get(path, post=None):
    """GET, or POST with a form-encoded body when post is a string."""
    wait = PAUSE - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    url = path if path.startswith("http") else BASE + path
    hdrs = {"User-Agent": UA, "Accept-Language": "en-US"}
    if post is not None:
        hdrs["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=post.encode() if post is not None else None, headers=hdrs)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                _last[0] = time.time(); CALLS[0] += 1
                return r.read().decode("utf8", "replace")
        except urllib.error.HTTPError as e:
            _last[0] = time.time(); CALLS[0] += 1
            if e.code == 429 and attempt < 2:
                time.sleep(10 * (attempt + 1)); continue
            if e.code == 404:
                raise SystemExit(f"HTTP 404 from {url}  (bad URL or ID, or the post was deleted; the route itself is fine)")
            raise SystemExit(f"HTTP {e.code} from {url}  (Reddit may have closed this route)")
    raise SystemExit("gave up")


def attrs_of(tag_text):
    return {k: html.unescape(v) for k, v in re.findall(r'([\w-]+)="([^"]*)"', tag_text)}


def text_of(fragment):
    fragment = re.sub(r"<br\s*/?>", "\n", fragment)
    fragment = re.sub(r"</p>|</li>", "\n", fragment)
    t = html.unescape(re.sub(r"<[^>]+>", "", fragment))
    t = re.sub(r"[ \t]+", " ", t)
    return re.sub(r"\n\s*\n+", "\n", t).strip()


class CommentParser(HTMLParser):
    """Collects <shreddit-comment> attributes plus the text of its slot=comment div."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.comments, self.partials = [], []
        self.stack, self.cur, self.depth, self.buf = [], None, 0, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "shreddit-comment":
            self.stack.append(a)
        elif tag == "faceplate-partial" and "/more-comments/" in (a.get("src") or ""):
            self.partials.append(a["src"])
        if self.cur is not None:
            if tag == "div": self.depth += 1
            if tag in ("p", "br", "li"): self.buf.append("\n")
        elif tag == "div" and a.get("slot") == "comment" and self.stack:
            self.cur, self.depth, self.buf = self.stack[-1], 1, []

    def handle_endtag(self, tag):
        if self.cur is not None and tag == "div":
            self.depth -= 1
            if self.depth == 0:
                c = dict(self.cur); c["body"] = re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", "".join(self.buf))).strip()
                self.comments.append(c); self.cur = None
        if tag == "shreddit-comment" and self.stack:
            top = self.stack.pop()
            if not any(x.get("thingid") == top.get("thingid") for x in self.comments):
                c = dict(top); c["body"] = "[no text: image, removed or deleted]"; self.comments.append(c)

    def handle_data(self, d):
        if self.cur is not None: self.buf.append(d)


def parse_comments(page):
    """Returns comments plus 'load more' requests as (path, form) pairs; the form carries Reddit's cursor."""
    p = CommentParser(); p.feed(page)
    more = []
    for src, inner in re.findall(r'<faceplate-partial[^>]*src="(/svc/shreddit/more-comments/[^"]+)"[^>]*>(.*?)</faceplate-partial>', page, re.S):
        form = {n: html.unescape(v) for n, v in re.findall(r'<input[^>]*name="([^"]+)"[^>]*value="([^"]*)"', inner)}
        more.append((html.unescape(src), urllib.parse.urlencode(form)))
    return p.comments, more


def parse_page(page):
    """Comments, 'load more' requests, and comments whose replies Reddit cut off ('N more replies' links)."""
    cs, more = parse_comments(page)
    cut = set(re.findall(r'/comment/(\w+)/[^"]*"[^>]*slot="more-comments-permalink"(?:(?!</a>).)*?noun="more_replies"', page, re.S))
    return cs, more, {"t1_" + c for c in cut}


MAX_NEST = 4  # Reddit's web view stops nesting at depth 4 and links out for deeper replies


SOURCE = ["live"]  # where thread comments came from: "live", "archive" or "rss"


def thread(sub, pid, max_calls=150):
    """Whole comment tree: first page, every 'load more' batch, and every reply chain deeper than Reddit nests.
    When Reddit blocks its comment pages for this network (HTTP 403, seen from cloud IPs since Nov 2026),
    the tree comes from the Arctic Shift archive instead."""
    try:
        get(f"/svc/shreddit/comments/r/{sub}/t3_{pid}")
    except SystemExit as e:
        if "HTTP 403" not in str(e): raise
        return thread_elsewhere(sub, pid)
    _last[0] = 0.0
    return thread_live(sub, pid, max_calls)


def _archive(url, timeout=60):
    """GET an Arctic Shift URL, retrying when it throttles or times out. Returns parsed JSON or {}."""
    for wait in (0, 5, 15):
        time.sleep(wait)
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout))
        except (urllib.error.HTTPError, OSError, ValueError, http.client.HTTPException):
            continue
        if d.get("data") is not None: return d
        if "many requests" not in str(d.get("error", "")).lower(): return d
    return {}


def thread_elsewhere(sub, pid):
    d = _archive(f"https://arctic-shift.photon-reddit.com/api/comments/tree?link_id={pid}&limit=9999", timeout=90)
    out = []

    def walk(node, depth):
        if node.get("kind") != "t1": return
        c = node["data"]
        par = c.get("parent_id") or ""
        row = {"thingid": "t1_" + c["id"], "parentid": par if par.startswith("t1_") else None, "depth": str(depth),
               "score": c.get("score"), "author": c.get("author"),
               "created": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(c.get("created_utc") or 0)),
               "body": html.unescape(c.get("body") or "").strip() or "[no text: image, removed or deleted]"}
        if c.get("is_submitter"): row["is-op"] = ""
        out.append(row)
        reps = c.get("replies")
        kids = reps["data"]["children"] if isinstance(reps, dict) else []
        for k in sorted(kids, key=lambda k: -(k.get("data", {}).get("score") or 0)):
            walk(k, depth + 1)

    for top in sorted(d.get("data") or [], key=lambda k: -(k.get("data", {}).get("score") or 0)):
        walk(top, 0)
    if out:
        SOURCE[0] = "archive"
        print("NOTE: Reddit blocked its comment pages for this network; comments come from the Arctic Shift archive "
              "(scores as archived, not live; newest comments may be missing).", file=sys.stderr)
        return out, 0
    # Too new for the archive. Reddit's RSS feeds ended on Nov 13, 2026, so there is no other logged-out source.
    print("NOTE: Reddit blocked its comment pages and the Arctic Shift archive doesn't have this thread yet "
          "(or timed out); retry in a few hours.", file=sys.stderr)
    return [], 0


def thread_live(sub, pid, max_calls=150):
    seen, out, done = set(), [], set()
    # queue items: (path, form or None, depth offset)
    queue = [(f"/svc/shreddit/comments/r/{sub}/t3_{pid}", None, 0)]
    expanded, cut_all = set(), set()
    calls = 0

    def run():
        nonlocal calls
        while queue and calls < max_calls:
            path, form, off = queue.pop(0)
            if (path, form) in done: continue
            done.add((path, form))
            cs, more, cut = parse_page(get(path, post=form)); calls += 1
            cut_all.update(cut)
            for c in cs:
                c["depth"] = str(int(c.get("depth", 0) or 0) + off)
                if c["thingid"] in seen: continue
                seen.add(c["thingid"]); out.append(c)
            queue.extend((s, f, off) for s, f in more)
            for c in out:   # chains deeper than Reddit nests
                d = int(c["depth"])
                if d >= MAX_NEST and (d - MAX_NEST) % MAX_NEST == 0 and c["thingid"] not in expanded:
                    expanded.add(c["thingid"])
                    queue.append((f"/svc/shreddit/comments/r/{sub}/t3_{pid}/{c['thingid']}", None, d))

    run()
    # Second pass: comments labelled "N more replies" whose replies never arrived.
    for _ in range(3):
        parents = {c.get("parentid") for c in out}
        todo = [c for c in out if c["thingid"] in cut_all and c["thingid"] not in parents and c["thingid"] not in expanded]
        if not todo: break
        for c in todo:
            expanded.add(c["thingid"])
            queue.append((f"/svc/shreddit/comments/r/{sub}/t3_{pid}/{c['thingid']}", None, int(c["depth"])))
        run()
    return out, len(queue)


def order_tree(comments):
    kids, roots = {}, []
    for c in comments:
        (kids.setdefault(c.get("parentid"), []) if c.get("parentid") else roots).append(c)
    ordered = []
    def walk(c):
        ordered.append(c)
        for k in kids.get(c["thingid"], []): walk(k)
    for r in roots: walk(r)
    orphans = [c for c in comments if c not in ordered]
    return ordered + orphans


def post_meta(sub, pid):
    """The post itself. Reddit has no single-post address that answers, so: the Arctic Shift archive
    (retrying when it throttles), then the subreddit's live 'new' feed for posts too fresh for the archive."""
    url = f"https://arctic-shift.photon-reddit.com/api/posts/ids?ids={pid}&fields=title,selftext,score,num_comments,created_utc,author,url"
    for wait in (0, 5, 15):
        time.sleep(wait)
        try:
            d = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=40))
            if d.get("data"):
                m = d["data"][0]; m["source"] = "archive"; return m
            if "many requests" not in str(d.get("error", "")).lower():
                break
        except Exception:
            pass
    try:
        for p in posts(sub, "new", None, 3):
            if p["id"] == pid:
                return {"title": p["title"], "selftext": p["body"] or p["link"], "score": p["score"],
                        "num_comments": p["comments"], "author": "", "source": "live new-posts feed"}
    except SystemExit:
        pass
    return None


def parse_search(page):
    res = []
    for m in re.finditer(r'id="search-post-title-(t3_\w+)" href="([^"]+)"[^>]*>(.*?)</a>(.*?)(?=id="search-post-title-|\Z)', page, re.S):
        tid, href, title, rest = m.groups()
        nums = re.findall(r'number="(\d+)"[^<]*</faceplate-number>\s*(votes?|comments?)', rest[:3000])
        n = {k.rstrip("s"): int(v) for v, k in nums}
        ts = re.findall(r'ts="([^"]+)"', page[max(0, m.start() - 4000):m.start()])
        sr = re.search(r"/r/([^/]+)/comments/", href)
        res.append({"id": tid[3:], "title": text_of(title), "sub": sr.group(1) if sr else "",
                    "votes": n.get("vote"), "comments": n.get("comment"),
                    "date": ts[-1][:10] if ts else "", "url": BASE + html.unescape(href)})
    nxt = re.search(r'src="(/svc/shreddit/(?:r/[^/]+/)?search/[^"]*cursor=[^"]+)"', page)
    return res, html.unescape(nxt.group(1)) if nxt else None


LOCAL_SORT = {"top": lambda r: -(r["votes"] or 0), "comments": lambda r: -(r["comments"] or 0),
              "new": lambda r: "".join(chr(255 - ord(ch)) for ch in r["date"])}


def search(q, sub=None, sort=None, t=None, pages=1):
    """Since Oct 2026 Reddit answers logged-out searches sorted by top/new/comments with 'no results'; only
    relevance works (the time window t still works). So for those sorts: fetch 3x the pages by relevance and sort here."""
    qs = {"q": q, "type": "link"}
    local = LOCAL_SORT.get(sort)
    if sort and not local: qs["sort"] = sort
    if local: pages *= 3
    if t: qs["t"] = t
    path = (f"/svc/shreddit/r/{sub}/search/" if sub else "/svc/shreddit/search/") + "?" + urllib.parse.urlencode(qs)
    out, ids = [], set()
    for _ in range(pages):
        try:
            page = get(path)
        except SystemExit as e:
            if "HTTP 403" not in str(e) or out: raise
            # Since Nov 2026 Reddit often answers logged-out search from cloud IPs with "blocked by network
            # security" while feeds and threads still work. Find the threads elsewhere instead.
            out = search_elsewhere(q, sub, t, 25 * pages)
            break
        res, nxt = parse_search(page)
        for r in res:
            if r["id"] not in ids: ids.add(r["id"]); out.append(r)
        if not nxt: break
        path = nxt
    if local:
        out.sort(key=local)
    return out


T_SECONDS = {"hour": 3600, "day": 86400, "week": 604800, "month": 2592000, "year": 31536000}


def search_elsewhere(q, sub, t, n):
    """Fallback when Reddit's own search refuses: the Arctic Shift archive for one subreddit (votes and comment
    counts as archived, usually lower than live), or You.com / Exa web search across all of Reddit."""
    print("NOTE: Reddit blocked its search for this network; results come from "
          + ("the Arctic Shift archive (votes as archived, not live)." if sub else "web search (You.com, then Exa; votes only when shown).")
          + " Threads still read live.", file=sys.stderr)
    after = int(time.time()) - T_SECONDS[t] if t in T_SECONDS else None
    out = []
    if sub:
        # A time window ("after") makes the archive time out, so ask for the newest 100 matches and filter here.
        qs = {"subreddit": sub, "query": q, "limit": 100, "sort": "desc",
              "fields": "id,title,subreddit,score,num_comments,created_utc"}
        url = "https://arctic-shift.photon-reddit.com/api/posts/search?" + urllib.parse.urlencode(qs)
        d = {}
        for wait in (0, 10, 30):
            time.sleep(wait)
            try:
                d = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60))
            except (urllib.error.HTTPError, OSError, ValueError):
                continue
            if d.get("data") is not None: break
        else:
            print(f"NOTE: the archive didn't answer ({d.get('error') or 'no reply'}); try again in a minute, "
                  "or drop --sub to search all of Reddit by web search.", file=sys.stderr)
        for p in d.get("data") or []:
            if after and p["created_utc"] < after: continue
            out.append({"id": p["id"], "title": p["title"], "sub": p["subreddit"], "votes": p.get("score"),
                        "comments": p.get("num_comments"),
                        "date": time.strftime("%Y-%m-%d", time.gmtime(p["created_utc"])),
                        "url": f"{BASE}/r/{p['subreddit']}/comments/{p['id']}/"})
        return out
    import os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import web
    hits = []  # (title, url, date, block text) from You.com, then Exa if You.com gives nothing
    try:
        for blk in re.split(r"\n(?=## )", web.you(q + " reddit")):
            m = re.match(r"## (.*)\n(\S+) \((\d{4}-\d\d-\d\d)?", blk)
            if m: hits.append((m.group(1), m.group(2), m.group(3) or "", blk))
    except Exception:
        pass
    if not any("/comments/" in h[1] for h in hits):
        try:
            for blk in re.split(r"\n(?=Title: )", web.exa(q + " site:reddit.com")):
                tm, um = re.search(r"Title: (.*)", blk), re.search(r"URL: (\S+)", blk)
                pm = re.search(r"Published: (\d{4}-\d\d-\d\d)", blk)
                if tm and um: hits.append((tm.group(1), um.group(1), pm.group(1) if pm else "", blk))
        except Exception:
            pass
    for title, url, date, blk in hits:
        m = re.match(r"https://(?:www\.|old\.)?reddit\.com(/r/([^/]+)/comments/(\w+)/\S*)", url)
        if not m or any(r["id"] == m.group(3) for r in out): continue
        title = re.sub(r"^r/\w+ on Reddit: | : r/\w+$", "", title).strip()
        pts = re.search(r"([\d,]+) points? · ([\d,]+) comments?", blk)
        out.append({"id": m.group(3), "title": title, "sub": m.group(2),
                    "votes": int(pts.group(1).replace(",", "")) if pts else None,
                    "comments": int(pts.group(2).replace(",", "")) if pts else None,
                    "date": date, "url": BASE + m.group(1)})
    recent = [r for r in out if not after or (r["date"] and time.mktime(time.strptime(r["date"], "%Y-%m-%d")) >= after)]
    if after and out and not recent:
        print(f"NOTE: none of the {len(out)} threads found are from the last {t}; showing them anyway.", file=sys.stderr)
        return out
    return recent


def parse_posts(page):
    out = []
    for a, inner in re.findall(r"<shreddit-post\s([^>]*)>(.*?)</shreddit-post>", page, re.S):
        d = attrs_of(a)
        if "is-ad" in a or "promoted" in a.split("post-title")[0]:
            continue
        body = ""
        i = inner.find('slot="text-body"')
        if i >= 0:
            seg = inner[i:]; body = text_of(seg[seg.find(">") + 1:])
        out.append({"id": d.get("id", "")[3:], "title": d.get("post-title", ""), "score": d.get("score"),
                    "comments": d.get("comment-count"), "date": d.get("created-timestamp", "")[:10],
                    "type": d.get("post-type"), "url": BASE + d.get("permalink", ""),
                    "link": d.get("content-href", ""), "body": body})
    nxt = re.search(r'src="(/svc/shreddit/community-more-posts/[^"]*after=[^"]+)"', page)
    return out, html.unescape(nxt.group(1)) if nxt else None


WINDOW = {"hour": 3600, "day": 86400, "week": 7 * 86400, "month": 30 * 86400, "year": 365 * 86400}


def posts_elsewhere(sub, sort, t, pages):
    """Fallback when Reddit blocks the feed pages for this network (its RSS feeds ended Nov 13, 2026): list the
    subreddit's posts from the Arctic Shift archive and rank them locally. top = highest archived score in the --t
    window (default day); new = newest first; hot = highest score in the last 24 hours. Busy subreddits post more
    than the request budget can cover, so the NOTE on stderr says how much of the window was read."""
    now = int(time.time())
    span = WINDOW.get((t or "").lower(), 86400) if sort == "top" else 86400
    if sort == "top" and (t or "").lower() == "all": span = 20 * 365 * 86400
    want, budget, t0 = 25 * pages, 12 * pages, time.time()
    fields = "id,title,score,num_comments,created_utc,selftext,url,post_hint"
    if sort != "new":
        # The archive times out on long oldest-first scans of busy subreddits, so split the window into slices
        # (each at least a day for top, 4 hours for hot) and read them round-robin, oldest first within each slice.
        n = max(1, min(budget, span // (86400 if sort == "top" else 4 * 3600)))
        edges = [now - span + span * i // n for i in range(n + 1)]
        slices = [[edges[i], edges[i + 1]] for i in range(n)]  # [cursor, end]
    else:
        slices = [[now - span, now]]
    rows, seen, done = [], set(), [False] * len(slices)
    while budget > 0 and time.time() - t0 < 60 * pages and False in done:
        for i, sl in enumerate(slices):
            if done[i] is not False or budget <= 0: continue
            budget -= 1
            qs = {"subreddit": sub, "limit": "auto", "fields": fields}
            if sort != "new": qs.update({"sort": "asc", "after": sl[0], "before": sl[1]})
            else: qs.update({"sort": "desc", "after": sl[0], "before": sl[1]})
            batch = _archive("https://arctic-shift.photon-reddit.com/api/posts/search?" + urllib.parse.urlencode(qs)).get("data")
            if batch is None: done[i] = None; continue  # archive timed out on this slice
            fresh = [x for x in batch if x["id"] not in seen]
            for x in fresh: seen.add(x["id"]); rows.append(x)
            if len(batch) < 100 or not fresh: done[i] = True; continue
            if sort != "new": sl[0] = batch[-1]["created_utc"]
            else: sl[1] = batch[-1]["created_utc"]
            if sort == "new" and len(rows) >= want: done[i] = True
            time.sleep(PAUSE)
    complete = all(x is True for x in done)
    if sort == "new": rows.sort(key=lambda x: -x["created_utc"])
    else: rows.sort(key=lambda x: -(x.get("score") or 0))
    out = []
    for a in rows[:want]:
        is_self = f"/comments/{a['id']}" in (a.get("url") or "")
        body = html.unescape(a.get("selftext") or "")
        out.append({"id": a["id"], "title": html.unescape(a.get("title") or ""), "score": a.get("score"),
                    "comments": a.get("num_comments"), "date": time.strftime("%Y-%m-%d", time.gmtime(a["created_utc"])),
                    "type": "text" if is_self else (a.get("post_hint") or "link"),
                    "url": f"{BASE}/r/{sub}/comments/{a['id']}/",
                    "link": "" if is_self else (a.get("url") or ""),
                    "body": "" if body in ("[removed]", "[deleted]") else body})
    if rows:
        lo, hi = min(x["created_utc"] for x in rows), max(x["created_utc"] for x in rows)
        span_txt = time.strftime("%Y-%m-%d %H:%M", time.gmtime(lo)) + " to " + time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(hi))
        cover = (f"the whole window ({span_txt})" if complete or sort == "new" else
                 f"part of the window ({span_txt}, read in {len(slices)} slices; the subreddit posts more than the request budget "
                 f"covers, so some top posts may be missing; --pages 3 reads more)")
    else:
        cover = "nothing (the archive returned no posts or timed out; retry after a minute)"
    how = {"top": "ranked by archived score", "new": "newest first", "hot": "approximated as top of the last 24 hours"}.get(sort, "ranked by archived score")
    print(f"NOTE: Reddit blocked its feed pages for this network and its RSS feeds are gone; posts come from the Arctic "
          f"Shift archive, {how}, with votes and comment counts as archived (usually below live). Read {len(rows)} "
          f"posts covering {cover}.", file=sys.stderr)
    return out


def posts(sub, sort="hot", t=None, pages=1):
    path = f"/svc/shreddit/community-more-posts/{sort}/?" + urllib.parse.urlencode({"name": sub, **({"t": t.upper()} if t else {})})
    out, ids = [], set()
    for _ in range(pages):
        try:
            page = get(path)
        except SystemExit as e:
            if "HTTP 403" not in str(e) or out: raise
            return posts_elsewhere(sub, sort, t, pages)
        res, nxt = parse_posts(page)
        for r in res:
            if r["id"] not in ids: ids.add(r["id"]); out.append(r)
        if not nxt: break
        path = nxt
    return out


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("search"); s.add_argument("q"); s.add_argument("--sub"); s.add_argument("--sort"); s.add_argument("--t"); s.add_argument("--pages", type=int, default=1)
    p = sp.add_parser("posts"); p.add_argument("sub"); p.add_argument("--sort", default="hot"); p.add_argument("--t"); p.add_argument("--pages", type=int, default=1); p.add_argument("--full", action="store_true")
    th = sp.add_parser("thread"); th.add_argument("sub_or_url"); th.add_argument("id", nargs="?"); th.add_argument("--max-calls", type=int, default=150); th.add_argument("--json", action="store_true")
    a = ap.parse_args()

    if a.cmd == "search":
        res = search(a.q, a.sub, a.sort, a.t, a.pages)
        if not res:
            print("0 RESULTS. If the query is common, Reddit may have changed its pages and this script can no longer read them.")
        for r in res:
            v, c = ("?" if r[k] is None else r[k] for k in ("votes", "comments"))
            print(f"{v} votes | {c} comments | {r['date']} | r/{r['sub']} | {r['title']} | {r['url']}")
    elif a.cmd == "posts":
        res = posts(a.sub, a.sort, a.t, a.pages)
        if not res:
            print("0 POSTS. Check the subreddit name; if it's right, Reddit may have changed its pages.")
        for r in res:
            print(f"\n## {r['title']}\n{r['score']} votes | {r['comments']} comments | {r['date']} | {r['type']} | {r['url']}")
            if r["body"]: print(r["body"] if a.full else r["body"][:400] + ("..." if len(r["body"]) > 400 else ""))
            elif r["link"]: print(r["link"])
    else:
        if a.id is None:
            m = re.search(r"/r/([^/]+)/comments/(\w+)", a.sub_or_url)
            if not m: raise SystemExit("give SUB ID or a thread URL")
            sub, pid = m.groups()
        else:
            sub, pid = a.sub_or_url, a.id
        cs, left = thread(sub, pid, a.max_calls)
        cs = order_tree(cs)
        meta = post_meta(sub, pid)
        if a.json:
            print(json.dumps({"post": meta, "comments": cs, "unfetched_batches": left}, ensure_ascii=False)); return
        if meta:
            by = f"by u/{meta['author']} | " if meta.get("author") else ""
            print(f"# {meta.get('title')}\n{by}post text from the {meta['source']}; comment count there: {meta.get('num_comments')}\n\n{meta.get('selftext','')}\n")
        else:
            slug = re.search(r"/comments/\w+/([^/?#]+)", a.sub_or_url)
            print(f"# POST TEXT UNAVAILABLE (archive missing or throttled, and not in the subreddit's 3 newest pages)\n"
                  f"Title from the link: {slug.group(1).replace('_', ' ') if slug else '(no title in link)'}\n")
        where = {"live": "live from Reddit", "archive": "from the Arctic Shift archive (Reddit blocked live reading)",
                 "rss": "from the thread's RSS feed (Reddit blocked live reading)"}[SOURCE[0]]
        print(f"--- {len(cs)} comments read {where}, {CALLS[0]} requests, {left} batches not fetched ---\n")
        if not cs and meta and str(meta.get("num_comments") or "0") not in ("0", "None"):
            print("0 COMMENTS READ, but the post has comments: Reddit may have changed its pages. Treat the live route as broken.\n")
        for c in cs:
            d = int(c.get("depth", 0) or 0)
            op = " [OP]" if "is-op" in c else ""
            print(f"{'    ' * d}- [{c.get('score')}] u/{c.get('author')}{op} ({c.get('created','')[:10]}): {c['body']}")


if __name__ == "__main__":
    main()