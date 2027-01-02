"""End-to-end tests for MinReader. Needs Python with feedparser, nh3, requests
and playwright, plus Chrome.

  python "Tests/Run Tests.py"            run everything
  python "Tests/Run Tests.py" phone      run only tests whose name contains "phone"

It builds a test copy of the site in a temporary folder (the same files the
workflow publishes), writes fake feeds (including harmful ones), runs
Fetch Feeds.py on them, starts Test Server.py, and drives Chrome at desktop
size and at 412px phone width. Screenshots go to Tests/Screenshots.
"""

import importlib.util
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
from email.utils import formatdate

from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
SHOTS = os.path.join(HERE, "Screenshots")
ONLY = sys.argv[1] if len(sys.argv) > 1 else ""
CHROME = shutil.which("google-chrome") or shutil.which("chrome") or None


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


PORT = free_port()
ORIGIN = f"http://127.0.0.1:{PORT}"
SITE_URL = ORIGIN + "/MinReader/"

# ---------- Fake feeds ----------

def rss(title, link, items):
    body = "".join(items)
    return f'<?xml version="1.0"?><rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>{title}</title><link>{link}</link>{body}</channel></rss>'


def item(title, link, hours_ago, html="", guid=None, extra=""):
    date = formatdate(time.time() - hours_ago * 3600)
    return (f"<item><title>{title}</title><link>{link}</link><guid>{guid or link}</guid><pubDate>{date}</pubDate>"
            f"<description><![CDATA[{html}]]></description>{extra}</item>")


def write_feeds(folder):
    os.makedirs(folder)
    cozy = [item(f"Cozy post {n}", f"https://cozy.example/post-{n}", n,
                 f'<p>Cozy text {n}. <a href="/relative-{n}">relative link</a></p><img src="{ORIGIN}/feeds/Photo.png?{n}">')
            for n in range(1, 6)]
    files = {
        "Cozy.xml": rss("Cozy Blog", "https://cozy.example/", cozy),
        "Garden.xml": rss("Garden Notes", "https://garden.example/", [
            item(f"Garden post {n}", f"https://garden.example/g{n}", 10 + n, f"<p>Garden text {n}</p>") for n in range(1, 4)]),
        "Big.xml": rss("Big Feed", "https://big.example/", [
            item(f"Big post {n}", f"https://big.example/b{n}", 20 + n / 10, f"<p>Big {n}</p>") for n in range(1, 151)]),
        "Evil.xml": rss("Evil Feed", "javascript:alert(1)", [
            item("Evil script post", "javascript:alert(document.cookie)", 2,
                 '<p onclick="alert(1)">Hi<script>alert(1)</script></p><a href="javascript:alert(2)">bad link</a>'
                 '<img src="javascript:alert(3)"><iframe src="https://evil.example"></iframe><style>body{display:none}</style>'
                 '<img srcset="javascript:alert(4) 1x, https://ok.example/a.jpg 2x">',
                 guid="evil-1",
                 extra='<media:thumbnail url="javascript:alert(5)"/><enclosure url="javascript:alert(6)" type="image/jpeg"/>'),
            item("Math: a &lt; b and c &gt; d", "https://evil.example/math", 3, "<p>Less than and more than.</p>", guid="evil-2"),
        ]),
        "Blocked.html": "<html><head><title>Making sure you're not a bot!</title></head><body>Checking…</body></html>",
        "Page.html": '<html><head><link rel="alternate" type="application/rss+xml" href="Garden2.xml"></head><body>Hi</body></html>',
        "Garden2.xml": rss("Found Through Page", "https://found.example/", [item("Found post", "https://found.example/1", 5, "<p>Found</p>")]),
    }
    for name, text in files.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8") as handle:
            handle.write(text)
    # A small striped photo for thumbnails, served locally.
    from PIL import Image
    photo = Image.new("RGB", (120, 120))
    for x in range(120):
        for y in range(120):
            photo.putpixel((x, y), (60 + x, 90 + (y // 20) * 25, 200 - x))
    photo.save(os.path.join(folder, "Photo.png"))


def published_files():
    """The files the workflow copies into the site, read from its cp line."""
    with open(os.path.join(REPO, ".github", "workflows", "Update Feeds.yml"), encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line.startswith("cp ") and "site/" in line and "-r" not in line:
                return [p for p in shlex.split(line)[1:] if p != "site/"]
    raise SystemExit("Couldn't find the workflow's cp line")


def build_site():
    site = tempfile.mkdtemp(prefix="minreader-site-")
    for name in published_files():
        shutil.copy(os.path.join(REPO, name), site)
    write_feeds(os.path.join(site, "_feeds"))
    feeds = [{"title": "", "url": f"{ORIGIN}/feeds/{n}"} for n in ("Cozy.xml", "Garden.xml", "Big.xml", "Evil.xml", "Page.html")]
    feeds.append({"title": "Broken Feed", "url": f"{ORIGIN}/feeds/Missing.xml"})
    feeds.append({"title": "Bot Check", "url": f"{ORIGIN}/feeds/Blocked.html"})
    with open(os.path.join(site, "Feeds.json"), "w", encoding="utf-8") as handle:
        json.dump({"feeds": feeds}, handle, indent=2)
    return site


# ---------- Test helpers ----------

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("  PASS  " if ok else "  FAIL  ") + name + ("" if ok else f"  ({detail})"), flush=True)


def api(path, data=None):
    req = urllib.request.Request(ORIGIN + "/_test/" + path, method="POST" if data is not None else "GET",
                                 data=json.dumps(data).encode() if data is not None else None)
    with urllib.request.urlopen(req) as res:
        return json.loads(res.read() or b"{}")


def remote_state():
    text = api("files").get("State.json")
    return json.loads(text) if text else {}


def wait_for(fn, timeout=12, every=0.25):
    end = time.time() + timeout
    while time.time() < end:
        try:
            value = fn()
            if value:
                return value
        except Exception:
            pass
        time.sleep(every)
    return fn()


INIT = """(() => {
  if (window.top !== window.self) return; // post frames are sandboxed and can't use localStorage
  if (!localStorage.getItem('reader-dev')) {
    localStorage.setItem('reader-dev', JSON.stringify({ owner: 'me', repo: 'MinReader', api: location.origin + '/api' }));
    const key = %s;
    if (key) localStorage.setItem('reader-token', key);
  }
})();"""


def new_context(browser, phone=False, key="good-key"):
    opts = dict(viewport={"width": 412, "height": 915}, device_scale_factor=2.625, is_mobile=True, has_touch=True) if phone \
        else dict(viewport={"width": 1400, "height": 900})
    ctx = browser.new_context(**opts)
    ctx.add_init_script(INIT % json.dumps(key))
    # Only the local server is reachable, like the real workspace (fonts and favicons fail quickly).
    ctx.route(re.compile(r"^https?://(?!127\.0\.0\.1)"), lambda route: route.abort())
    return ctx


def open_page(ctx, path=""):
    page = ctx.new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(SITE_URL + path)
    page.wait_for_selector(".post")
    return page


def row(page, title):
    return page.locator(".post", has=page.locator(".t", has_text=title)).first


def shot(page, name):
    os.makedirs(SHOTS, exist_ok=True)
    page.screenshot(path=os.path.join(SHOTS, name + ".png"))


def post_id(page, title):
    return row(page, title).get_attribute("data-id")


def touch_hold(page, locator, ms=650):
    box = locator.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    cdp = page.context.new_cdp_session(page)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    page.wait_for_timeout(ms)
    cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    cdp.detach()


# ---------- Python (Fetch Feeds.py) ----------

def test_python_build(site):
    data = json.load(open(os.path.join(site, "data", "index.json"), encoding="utf-8"))
    content = {}
    for name in os.listdir(os.path.join(site, "data", "content")):
        content.update(json.load(open(os.path.join(site, "data", "content", name), encoding="utf-8")))
    everything = json.dumps(data) + json.dumps(content)
    feeds = {f["title"]: f for f in data["feeds"]}
    check("python: every feed is listed", len(data["feeds"]) == 7, [f["title"] for f in data["feeds"]])
    check("python: no javascript: anywhere in the data", "javascript:" not in everything.lower())
    check("python: scripts, styles, iframes and event handlers are removed",
          not re.search(r"<script|<style|<iframe|onclick", everything, re.I))
    evil = next(p for p in data["posts"] if p["title"] == "Evil script post")
    check("python: harmful post link and image are dropped", evil["link"] == "" and evil["image"] == "", evil)
    check("python: harmful feed website falls back to the feed address", feeds["Evil Feed"]["site"].startswith(ORIGIN), feeds["Evil Feed"]["site"])
    check("python: srcset keeps only the web address", "https://ok.example/a.jpg 2x" in content[evil["id"]], content[evil["id"]])
    cozy = next(p for p in data["posts"] if p["title"] == "Cozy post 1")
    check("python: relative links become full addresses", "https://cozy.example/relative-1" in content[cozy["id"]])
    check("python: the feed image becomes the thumbnail", cozy["image"] == f"{ORIGIN}/feeds/Photo.png?1", cozy["image"])
    check("python: a title with < and > keeps its text", any(p["title"] == "Math: a < b and c > d" for p in data["posts"]),
          [p["title"] for p in data["posts"] if p["title"].startswith("Math")])
    check("python: a web page's advertised feed is found", "Found Through Page" in feeds)
    check("python: a missing feed shows an error", feeds["Broken Feed"]["error"].startswith("The website answered with error 404"), feeds["Broken Feed"]["error"])
    check("python: a bot check page says what it got", "web page (“Making sure you're not a bot!”) instead of a feed" in feeds["Bot Check"]["error"], feeds["Bot Check"]["error"])
    check("python: 150 posts kept from the big feed", sum(1 for p in data["posts"] if p["feed"] == feeds["Big Feed"]["id"]) == 150)


def test_python_rerun(site):
    """A second run keeps posts that dropped off a feed and keeps edited feed ids."""
    feeds_file = os.path.join(site, "Feeds.json")
    before = json.load(open(os.path.join(site, "data", "index.json"), encoding="utf-8"))
    garden = next(f for f in before["feeds"] if f["title"] == "Garden Notes")
    saved = open(feeds_file, encoding="utf-8").read()
    feeds = json.loads(saved)
    for f in feeds["feeds"]:
        if f["url"].endswith("Garden.xml"):
            f["id"], f["url"] = garden["id"], f"{ORIGIN}/feeds/Missing2.xml"
    json.dump(feeds, open(feeds_file, "w", encoding="utf-8"))
    subprocess.run([sys.executable, "-I", os.path.join(REPO, "Fetch Feeds.py")], cwd=site, check=True, capture_output=True)
    after = json.load(open(os.path.join(site, "data", "index.json"), encoding="utf-8"))
    kept = [p for p in after["posts"] if p["feed"] == garden["id"]]
    check("python: an edited feed keeps its id and its saved posts", len(kept) == 3, len(kept))
    open(feeds_file, "w", encoding="utf-8").write(saved)
    subprocess.run([sys.executable, "-I", os.path.join(REPO, "Fetch Feeds.py")], cwd=site, check=True, capture_output=True)


def fetch(folder):
    return subprocess.run([sys.executable, "-I", os.path.join(REPO, "Fetch Feeds.py")], cwd=folder, capture_output=True, text=True)


def test_python_odd_feeds(site):
    """Broken addresses, commas in image addresses, posts without dates, and a broken Feeds.json."""
    with open(os.path.join(site, "_feeds", "Odd.xml"), "w", encoding="utf-8") as handle:
        handle.write(rss("Odd Feed", "https://odd.example/", [
            item("Broken link post", "http://[link", 1, '<p>Text <a href="http://[link">bad</a><img src="http://[pic"></p>', guid="odd-1"),
            item("Comma image post", "https://odd.example/2", 2,
                 '<img src="https://odd.example/w_9,c_1/a.jpg" srcset="https://odd.example/w_1,c_1/a.jpg 1x,https://odd.example/w_2,c_1/a.jpg 2x, https://odd.example/w_3,c_1/a.jpg, /b.jpg 4x">'),
            item("Inline tags post", "https://odd.example/4", 3,
                 '<p>A <b>bold</b>, (<i>really</i>) <a href="/x">good</a> “<em>word</em>”.</p><p>Next</p><a href="/1">one</a><a href="/2">two</a>',
                 extra="<author>someone@odd.example (Some One)</author>"),
            "<item><title>Undated post</title><guid>odd-3</guid><description>No date</description></item>",
        ]))
    folder = tempfile.mkdtemp(prefix="minreader-odd-")
    index_file, feeds_file = os.path.join(folder, "data", "index.json"), os.path.join(folder, "Feeds.json")
    url = f"{ORIGIN}/feeds/Odd.xml"

    def write_feeds_file(text):
        with open(feeds_file, "w", encoding="utf-8") as handle:
            handle.write(text)

    def load():
        with open(index_file, encoding="utf-8") as handle:
            return json.load(handle)

    try:
        write_feeds_file(json.dumps({"feeds": [{"title": "", "url": url}, {"title": "", "url": f"{ORIGIN}/feeds/Cozy.xml"}]}))
        run = fetch(folder)
        check("python: a broken address in one post doesn't stop the update", run.returncode == 0, run.stderr[-300:])
        if run.returncode:
            return
        data = load()
        titles = {p["title"]: p for p in data["posts"]}
        check("python: that post is still listed, without the broken link", titles.get("Broken link post", {}).get("link") == "", titles.get("Broken link post"))
        inline = titles["Inline tags post"]
        check("python: a snippet has no stray spaces around bold words and links", inline["summary"] == "A bold, (really) good “word”. Next one two", inline["summary"])
        check("python: an author is a name, without the email address", inline["author"] == "Some One", inline["author"])
        pid = titles["Comma image post"]["id"]
        with open(os.path.join(folder, "data", "content", pid[:2] + ".json"), encoding="utf-8") as handle:
            body = json.load(handle)[pid]
        check("python: a post that's only a photo keeps it", "<img" in body and titles["Comma image post"]["image"] == "https://odd.example/w_9,c_1/a.jpg", body)
        srcset = re.search(r'srcset="([^"]*)"', body)
        check("python: image addresses with commas stay whole", srcset and srcset.group(1) ==
              "https://odd.example/w_1,c_1/a.jpg 1x, https://odd.example/w_2,c_1/a.jpg 2x, https://odd.example/w_3,c_1/a.jpg, https://odd.example/b.jpg 4x", body)

        # 31 days pass while the feed still lists its post without a date.
        old = int(time.time()) - 31 * 86400
        for post in data["posts"]:
            if post["title"] == "Undated post":
                post["date"] = old
                for seen in data.get("firstSeen", {}).values():
                    if post["id"] in seen:
                        seen[post["id"]] = old
        with open(index_file, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        fetch(folder)
        fetch(folder)
        check("python: an old post without a date doesn't come back as new", not any(p["title"] == "Undated post" for p in load()["posts"]))

        # The feed moves to a new address, then its old address is added again.
        fid = next(f["id"] for f in load()["feeds"] if f["url"] == url)
        write_feeds_file(json.dumps({"feeds": [{"title": "Moved", "url": f"{ORIGIN}/feeds/Garden.xml", "id": fid}, {"title": "Again", "url": url}]}))
        fetch(folder)
        ids = {f["title"]: f["id"] for f in load()["feeds"]}
        check("python: adding a moved feed's old address again gives it its own id", ids["Moved"] == fid and ids["Again"] != fid, ids)

        with open(index_file, encoding="utf-8") as handle:
            before = handle.read()
        write_feeds_file('{"feeds": [')
        run = fetch(folder)
        with open(index_file, encoding="utf-8") as handle:
            check("python: a broken Feeds.json stops the update and keeps the saved posts", run.returncode != 0 and handle.read() == before, run.returncode)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_python_lost_data(site):
    """With no saved data and the live site failing, the run stops instead of starting over empty."""
    spec = importlib.util.spec_from_file_location("fetch_feeds", os.path.join(REPO, "Fetch Feeds.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.DATA = os.path.join(site, "no-such-folder")
    os.environ["GITHUB_REPOSITORY"] = "me/MinReader"
    answer = {}

    def get(url, **_):
        response = module.requests.Response()
        response.status_code, response._content = answer["status"], b"<html>"
        return response
    real, module.requests.get = module.requests.get, get
    try:
        answer["status"] = 503
        try:
            stopped = module.load_previous() and False
        except module.requests.RequestException:
            stopped = True
        check("python: a failing live site stops the run instead of erasing the saved posts", stopped)
        answer["status"] = 404
        check("python: the very first run starts empty", module.load_previous()[0]["posts"] == [])
    finally:
        module.requests.get = real
        del os.environ["GITHUB_REPOSITORY"]


def test_python_version_stamp(site):
    """Open tabs reload when the version changes, so it only changes with the page's own files."""
    with open(os.path.join(REPO, ".github", "workflows", "Update Feeds.yml"), encoding="utf-8") as handle:
        block = re.search(r"name: Put the site together\n\s+run: \|\n(.*?)\n\n", handle.read(), re.S).group(1)

    def stamp(commit, extra=""):
        folder = tempfile.mkdtemp(prefix="minreader-stamp-")
        try:
            for name in published_files():
                shutil.copy(os.path.join(REPO, name), folder)
            os.makedirs(os.path.join(folder, "data"))
            with open(os.path.join(folder, "Reader.js"), "a", encoding="utf-8") as handle:
                handle.write(extra)
            subprocess.run(["bash", "-e", "-c", block], cwd=folder, check=True, env={**os.environ, "GITHUB_SHA": commit})
            with open(os.path.join(folder, "site", "index.html"), encoding="utf-8") as handle:
                return re.findall(r"Reader\.(?:css|js)\?v=([\w-]+)", handle.read())
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    first = stamp("a" * 40)
    check("python: the page's CSS and JS get a version", len(first) == 2 and "BUILD" not in first, first)
    check("python: saving reading progress doesn't look like a new version", stamp("b" * 40) == first)
    check("python: a changed page file does", stamp("a" * 40, "// changed") != first)


# ---------- Desktop ----------

def test_desktop_basics(browser):
    ctx = new_context(browser)
    page = open_page(ctx)
    check("desktop: tab title shows the unread count", re.fullmatch(r"\(\d+\) MinReader", page.title()), page.title())
    check("desktop: CSP is present", page.locator('meta[http-equiv="Content-Security-Policy"]').count() == 1)
    hrefs = page.evaluate("[...document.querySelectorAll('[href],[src]')].map(e => e.getAttribute('href') || e.getAttribute('src'))")
    check("desktop: no javascript: links on the page", not any(h and h.lower().startswith("javascript") for h in hrefs))
    check("desktop: Broken Feed shows a warning", page.locator('.feed-item:has-text("Broken Feed") .warn-dot').count() == 1)
    row(page, "Evil script post").click()
    check("desktop: Open original is off for a post with a harmful link", page.locator("#openBtn").get_attribute("aria-disabled") == "true")
    frame = page.locator("#readerFrame")
    check("desktop: post frame has no scripts allowed", "allow-scripts" not in (frame.get_attribute("sandbox") or "") and "allow-same-origin" not in (frame.get_attribute("sandbox") or ""))
    body = page.frame_locator("#readerFrame").locator("article").inner_html()
    check("desktop: post frame has no script or javascript:", "<script" not in body and "javascript:" not in body.lower())
    page.frame_locator("#readerFrame").locator("text=Hi").wait_for()
    page.wait_for_timeout(300)
    row(page, "Cozy post 1").hover()
    shot(page, "Desktop")
    check("desktop: no page errors", not page.errors, page.errors)
    ctx.close()


def test_desktop_open_and_save(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    pid = post_id(page, "Cozy post 2")
    row(page, "Cozy post 2").click()
    check("desktop: opening a post marks it read", page.evaluate(f"isRead('{pid}')"))
    check("desktop: post text shows in the frame", wait_for(lambda: page.frame_locator("#readerFrame").locator("text=Cozy text 2").count() == 1, 5))
    check("desktop: shows Saving… right after a change", "Saving" in page.locator("#syncStatus").inner_text())
    ok = wait_for(lambda: pid in remote_state().get("read", {}))
    check("desktop: read mark is saved to State.json", ok)
    wait_for(lambda: "All changes saved" in page.locator("#syncStatus").inner_text(), 5)
    check("desktop: shows All changes saved afterwards", "All changes saved" in page.locator("#syncStatus").inner_text())
    ctx.close()


def test_desktop_conflict_merge(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    a, b = post_id(page, "Garden post 1"), post_id(page, "Garden post 2")
    row(page, "Garden post 1").click()
    # Another device saves its own read mark first.
    api("set", {"path": "State.json", "text": json.dumps({"read": {b: 1}, "bookmarks": {}})})
    api("fail", {"statuses": [409]})
    ok = wait_for(lambda: a in remote_state().get("read", {}) and b in remote_state().get("read", {}))
    check("desktop: a save after a conflict keeps both devices' changes", ok, remote_state())
    check("desktop: the other device's read mark shows here too", wait_for(lambda: page.evaluate(f"isRead('{b}')"), 5))
    check("desktop: no false Couldn't save after a conflict", "Couldn" not in page.locator("#syncStatus").inner_text())
    ctx.close()


def test_desktop_save_errors(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    api("fail", {"statuses": [500]})
    row(page, "Cozy post 3").click()
    ok = wait_for(lambda: "Couldn’t save" in page.locator("#syncStatus").inner_text())
    check("desktop: a server error shows Couldn't save", ok, page.locator("#syncStatus").inner_text())
    page.evaluate("saveNow()")
    pid = post_id(page, "Cozy post 3")
    check("desktop: the retry saves it", wait_for(lambda: pid in remote_state().get("read", {})))
    ctx.close()
    ctx = new_context(browser, key="bad-key")
    page = open_page(ctx)
    check("desktop: a bad key shows The access key isn't working",
          wait_for(lambda: "isn’t working" in page.locator("#syncStatus").inner_text(), 5), page.locator("#syncStatus").inner_text())
    ctx.close()


def test_desktop_unread_rules(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    page.click('[data-view="unread"]')
    row(page, "Cozy post 4").click()
    check("desktop: a post opened in Unread stays listed", row(page, "Cozy post 4").count() == 1)
    row(page, "Cozy post 5").click()
    check("desktop: it still stays after opening another", row(page, "Cozy post 4").count() == 1)
    page.click('[data-view="all"]')
    page.click('[data-view="unread"]')
    check("desktop: opened posts leave Unread after going to another list", row(page, "Cozy post 4").count() == 0 and row(page, "Cozy post 5").count() == 0)
    thumb_row = row(page, "Cozy post 1")
    height = thumb_row.bounding_box()["height"]
    thumb_row.hover()
    acts, thumb = thumb_row.locator(".post-actions").bounding_box(), thumb_row.locator(".thumb").bounding_box()
    check("desktop: hover buttons don't change the post's height", abs(thumb_row.bounding_box()["height"] - height) < 0.5, (height, thumb_row.bounding_box()["height"]))
    check("desktop: hover buttons sit below the photo", acts["y"] >= thumb["y"] + thumb["height"], (acts, thumb))
    check("desktop: hover buttons have no box around them",
          thumb_row.locator(".post-actions").evaluate("e => getComputedStyle(e).backgroundColor === 'rgba(0, 0, 0, 0)' && getComputedStyle(e).boxShadow === 'none'"))
    r = row(page, "Garden post 3")
    r.hover()
    r.locator('[data-act="read"]').click()
    check("desktop: the check button removes the post right away", row(page, "Garden post 3").count() == 0)
    check("desktop: with an Undo toast", page.locator("#toastUndo").is_visible())
    page.click("#toastUndo")
    check("desktop: Undo puts it back", row(page, "Garden post 3").count() == 1)
    row(page, "Cozy post 1").click()
    check("desktop: an opened post stays in Unread", row(page, "Cozy post 1").count() == 1)
    before = page.evaluate("unreadCounts().get('')")
    page.click("#markAllBtn")
    check("desktop: Mark all as read also clears posts opened in Unread", row(page, "Cozy post 1").count() == 0)
    check("desktop: Mark all as read empties Unread", page.locator(".post").count() == 0 and "caught up" in page.locator("#postsEmpty").inner_text())
    check("desktop: tab title drops the count", page.title() == "MinReader", page.title())
    page.click("#toastUndo")
    check("desktop: Undo of Mark all as read brings them back", page.evaluate("unreadCounts().get('')") == before)
    check("desktop: and brings back the opened post too", row(page, "Cozy post 1").count() == 1)
    page.click('[data-view="all"]')
    page.click('[data-view="unread"]')
    row(page, "Cozy post 2").click()
    keep = post_id(page, "Cozy post 2")
    page.evaluate(f"change({{op: 'read', ids: postsForView().map(p => p.id).filter(id => id !== '{keep}')}}); renderAll()")
    check("desktop: with only opened posts left, Mark all as read stays on", page.locator("#markAllBtn").is_enabled() and row(page, "Cozy post 2").count() == 1)
    page.click("#markAllBtn")
    check("desktop: and clears them", page.locator(".post").count() == 0 and page.locator("#markAllBtn").is_disabled())
    ctx.close()


def test_desktop_bookmarks(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    pid = post_id(page, "Cozy post 1")
    row(page, "Cozy post 1").click()
    page.dblclick("#bookmarkBtn")
    page.wait_for_timeout(300)
    ops = page.evaluate("JSON.parse(localStorage.getItem('reader-pending')).filter(o => o.op === 'bookmark' || o.op === 'unbookmark').map(o => o.op)")
    check("desktop: a double click adds one bookmark and removes it once", ops in (["bookmark"], ["bookmark", "unbookmark"]), ops)
    if ops == ["bookmark", "unbookmark"]:
        page.click("#bookmarkBtn")
    check("desktop: Bookmarked label", "Bookmarked" in page.locator("#bookmarkBtn").inner_text())
    ok = wait_for(lambda: f"Bookmarks/{pid}.html" in api("files") and pid in remote_state().get("bookmarks", {}))
    check("desktop: bookmark text is saved to Bookmarks/", ok)
    check("desktop: saved text is the post", "Cozy text 1" in api("files").get(f"Bookmarks/{pid}.html", ""))
    page.click('[data-view="bookmarks"]')
    check("desktop: Bookmarks lists it", row(page, "Cozy post 1").count() == 1 and page.locator('[data-count="bookmarks"]').inner_text() == "1")
    wait_for(lambda: not page.evaluate("pending.length"), 8)
    page.click("#bookmarkBtn")
    check("desktop: removing it leaves the list", row(page, "Cozy post 1").count() == 0)
    page.click("#toastUndo")
    check("desktop: Undo puts it back", wait_for(lambda: row(page, "Cozy post 1").count() == 1, 4))
    ok = wait_for(lambda: not page.evaluate("pending.length") and f"Bookmarks/{pid}.html" in api("files"))
    check("desktop: after Undo the saved text is still there", ok and "Cozy text 1" in api("files").get(f"Bookmarks/{pid}.html", ""))
    check("desktop: nobody calls them starred", "starred" not in page.content().lower())
    ctx.close()


def test_desktop_sorting(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    names = lambda: page.eval_on_selector_all("#feedList .nm", "els => els.map(e => e.textContent)")
    start = names()
    check("desktop: feeds start A to Z", start == sorted(start, key=str.lower), start)
    first = page.locator("#feedList li").nth(0)
    third = page.locator("#feedList li").nth(2)
    a, c = first.bounding_box(), third.bounding_box()
    page.mouse.move(a["x"] + 60, a["y"] + a["height"] / 2)
    page.mouse.down()
    for step in range(1, 16):
        page.mouse.move(a["x"] + 60, a["y"] + a["height"] / 2 + (c["y"] - a["y"] + 10) * step / 15)
        page.wait_for_timeout(16)
    page.mouse.up()
    moved = names()
    check("desktop: dragging a feed moves it", moved[2] == start[0], moved)
    check("desktop: dragging switches to Custom", page.evaluate("state.feedSort") == "custom")
    check("desktop: a drag doesn't open the feed", page.evaluate("view") == "all")
    ok = wait_for(lambda: remote_state().get("feedSort") == "custom" and len(remote_state().get("feedOrder", [])) == 7)
    check("desktop: custom order is saved", ok, remote_state().get("feedOrder"))
    page.click("#sortBtn")
    page.click('.dir[data-sort="za"]')
    check("desktop: sort menu stays open after picking", page.locator("#menu").is_visible())
    check("desktop: Name Z to A sorts the feeds", names() == sorted(start, key=str.lower, reverse=True), names())
    page.keyboard.press("Escape")
    ctx.close()


def test_desktop_feed_editing(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    page.click("#addFeedBtn")
    for bad in ("http://not a site", "nonsense", "https://"):
        page.fill("#feedUrl", bad)
        page.click("#modalActions .primary")
        page.wait_for_timeout(100)
        check(f"desktop: “{bad}” isn't taken as an address", "doesn’t look like" in page.locator("#feedError").inner_text() and page.locator("#modal.show").count() == 1)
        if not page.locator("#modal.show").count():
            page.click("#addFeedBtn")
    page.fill("#feedUrl", "example.org/feed")
    page.click("#modalActions .primary")
    page.wait_for_selector("#modal.show", state="detached")
    feeds = json.loads(api("files")["Feeds.json"])["feeds"]
    check("desktop: Add feed writes Feeds.json", any(f["url"] == "https://example.org/feed" for f in feeds))
    check("desktop: the new feed shows as adding…", page.locator('#feedList .count:has-text("adding")').count() == 1)
    page.click("#addFeedBtn")
    page.fill("#feedUrl", "https://example.org/feed")
    page.press("#feedUrl", "Enter")
    check("desktop: adding it again says it's already listed", wait_for(lambda: "already" in page.locator("#feedError").inner_text(), 4))
    page.keyboard.press("Escape")
    page.click('.feed-item:has-text("Garden Notes")')
    page.click("#moreFeedBtn")
    page.click('.menu-item:has-text("Rename")')
    page.fill("#editName", "My Garden")
    page.click("#modalActions .primary")
    page.wait_for_selector("#modal.show", state="detached")
    check("desktop: rename shows right away", page.locator("#viewTitle").inner_text() == "My Garden")
    feeds = json.loads(api("files")["Feeds.json"])["feeds"]
    check("desktop: rename is written to Feeds.json", any(f["title"] == "My Garden" for f in feeds))
    page.click("#moreFeedBtn")
    page.click('.menu-item:has-text("Remove feed")')
    page.click("#modalActions .danger")
    page.wait_for_selector("#modal.show", state="detached")
    feeds = json.loads(api("files")["Feeds.json"])["feeds"]
    check("desktop: Remove feed takes it out of Feeds.json", not any(f["url"].endswith("Garden.xml") for f in feeds))
    check("desktop: and out of the list", page.locator('.feed-item:has-text("My Garden")').count() == 0 and page.evaluate("view") == "all")
    ctx.close()


def test_desktop_keyboard(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    page.click('[data-view="all"]')
    first = page.locator(".post").first
    check("desktop: post rows can take keyboard focus", first.get_attribute("tabindex") == "0")
    first.focus()
    page.keyboard.press("ArrowDown")
    second_id = page.locator(".post").nth(1).get_attribute("data-id")
    check("desktop: Down arrow moves to the next post", page.evaluate("document.activeElement.dataset.id") == second_id)
    page.keyboard.press("Enter")
    check("desktop: Enter opens the focused post", page.evaluate("current && current.id") == second_id)
    check("desktop: quick actions show for the focused post", page.locator(".post").nth(1).locator(".post-actions").is_visible())
    page.keyboard.press("Space")
    check("desktop: Space on a post doesn't scroll away or break", page.evaluate("current && current.id") == second_id)
    page.locator(".post").nth(1).focus()
    page.keyboard.press("Shift+F10")
    check("desktop: the menu key opens the post menu", page.locator("#menu").is_visible())
    check("desktop: and focuses its first item", page.evaluate("document.activeElement.classList.contains('menu-item')"))
    page.keyboard.press("ArrowDown")
    check("desktop: arrows move through the menu", page.evaluate("document.activeElement === document.querySelectorAll('#menu .menu-item')[1]"))
    page.keyboard.press("Escape")
    check("desktop: Escape closes the menu and returns focus", not page.locator("#menu").is_visible() and page.evaluate("document.activeElement.dataset.id") == second_id)
    page.focus('.feed-item:has-text("Cozy Blog")')
    page.keyboard.press("Shift+F10")
    check("desktop: the menu key opens a feed's menu", page.locator('#menu .menu-item:has-text("Rename")').is_visible())
    page.keyboard.press("Escape")
    page.keyboard.press("Tab")
    check("desktop: Tab goes from feed to feed", page.evaluate("document.activeElement.classList.contains('feed-item')"))
    page.click("#addFeedBtn")
    page.wait_for_timeout(120)
    check("desktop: a dialog keeps focus inside it", page.evaluate("document.querySelector('#layout').inert"))
    page.keyboard.press("Escape")
    check("desktop: closing the dialog gives focus back", page.evaluate("document.activeElement.id") == "addFeedBtn" and not page.evaluate("document.querySelector('#layout').inert"))
    ctx.close()


def test_desktop_screen_reader(browser):
    """Focus and names that only keyboards and screen readers notice."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    page.focus('.feed-item:has-text("Cozy Blog")')
    page.keyboard.press("Enter")
    check("reader: opening a feed with the keyboard keeps focus on it", page.evaluate("document.activeElement.textContent.includes('Cozy Blog')"))
    check("reader: the open feed is marked as the current one", "Cozy Blog" in page.locator('[aria-current="true"]').first.inner_text() and page.locator('[aria-current="true"]').count() == 1)
    row(page, "Cozy post 1").click()
    page.set_viewport_size({"width": 830, "height": 700})
    check("reader: Open original keeps its name when only its icon shows",
          not page.locator("#openBtn .short").is_visible() and page.get_by_role("link", name="Open original").count() == 1)
    page.click("#sortBtn")
    check("reader: the sort menu says what's picked", page.get_by_role("menuitemradio", name="Name", exact=True).get_attribute("aria-checked") == "true")
    ctx.close()


def test_phone_menu_width(browser):
    """A menu isn't squeezed by where the last one was."""
    api("reset", {})
    ctx = new_context(browser, phone=True)
    page = open_page(ctx)
    page.evaluate("showPane('feeds')")
    page.locator("#sortBtn").tap()
    page.evaluate("closeMenu(); setView('feed:' + index.feeds[0].id)")
    page.locator("#moreFeedBtn").tap()
    height = page.locator('.menu-item:has-text("Rename")').bounding_box()["height"]
    check("phone: menu items fit on one line", height < 55, height)
    ctx.close()


def test_phone_long_author(browser):
    api("reset", {})
    ctx = new_context(browser, phone=True)
    page = open_page(ctx)
    page.set_viewport_size({"width": 320, "height": 568})
    page.evaluate("index.posts[0].author = 'someone@averyveryveryverylongwebsitename.example'; openPost(index.posts[0].id)")
    page.wait_for_timeout(600)
    wide = page.frames[1].evaluate("document.documentElement.scrollWidth - innerWidth")
    check("phone: a long author name doesn't make the post scroll sideways", wide <= 0, wide)
    ctx.close()


def test_desktop_light_checks(browser):
    """Checks for news download nothing when nothing changed, and an old answer from GitHub is ignored."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    pid = post_id(page, "Cozy post 1")
    page.evaluate("loadState()")
    row(page, "Cozy post 1").click()
    wait_for(lambda: pid in remote_state().get("read", {}) and not page.evaluate("saving"))
    before = json.dumps(remote_state())
    row(page, "Cozy post 2").click()
    second = post_id(page, "Cozy post 2")
    wait_for(lambda: second in remote_state().get("read", {}) and not page.evaluate("saving"))
    text = api("files")["State.json"]
    api("stale", {"file": ["State.json", json.dumps(json.loads(before), separators=(",", ":"))]})
    page.evaluate("loadState()")
    page.wait_for_timeout(500)
    check("light: right after a save, GitHub's older copy doesn't undo it", page.evaluate(f"isRead('{second}')"))
    api("stale", {"file": []})
    sent = api("sent")
    page.evaluate("Promise.all([loadState(), loadPosts()]).then(() => Promise.all([loadState(), loadPosts()]))")
    now = api("sent")
    check("light: unchanged progress isn't downloaded again", now["State.json"] == sent["State.json"], (sent, now))
    check("light: unchanged posts aren't either", now["data/index.json"] == sent["data/index.json"], (sent, now))
    state = json.loads(text)
    third = post_id(page, "Cozy post 3")
    state["read"][third] = 1
    api("set", {"path": "State.json", "text": json.dumps(state)})
    page.evaluate("loadState()")
    check("light: another device's change still comes in", wait_for(lambda: page.evaluate(f"isRead('{third}')"), 4))
    page.evaluate("change({ op: 'unread', ids: ['%s'] }); saveNow()" % third)
    wait_for(lambda: third not in remote_state().get("read", {}) and not page.evaluate("saving"))
    page.evaluate("change({ op: 'read', ids: ['%s'], t: 1 }); saveNow()" % third)
    wait_for(lambda: third in remote_state().get("read", {}) and not page.evaluate("saving"))
    page.evaluate("loadState()")
    check("light: marking something back and forth ends up right", page.evaluate(f"isRead('{third}')"))
    ctx.close()


def test_desktop_bookmark_offline(browser):
    """A bookmark made while the post's text can't load gets its text later."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    pid = post_id(page, "Cozy post 2")
    broken = re.compile(r"/data/content/|/api/")
    page.route(broken, lambda route: route.abort())
    row(page, "Cozy post 2").hover()
    row(page, "Cozy post 2").locator('[data-act="bookmark"]').click()
    check("offline: the bookmark is added", wait_for(lambda: page.evaluate(f"!!state.bookmarks['{pid}']"), 4))
    wait_for(lambda: page.evaluate("syncStatus") == "error", 8)
    page.unroute(broken)
    page.reload()  # its queue is saved before the posts have loaded
    check("offline: its text is saved once the connection is back",
          wait_for(lambda: "Cozy text 2" in api("files").get(f"Bookmarks/{pid}.html", ""), 10), api("files").get(f"Bookmarks/{pid}.html"))
    ctx.close()


def test_desktop_two_tabs(browser):
    api("reset", {})
    ctx = new_context(browser)
    offline = lambda route: route.abort()
    a = open_page(ctx)
    b = open_page(ctx)
    for p in (a, b):
        p.route("**/api/**", offline)
    id1, id2 = post_id(a, "Cozy post 1"), post_id(b, "Cozy post 2")
    row(a, "Cozy post 1").click()
    row(b, "Cozy post 2").click()
    a.wait_for_timeout(300)
    stored = a.evaluate("JSON.parse(localStorage.getItem('reader-pending')).flatMap(o => o.ids || [])")
    check("desktop: two tabs both keep their queued changes", id1 in stored and id2 in stored, stored)
    check("desktop: each tab shows the other tab's change", wait_for(lambda: a.evaluate(f"isRead('{id2}')") and b.evaluate(f"isRead('{id1}')"), 4))
    a.close()
    b.close()
    c = open_page(ctx)
    ok = wait_for(lambda: id1 in remote_state().get("read", {}) and id2 in remote_state().get("read", {}))
    check("desktop: a later tab saves both", ok, remote_state().get("read"))
    ctx.close()


def test_desktop_misc(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    page.click('.feed-item:has-text("Big Feed")')
    check("desktop: long lists draw 100 posts at first", page.locator(".post").count() == 100)
    page.locator("#postScroll").evaluate("el => el.scrollTop = el.scrollHeight")
    check("desktop: and more while scrolling", wait_for(lambda: page.locator(".post").count() == 150, 4))
    # Column widths
    g = page.locator('.gutter[data-col="w1"]').bounding_box()
    page.mouse.move(g["x"] + 5, g["y"] + 200)
    page.mouse.down()
    page.mouse.move(g["x"] + 85, g["y"] + 200, steps=5)
    page.mouse.up()
    w = page.evaluate("JSON.parse(localStorage.getItem('reader-widths')).w1")
    check("desktop: dragging the gap saves a wider feed column", w and w > 300, w)
    page.set_viewport_size({"width": 1000, "height": 800})
    page.wait_for_timeout(100)
    read_w = page.locator(".read-col").bounding_box()["width"]
    check("desktop: saved widths shrink to fit a smaller window", read_w >= 378, read_w)
    page.set_viewport_size({"width": 1400, "height": 900})
    page.dblclick('.gutter[data-col="w1"]')
    check("desktop: double-click resets widths", page.evaluate("localStorage.getItem('reader-widths')") == "{}")
    # A big State.json still loads.
    pid = post_id(page, "Big post 1")
    big = {"read": {pid: 1, **{f"x{n:07d}": 1 for n in range(70000)}}, "bookmarks": {}}
    api("set", {"path": "State.json", "text": json.dumps(big)})
    page.evaluate("loadState()")
    check("desktop: State.json over 1 MB still loads", wait_for(lambda: page.evaluate(f"isRead('{pid}')"), 5))
    ctx.close()
    # Refuses to run inside a frame.
    ctx = new_context(browser)
    page = ctx.new_page()
    page.goto(ORIGIN + "/feeds/Page.html")
    page.set_content(f'<iframe src="{SITE_URL}" width="800" height="600"></iframe>')
    page.wait_for_timeout(1500)
    inner = page.frames[1]
    check("desktop: refuses to run inside a frame", inner.evaluate("document.querySelectorAll('.post').length") == 0)
    ctx.close()


def test_desktop_installable(browser):
    # Chrome won't install from an incognito window, so this uses a normal profile.
    profile = tempfile.mkdtemp(prefix="minreader-profile-")
    ctx = browser.browser_type.launch_persistent_context(profile, executable_path=CHROME, viewport={"width": 1400, "height": 900})
    ctx.add_init_script(INIT % json.dumps("good-key"))
    ctx.route(re.compile(r"^https?://(?!127\.0\.0\.1)"), lambda route: route.abort())
    page = open_page(ctx)
    page.wait_for_timeout(1500)  # lets the service worker start
    cdp = ctx.new_cdp_session(page)
    errors = cdp.send("Page.getInstallabilityErrors")["installabilityErrors"]
    check("desktop: Chrome says it can be installed", not errors, errors)
    manifest = cdp.send("Page.getAppManifest")
    check("desktop: the manifest has no errors", not manifest.get("errors"), manifest.get("errors"))
    data = json.loads(manifest["data"])
    maskable = [i for i in data["icons"] if "maskable" in i.get("purpose", "")]
    check("desktop: the maskable icon is its own file", maskable and all(i["src"].split("?")[0] not in ("Icon-512.png", "Icon-192.png") for i in maskable), maskable)
    for icon in data["icons"]:
        res = page.request.get(SITE_URL + icon["src"])
        check(f"desktop: icon {icon['src']} is published", res.ok)
    ctx.close()
    shutil.rmtree(profile, ignore_errors=True)


def test_desktop_auto_update(browser):
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    page.wait_for_timeout(2500)
    check("desktop: fresh posts don't start an update", api("log")["dispatches"] == [], api("log")["dispatches"])
    ctx.close()

    def old_index(route):
        data = json.loads(route.fetch().text())
        data["updated"] -= 3600  # an hour old, like after GitHub skipped its runs
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))

    ctx = new_context(browser)
    ctx.route("**/data/index.json*", old_index)
    page = open_page(ctx)
    check("desktop: hour-old posts start an update on their own", wait_for(lambda: len(api("log")["dispatches"]) == 1, 6), api("log")["dispatches"])
    check("desktop: and it's quiet about it", page.locator("#toast").is_hidden())
    check("desktop: the refresh button spins meanwhile", "spinning" in (page.locator("#refreshBtn").get_attribute("class") or ""))
    check("desktop: and it says it's checking instead of showing the old time", page.locator("#updated").inner_text() == "Checking for new posts…", page.locator("#updated").inner_text())
    page.wait_for_timeout(3000)
    page.evaluate("loadPosts()")
    page.wait_for_timeout(1000)
    check("desktop: it doesn't start another one right away", len(api("log")["dispatches"]) == 1, api("log")["dispatches"])
    page.reload()
    page.wait_for_selector(".post")
    other = open_page(ctx)
    other.wait_for_timeout(1000)
    check("desktop: neither do a reload or a second tab", len(api("log")["dispatches"]) == 1, api("log")["dispatches"])
    ctx.close()


def test_desktop_every_width(browser):
    """Nothing in the top bars is cut off or overlaps at any window width, with default and dragged columns."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    row(page, "Cozy post 1").click()
    page.click("#bookmarkBtn")
    wait_for(lambda: "Bookmarked" in page.locator("#bookmarkBtn").inner_text(), 5)
    page.evaluate("""() => {
      window.problems = (width) => {
        const found = [], shown = (e) => e.getBoundingClientRect().width && getComputedStyle(e).visibility !== 'hidden';
        for (const pane of width > 800 ? ['post'] : ['feeds', 'posts', 'post']) {
          $('#layout').dataset.pane = pane;
          for (const col of [...document.querySelectorAll('.col')].filter(shown)) {
            const edge = col.getBoundingClientRect().right;
            for (const e of col.querySelectorAll('button, .btn, h2')) if (shown(e) && e.getBoundingClientRect().right > edge - 4) found.push(`${width}: ${e.id || e.className} is cut off`);
            const text = col.querySelector('.head-text');
            if (text && shown(text) && text.clientWidth < 90) found.push(`${width}: the list's name has ${text.clientWidth}px`);
          }
        }
        return found;
      };
    }""")
    for widths in ({}, {"w1": 480, "w2": 760}, {"w1": 180, "w2": 260}):
        page.evaluate("(w) => { widths = w; view = 'feed:' + index.feeds[0].id; index.feeds[0].title = 'What The Fuck Just Happened Today?'; renderAll(); }", widths)
        found = []
        for width in range(320, 1941, 12):
            page.set_viewport_size({"width": width, "height": 800})
            page.evaluate("applyWidths()")
            found += page.evaluate("problems(innerWidth)")
        check(f"desktop: nothing is cut off from 320 to 1940 wide, columns {widths or 'as they come'}", not found, found[:6])
    page.set_viewport_size({"width": 1000, "height": 800})
    page.evaluate("widths = {}; applyWidths()")
    check("desktop: a long feed name shows whole", page.locator("#viewTitle").evaluate("h => h.scrollHeight <= h.clientHeight + 3")) # Young Serif reaches 2px past its line
    ctx.close()


def test_desktop_feed_dots(browser):
    """The three dots that show on hover never sit on the feed's name, and hovering doesn't move the name."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    names = [f["title"] for f in json.load(open(os.path.join(REPO, "Feeds.json"), encoding="utf-8"))["feeds"] if f["title"]]
    # The text's own lines, since the name's box is wider than its text.
    measure = """(li) => {
      const name = li.querySelector('.nm'), range = document.createRange();
      range.selectNodeContents(name);
      const dots = li.querySelector('.row-more').getBoundingClientRect();
      return { text: Math.max(...[...range.getClientRects()].map(r => r.right)), dots: dots.width && dots.left, cut: name.scrollHeight > name.clientHeight + 1 };
    }"""
    for width in (1400, 1000):
        page.set_viewport_size({"width": width, "height": 900})
        for unread in (0, 1, 88):
            found = []
            for name in names:
                page.mouse.move(700, 500)
                page.evaluate("""([name, unread]) => {
                  const feed = index.feeds[0];
                  feed.title = name; feed.error = '';
                  window.realCounts ??= unreadCounts;
                  unreadCounts = () => { const c = realCounts(); c.set(feed.id, unread); return c; };
                  renderFeeds();
                }""", [name, unread])
                li = page.locator("#feedList li", has=page.locator(".nm", has_text=name)).first
                before = li.evaluate(measure)
                li.hover()
                after = li.evaluate(measure)
                if not after["dots"] or after["text"] > after["dots"] or after["text"] != before["text"] or after["cut"]:
                    found.append((name, before, after))
            check(f"desktop: the dots stay off the feed names, {width} wide with {unread} unread", not found, found)
    ctx.close()


def test_desktop_scroll_bars(browser):
    """Everything that scrolls has a real scroll bar that can be clicked and dragged."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)

    def use_bar(name, box, top):
        """Drags the bar, then clicks below it. box is what scrolls, top() is how far down it is."""
        x, y = box["x"] + box["width"] - 7, box["y"]
        page.mouse.move(x, y + 25)
        page.mouse.down()
        page.mouse.move(x, y + 35, steps=5)
        page.mouse.up()
        page.wait_for_timeout(150)
        dragged = top()
        check(f"desktop: the {name} bar can be dragged", dragged > 5, dragged)
        page.mouse.click(x, y + box["height"] - 25)
        page.wait_for_timeout(400)
        check(f"desktop: the {name} bar can be clicked", top() != dragged, (dragged, top()))

    def inside(selector):
        """An element's box without its border."""
        return page.locator(selector).evaluate("e => { const r = e.getBoundingClientRect(); return { x: r.left + e.clientLeft, y: r.top + e.clientTop, width: e.offsetWidth - 2 * e.clientLeft, height: e.clientHeight }; }")

    width = lambda selector: page.locator(selector).evaluate("e => e.offsetWidth - e.clientWidth - 2 * e.clientLeft")
    check("desktop: the posts bar is 14px wide to grab", width("#postScroll") == 14, width("#postScroll"))
    use_bar("posts", inside("#postScroll"), lambda: page.evaluate("$('#postScroll').scrollTop"))
    check("desktop: using it doesn't open a post", page.evaluate("current") is None)

    order = page.evaluate("listedFeedIds().join()")
    page.set_viewport_size({"width": 1400, "height": 570})
    use_bar("feeds", inside("#feedList"), lambda: page.evaluate("$('#feedList').scrollTop"))
    check("desktop: dragging it doesn't move a feed", page.evaluate("listedFeedIds().join()") == order)
    ends = page.evaluate("[...document.querySelectorAll('.view-btn, .feed-item')].map(e => Math.round(e.getBoundingClientRect().right))")
    check("desktop: the feeds line up with All posts and Unread", len(set(ends)) == 1, ends)
    page.set_viewport_size({"width": 1400, "height": 420})
    use_bar("short window feeds", inside(".feeds-col"), lambda: page.evaluate("$('.feeds-col').scrollTop"))
    page.set_viewport_size({"width": 1400, "height": 900})

    page.evaluate("""showInFrame(frameHTML(index.posts[0], '<pre>' + 'wide '.repeat(400) + '</pre>' + '<p>Text</p>'.repeat(200)))""")
    frame = page.frame_locator("#readerFrame")
    frame.locator("pre").wait_for()
    page.wait_for_timeout(300)
    use_bar("open post", page.locator("#readerFrame").bounding_box(), lambda: frame.locator("html").evaluate("e => e.scrollTop"))
    frame.locator("html").evaluate("e => { e.scrollTop = 0; }")
    pre = frame.locator("pre").bounding_box()
    page.mouse.move(pre["x"] + 25, pre["y"] + pre["height"] - 7)
    page.mouse.down()
    page.mouse.move(pre["x"] + 125, pre["y"] + pre["height"] - 7, steps=5)
    page.mouse.up()
    check("desktop: wide code in a post can be dragged sideways", frame.locator("pre").evaluate("e => e.scrollLeft") > 100)
    ctx.close()


def test_desktop_mark_read_everywhere(browser):
    """The column's button and every menu agree on what Mark as read does."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    menus = {
        "unread": ('.view-btn[data-view="unread"]', "Mark all as read"),
        "all": ('.view-btn[data-view="all"]', "Mark all as read"),
        "cozy": ('.feed-item:has-text("Cozy Blog")', "Mark feed as read"),
    }

    def menu_item(name):
        target, label = menus[name]
        page.click(target, button="right")
        return page.locator("#menu .menu-item", has_text=label)

    def menu_enabled(name):
        enabled = menu_item(name).is_enabled()
        page.keyboard.press("Escape")
        return enabled

    def agree(stage):
        # Checked while staying in Unread, since leaving it lets opened posts go.
        button, menu = page.locator("#markAllBtn").is_enabled(), menu_enabled("unread")
        check(f"desktop: {stage}, the Unread button and the sidebar menu agree", button == menu, (button, menu))

    # 1. Sidebar menu clears posts opened in Unread.
    page.click('[data-view="unread"]')
    row(page, "Cozy post 1").click()
    agree("with an opened post")
    menu_item("unread").click()
    check("desktop: the sidebar's Mark all as read clears posts opened in Unread", page.locator(".post").count() == 0)
    check("desktop: and greys out both buttons", page.locator("#markAllBtn").is_disabled() and not menu_enabled("unread"))
    page.click("#toastUndo")
    check("desktop: sidebar Undo brings them all back", row(page, "Cozy post 1").count() == 1 and page.locator(".post").count() > 1)

    # 2. With only opened posts left, both are on, and the menu clears them.
    keep = post_id(page, "Cozy post 1")
    page.evaluate(f"change({{op: 'read', ids: postsForView().map(p => p.id).filter(id => id !== '{keep}')}}); renderAll()")
    agree("with only an opened post left")
    check("desktop: with only an opened post left, the sidebar menu is on", menu_enabled("unread"))
    menu_item("unread").click()
    check("desktop: and clears it", page.locator(".post").count() == 0)
    agree("with Unread empty")

    # 3. Every list: the column's button matches its menu item, before and after marking.
    api("reset", {})
    page.evaluate("localStorage.clear()")
    ctx.close()
    ctx = new_context(browser)
    page = open_page(ctx)
    for name, view in (("all", '[data-view="all"]'), ("cozy", '.feed-item:has-text("Cozy Blog")'), ("unread", '[data-view="unread"]')):
        page.click(view)
        check(f"desktop: {name}: button and menu agree with unread posts", page.locator("#markAllBtn").is_enabled() == menu_enabled(name) == True)
        if name == "cozy":
            page.click("#moreFeedBtn")
            check("desktop: the feed's ⋯ menu agrees too", page.locator('#menu .menu-item:has-text("Mark feed as read")').is_enabled())
            page.keyboard.press("Escape")
        menu_item(name).click()
        check(f"desktop: {name}: marking from the menu greys out both", page.locator("#markAllBtn").is_disabled() and not menu_enabled(name),
              (page.locator("#markAllBtn").is_disabled(), menu_enabled(name)))
        page.click("#toastUndo")
    ctx.close()


def test_desktop_bad_connection(browser):
    """Requests that fail or never finish don't empty the list or leave things stuck."""
    api("reset", {})
    ctx = new_context(browser)
    ctx.add_init_script("const realTimeout = AbortSignal.timeout.bind(AbortSignal); AbortSignal.timeout = () => realTimeout(1000);")
    page = open_page(ctx)
    count = page.locator(".post").count()
    held = []
    page.route("**/data/content/**", lambda route: held.append(route))  # never answered
    row(page, "Cozy post 1").click()
    check("connection: a post whose text never arrives says so instead of loading forever",
          wait_for(lambda: page.frame_locator("#readerFrame").locator("text=couldn’t be loaded").count() == 1, 5))
    page.route("**/data/index.json*", lambda route: held.append(route))
    done = page.evaluate("Promise.race([loadPosts().then(() => true), new Promise((r) => setTimeout(() => r(false), 4000))])")
    check("connection: a check for posts that never finishes gives up", done)
    check("connection: and the posts stay listed", page.locator(".post").count() == count, page.locator(".post").count())
    page.unroute("**/data/index.json*")
    page.route(re.compile(r"/data/index\.json|/api/"), lambda route: route.abort())
    page.click("#refreshBtn")
    page.locator("#toast").wait_for()
    check("connection: refreshing while offline says it couldn't load", "couldn’t be loaded" in page.locator("#toastText").inner_text(), page.locator("#toastText").inner_text())
    ctx.close()

    # GitHub refuses one save, then the key works again.
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    pid = post_id(page, "Cozy post 3")
    api("fail", {"statuses": [403]})
    row(page, "Cozy post 3").click()
    check("connection: a refused save shows a problem with the key", wait_for(lambda: "isn’t working" in page.locator("#syncStatus").inner_text(), 8))
    page.evaluate("loadState()")
    check("connection: once the key works again, waiting changes are saved", wait_for(lambda: pid in remote_state().get("read", {}), 8), page.locator("#syncStatus").inner_text())
    ctx.close()


def test_desktop_feed_waiting(browser):
    """Feeds being added or removed, up to and through the update that includes them."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)

    def add(url):
        page.click("#addFeedBtn")
        page.fill("#feedUrl", url)
        page.click("#modalActions .primary")
        page.wait_for_selector("#modal.show", state="detached")

    garden = f"{ORIGIN}/feeds/Garden.xml"
    page.click('.feed-item:has-text("Garden Notes")', button="right")
    page.click('.menu-item:has-text("Remove feed")')
    page.click("#modalActions .danger")
    page.wait_for_selector("#modal.show", state="detached")
    add(garden)
    page.evaluate("index.updated--; loadPosts()")
    page.wait_for_timeout(500)
    check("desktop: a feed removed and added back shows once, with its posts",
          page.locator('.feed-item:has-text("Garden Notes")').count() == 1 and page.locator('#feedList .count:has-text("adding")').count() == 0 and row(page, "Garden post 1").count() == 1)

    add("https://new.example/feed")
    page.click('.feed-item:has-text("new.example")')

    def updated(route):
        data = json.loads(route.fetch().text())
        data["updated"] += 60
        data["feeds"].append({"id": "newfeed1", "title": "New Feed", "url": "https://new.example/feed", "site": "https://new.example/", "error": "", "lastSuccess": 1})
        data["posts"].insert(0, {"id": "aa000000000001", "feed": "newfeed1", "title": "First new post", "link": "", "author": "", "date": int(time.time()), "summary": "", "image": ""})
        route.fulfill(status=200, content_type="application/json", body=json.dumps(data))
    page.route("**/data/index.json*", updated)
    page.evaluate("indexTag = ''; loadPosts()")
    check("desktop: waiting on a new feed's page shows its posts when they arrive",
          page.locator("#viewTitle").inner_text() == "New Feed" and page.locator(".post").count() == 1, page.locator("#viewTitle").inner_text())
    ctx.close()


def test_desktop_old_bookmark(browser):
    """A bookmark whose post has left the reader."""
    api("reset", {})
    pid = "ff00000000000f"
    api("set", {"path": f"Bookmarks/{pid}.html", "text": "<p>Old bookmark text</p>"})
    api("set", {"path": "State.json", "text": json.dumps({"read": {}, "bookmarks": {pid: {
        "id": pid, "feed": "gone", "feedTitle": "Gone Feed", "feedSite": "", "title": "Old bookmark", "link": "https://old.example/", "author": "",
        "date": 1700000000, "summary": "", "image": "", "saved": 1700000000}}})})
    ctx = new_context(browser)
    page = open_page(ctx)
    page.click('[data-view="bookmarks"]')
    row(page, "Old bookmark").click()
    check("desktop: an old bookmark opens from its saved copy", wait_for(lambda: page.frame_locator("#readerFrame").locator("text=Old bookmark text").count() == 1, 5))
    check("desktop: its read button is off, since it's in no list", page.locator("#readBtn").is_disabled())
    page.click("#bookmarkBtn")
    check("desktop: removing it deletes the saved copy", wait_for(lambda: f"Bookmarks/{pid}.html" not in api("files"), 8))
    wait_for(lambda: page.evaluate("!pending.length && !saving"), 8)
    page.click("#bookmarkBtn")
    check("desktop: bookmarking it again keeps its text", wait_for(lambda: "Old bookmark text" in api("files").get(f"Bookmarks/{pid}.html", ""), 8),
          api("files").get(f"Bookmarks/{pid}.html"))
    ctx.close()


# ---------- Phone ----------

def test_phone_turned_upright(browser):
    """A phone held sideways shows the columns, then one at a time once it's upright."""
    api("reset", {})
    ctx = new_context(browser, phone=True)
    page = ctx.new_page()
    page.set_viewport_size({"width": 915, "height": 412})
    page.goto(SITE_URL)
    page.wait_for_selector(".post")
    pane = lambda: page.locator("#layout").get_attribute("data-pane")
    last = page.locator("#feedList li").last
    last.scroll_into_view_if_needed()
    box = last.bounding_box()
    check("phone: held sideways, every feed can be reached and seen whole",
          page.evaluate("([x, y]) => !!document.elementFromPoint(x, y).closest('#feedList li:last-child')", [box["x"] + 60, box["y"] + 4])
          and page.evaluate("([x, y]) => !!document.elementFromPoint(x, y).closest('#feedList li:last-child')", [box["x"] + 60, box["y"] + box["height"] - 4]), box)
    shot(page, "Phone sideways")
    row(page, "Cozy post 1").tap()
    page.set_viewport_size({"width": 412, "height": 915})
    page.wait_for_timeout(300)
    check("phone: turning it upright keeps the open post", pane() == "post")
    page.tap(".read-col [data-back]")
    check("phone: and Back goes to the post list", wait_for(lambda: pane() == "posts", 3), pane())
    page.tap(".posts-col [data-back]")
    check("phone: then to the feed list", wait_for(lambda: pane() == "feeds", 3), pane())
    page.tap('[data-view="unread"]')
    page.tap("#markAllBtn")
    check("phone: a short message fits on one line", page.locator("#toastText").bounding_box()["height"] < 30, page.locator("#toastText").bounding_box())
    shot(page, "Phone message")
    ctx.close()


def test_phone_panes_and_back(browser):
    api("reset", {})
    ctx = new_context(browser, phone=True)
    page = open_page(ctx)
    pane = lambda: page.locator("#layout").get_attribute("data-pane")
    check("phone: opens on the post list", pane() == "posts")
    shot(page, "Phone posts")
    row(page, "Cozy post 1").tap()
    check("phone: tapping a post opens it", pane() == "post")
    page.frame_locator("#readerFrame").locator("text=Cozy text 1").wait_for()
    check("phone: bookmark button says Bookmark", page.locator("#bookmarkBtn .short").inner_text() == "Bookmark")
    page.tap("#bookmarkBtn")
    check("phone: and Bookmarked once tapped", page.locator("#bookmarkBtn .short").inner_text() == "Bookmarked")
    shot(page, "Phone post")
    page.go_back()
    check("phone: back goes to the post list", wait_for(lambda: pane() == "posts", 3))
    page.go_back()
    check("phone: back again goes to the feed list", wait_for(lambda: pane() == "feeds", 3))
    shot(page, "Phone feeds")
    page.tap('.feed-item:has-text("Cozy Blog")')
    check("phone: tapping a feed opens its posts", pane() == "posts" and page.locator("#viewTitle").inner_text() == "Cozy Blog")
    page.go_back()
    check("phone: back from a feed goes to the feed list", wait_for(lambda: pane() == "feeds", 3))
    check("phone: no page errors", not page.errors, page.errors)
    ctx.close()


def test_desktop_name_goes_home(browser):
    ctx = new_context(browser)
    page = open_page(ctx)
    title = lambda: page.locator("#viewTitle").inner_text()
    page.click('.feed-item:has-text("Cozy Blog")')
    row(page, "Cozy post 1").click()
    page.click("#homeBtn")
    check("name: a click goes from a feed to All posts", title() == "All posts", title())
    check("name: the open post stays open", page.locator("#readerFrame").is_visible())
    page.click('[data-view="bookmarks"]')
    page.focus("#homeBtn")
    page.keyboard.press("Enter")
    check("name: the keyboard works too", title() == "All posts", title())
    box = page.locator("#homeBtn").bounding_box()
    check("name: only the name itself can be clicked, not the empty bar beside it", box["width"] < 200, box)
    check("name: no page errors", not page.errors, page.errors)
    ctx.close()


def test_phone_name_goes_home(browser):
    for start in ("posts", "post", "reloaded post", "feeds"):
        ctx = new_context(browser, phone=True)
        page = open_page(ctx)
        pane = lambda: page.locator("#layout").get_attribute("data-pane")
        if "post" in start and start != "posts":
            row(page, "Cozy post 2").tap()
        if start == "reloaded post":
            page.reload()
            page.wait_for_selector(".post", state="attached")
            page.wait_for_timeout(300)
        page.tap("#homeBtn")
        check(f"name: on the phone it goes to the feed list ({start})", wait_for(lambda: pane() == "feeds", 3), pane())
        if start == "feeds":
            page.tap("#homeBtn")  # already home
            page.wait_for_timeout(300)
            check("name: tapping it there stays there", pane() == "feeds", pane())
        page.tap('.feed-item:has-text("Cozy Blog")')
        page.go_back()
        check(f"name: back still works after that ({start})", wait_for(lambda: pane() == "feeds", 3), pane())
        check(f"name: no page errors ({start})", not page.errors, page.errors)
        ctx.close()


LEAVE = "Object.defineProperty(document, 'hidden', { value: true, configurable: true }); document.dispatchEvent(new Event('visibilitychange'))"
TOP_POST = """(() => { const box = document.querySelector('#postScroll'), top = box.getBoundingClientRect().top;
  const el = [...document.querySelectorAll('.post')].find((e) => e.getBoundingClientRect().bottom > top);
  return [el.dataset.id, Math.round(el.getBoundingClientRect().top - top)]; })()"""


def test_phone_reload(browser):
    for deep in ("post", "posts"):
        ctx = new_context(browser, phone=True)
        page = open_page(ctx)
        pane = lambda: page.locator("#layout").get_attribute("data-pane")
        row(page, "Cozy post 2").tap()  # first tap adds the feed-list step, then opens the post
        if deep == "posts":
            page.go_back()
            wait_for(lambda: pane() == "posts", 3)
        length = page.evaluate("history.length")
        page.reload()
        page.wait_for_selector(".post", state="attached")
        page.wait_for_timeout(300)
        name = "open post" if deep == "post" else "post list"
        check(f"phone: reloading on the {name} stays there", pane() == deep, pane())
        if deep == "posts":
            row(page, "Cozy post 3").tap()
        else:
            check("phone: with the post's text", page.frame_locator("#readerFrame").locator("text=Cozy text 2").count() == 1)
            page.tap(".topbar", position={"x": 200, "y": 20})  # an empty spot
        page.go_back()
        check(f"phone: and back from there goes to the post list ({name})", wait_for(lambda: pane() == "posts", 3), pane())
        page.go_back()
        ok = wait_for(lambda: pane() == "feeds", 3)
        check(f"phone: after reloading on the {name}, back still reaches the feed list in the usual steps", ok, pane())
        check(f"phone: reloading on the {name} adds no extra history steps",
              page.evaluate("history.length") <= length, (length, page.evaluate("history.length")))
        ctx.close()


def test_phone_place_from_scratch(browser):
    """Android closed the app while it was in the background, and it starts over."""
    api("reset", {})
    ctx = new_context(browser, phone=True)
    page = open_page(ctx)
    pane = lambda: page.locator("#layout").get_attribute("data-pane")

    def start_over(hours=0):
        nonlocal page
        page.evaluate(LEAVE)
        page.close()
        page = ctx.new_page()
        page.errors = []
        page.on("pageerror", lambda e: page.errors.append(str(e)))
        if hours:
            page.add_init_script("if (window.top === window.self) { const p = JSON.parse(localStorage.getItem('reader-place')); p.at -= %d; localStorage.setItem('reader-place', JSON.stringify(p)); }" % (hours * 3600e3))
        page.goto(SITE_URL)
        page.wait_for_selector(".post", state="attached")
        page.wait_for_timeout(400)

    page.tap(".posts-col [data-back]")
    page.tap('[data-view="unread"]')
    page.evaluate("document.querySelector('#postScroll').scrollTop = 900")
    page.wait_for_timeout(200)
    want = page.evaluate(TOP_POST)
    start_over()
    check("place: the list comes back at the same post", page.evaluate(TOP_POST) == want and page.locator("#viewTitle").inner_text() == "Unread",
          (page.evaluate(TOP_POST), want))
    # A new post came in above while it was closed.
    # (A reload here would measure wrong: Playwright drops its touch screen while the page unloads.)
    ctx.route("**/data/index.json*", lambda route: (lambda d: route.fulfill(json=dict(d, updated=d["updated"] + 1, posts=[dict(d["posts"][0], id="ffnew", title="Brand new")] + d["posts"])))(route.fetch().json()))
    start_over()
    check("place: even with a new post above it", page.evaluate(TOP_POST) == want and page.locator("text=Brand new").count() == 1, (page.evaluate(TOP_POST), want))
    ctx.unroute("**/data/index.json*")

    page.evaluate("listHeld = { id: '%s', y: %d }; document.querySelector('.post .thumb').src = '/missing.png'" % tuple(want))
    wait_for(lambda: page.evaluate("document.querySelectorAll('.post')[0].querySelector('.thumb') === null || document.querySelectorAll('.post .thumb').length < 5"), 4)
    check("place: and when a thumbnail above it doesn't load", page.evaluate(TOP_POST) == want, (page.evaluate(TOP_POST), want))

    post = page.locator(f'.post[data-id="{want[0]}"] + .post')
    opened, title = post.get_attribute("data-id"), post.locator(".t").inner_text()
    post.locator(".t").tap()  # can scroll the list a little first
    list_at = page.evaluate("[listAt.id, Math.round(listAt.y)]")
    page.tap("#readBtn")  # marked as unread again
    start_over()
    check("place: an open post comes back", pane() == "post" and page.evaluate("current.id") == opened, pane())
    check("place: with its title and feed name", page.frame_locator("#readerFrame").locator("header .title").inner_text() == title
          and page.frame_locator("#readerFrame").locator(".meta span").first.inner_text() != "Removed feed")
    check("place: and without marking it read again", not page.evaluate("isRead(current.id)"))
    start_over()  # twice in a row, without touching anything
    page.tap(".read-col [data-back]")
    check("place: Back goes to the list", wait_for(lambda: pane() == "posts", 3), pane())
    page.wait_for_timeout(200)
    check("place: at the same post as before", page.evaluate(TOP_POST) == list_at, (page.evaluate(TOP_POST), list_at))
    page.go_back()
    check("place: and then to the feed list", wait_for(lambda: pane() == "feeds", 3), pane())
    start_over()
    check("place: the feed list stays the feed list", pane() == "feeds", pane())
    page.tap('[data-view="unread"]')
    page.locator(".post .t").nth(1).tap()
    kept = page.evaluate("current.id")
    wait_for(lambda: page.evaluate("!pending.length && !saving"), 10)
    start_over()
    page.tap(".read-col [data-back]")
    wait_for(lambda: pane() == "posts", 3)
    check("place: a post opened from Unread is still listed there", page.locator(f'.post[data-id="{kept}"]').count() == 1)
    page.locator(".post .t").nth(2).tap()
    start_over(hours=13)
    check("place: the next day it opens on the list", pane() == "posts" and page.evaluate("current") is None, pane())
    check("place: no page errors", not page.errors, page.errors)
    ctx.close()


def test_desktop_place(browser):
    ctx = new_context(browser)
    page = open_page(ctx)
    row(page, "Cozy post 1").click()
    page.reload()
    page.frame_locator("#readerFrame").locator("text=Cozy text 1").wait_for()
    check("place: a reload keeps the open post on the PC", page.locator(".post.active").count() == 1)
    page.close()
    page = open_page(ctx)
    page.wait_for_timeout(300)
    check("place: a new window on the PC opens no post", page.evaluate("current") is None and page.locator("#readerEmpty").is_visible())
    ctx.close()


def test_phone_touch(browser):
    api("reset", {})
    ctx = new_context(browser, phone=True)
    page = open_page(ctx)
    r = row(page, "Cozy post 3")
    actions = r.locator(".post-actions")
    check("phone: post buttons always show", actions.is_visible())
    row_box, act_box = r.bounding_box(), actions.bounding_box()
    check("phone: post buttons line up with the right edge", abs((row_box["x"] + row_box["width"] - 16) - (act_box["x"] + act_box["width"])) <= 2,
          (row_box, act_box))
    thumb_row = row(page, "Cozy post 1")
    check("phone: post buttons sit under the thumbnail too", thumb_row.locator(".post-actions").bounding_box()["y"] >=
          thumb_row.locator(".thumb").bounding_box()["y"] + thumb_row.locator(".thumb").bounding_box()["height"])
    flash = page.evaluate("[document.querySelector('.post'), document.querySelector('.post-actions button')].map(e => getComputedStyle(e).webkitTapHighlightColor)")
    check("phone: tapping a post's button doesn't flash the whole post", flash == ["rgba(0, 0, 0, 0)"] * 2, flash)
    touch_hold(page, r)
    check("phone: holding a post opens its menu", page.locator("#menu").is_visible())
    check("phone: and doesn't open the post", page.locator("#layout").get_attribute("data-pane") == "posts")
    page.mouse.click(5, 5)
    shot(page, "Phone menu closed")
    page.click('[data-back]:visible')
    page.wait_for_timeout(200)
    check("phone: the feed list fits the screen width", page.evaluate("document.documentElement.scrollWidth") <= 412)
    ctx.close()


def test_phone_sees_desktop_progress(browser):
    """Read marks made on the computer show up on the phone when it comes back,
    even if the phone's own save got stuck while it was in the background."""
    api("reset", {})
    desk_ctx = new_context(browser)
    desk = open_page(desk_ctx)
    phone_ctx = new_context(browser, phone=True)
    phone = open_page(phone_ctx)
    ids = [post_id(desk, f"Garden post {n}") for n in (1, 2, 3)]
    mine = post_id(phone, "Cozy post 5")

    # The phone's save hangs, like a request Android froze mid-way.
    frozen = {"on": True, "held": []}

    def freeze(route):
        if frozen["on"] and route.request.method == "PUT":
            frozen["held"].append(route)  # never answered
        else:
            route.continue_()
    phone.route("**/api/**/contents/State.json", freeze)
    phone.evaluate(f"change({{op: 'read', ids: ['{mine}']}}); renderAll()")
    phone.evaluate("void saveNow()")
    phone.wait_for_timeout(500)

    # Meanwhile the computer marks three posts read and saves them.
    desk.evaluate(f"change({{op: 'read', ids: {json.dumps(ids)}}}); void saveNow()")
    check("phone sync: the computer's marks are saved", wait_for(lambda: all(i in remote_state().get("read", {}) for i in ids)))
    frozen["on"] = False  # later requests work; the frozen one stays stuck

    # The phone comes back to the front.
    phone.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    seen = wait_for(lambda: phone.evaluate(f"{json.dumps(ids)}.every(isRead)"), 45)
    check("phone sync: coming back shows the computer's read marks, even after a stuck save", seen)
    check("phone sync: and the phone's own mark is saved too", wait_for(lambda: phone.wait_for_timeout(1) or mine in remote_state().get("read", {}), 90))
    check("phone sync: and nothing is lost", all(i in remote_state().get("read", {}) for i in ids))

    # A phone whose save keeps failing still shows the computer's progress.
    api("fail", {"statuses": [500]})
    more = post_id(desk, "Big post 1")
    phone.evaluate(f"change({{op: 'read', ids: ['{post_id(phone, 'Cozy post 4')}']}}); void saveNow()")
    check("phone sync: the phone's save failed", wait_for(lambda: "Couldn" in phone.locator("#syncStatus").inner_text(), 8))
    desk.evaluate(f"change({{op: 'read', ids: ['{more}']}}); void saveNow()")
    check("phone sync: the computer saved again", wait_for(lambda: more in remote_state().get("read", {})))
    phone.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    check("phone sync: progress still loads while the phone has unsaved changes", wait_for(lambda: phone.evaluate(f"isRead('{more}')"), 10))
    desk_ctx.close()
    phone_ctx.close()


def test_desktop_sees_phone_progress(browser):
    """Read marks made on the phone show up on a computer whose window stayed on screen."""
    api("reset", {})
    ctx = new_context(browser)
    desk = open_page(ctx)
    desk.click('[data-view="unread"]')
    ids = [post_id(desk, f"Garden post {n}") for n in (1, 2, 3)]
    desk.wait_for_timeout(5500)  # past the 5-second limit on forced checks
    # The phone saves them.
    api("set", {"path": "State.json", "text": json.dumps({"read": {i: int(time.time()) for i in ids}, "bookmarks": {}})})
    desk.evaluate("window.dispatchEvent(new Event('focus'))")
    check("desktop sync: clicking back into the window shows the phone's read marks", wait_for(lambda: desk.evaluate(f"{json.dumps(ids)}.every(isRead)"), 5))
    check("desktop sync: and they leave Unread", all(row(desk, f"Garden post {n}").count() == 0 for n in (1, 2, 3)))
    more = post_id(desk, "Cozy post 1")
    api("set", {"path": "State.json", "text": json.dumps({"read": {**{i: 1 for i in ids}, more: 1}, "bookmarks": {}})})
    check("desktop sync: without any clicks it shows them within 45 seconds", wait_for(lambda: desk.evaluate(f"isRead('{more}')"), 45))
    ctx.close()


def test_desktop_new_version_reload(browser):
    """An open tab picks up a newly published version at a quiet moment."""
    api("reset", {})
    ctx = new_context(browser)

    def newer(route):
        if route.request.resource_type == "fetch":  # the version check, not the page itself
            html = route.fetch().text().replace("Reader.js?v=", "Reader.js?v=NEW")
            route.fulfill(status=200, content_type="text/html", body=html)
        else:
            route.continue_()
    page = open_page(ctx)
    page.evaluate("window.marker = 1")
    page.route("**/MinReader/index.html", newer)
    page.evaluate("checkVersion()")
    check("version: a newer published version is noticed", page.evaluate("newVersion"))
    page.route("**/api/**", lambda route: route.abort())
    page.evaluate(f"change({{op: 'read', ids: ['{post_id(page, 'Cozy post 1')}']}})")
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.wait_for_timeout(800)
    check("version: it waits while a change isn't saved yet", page.evaluate("window.marker") == 1)
    page.unroute("**/api/**")
    page.evaluate("saveNow()")
    row(page, "Cozy post 2").click()
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.wait_for_timeout(800)
    check("version: it doesn't close the post you're reading", page.evaluate("window.marker") == 1)
    page.evaluate("current = null")
    wait_for(lambda: page.evaluate("!pending.length && !saving"), 10)
    with page.expect_navigation():
        page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.wait_for_selector(".post")
    check("version: otherwise it reloads into the new version", page.evaluate("window.marker") is None)
    ctx.close()


# ---------- Run ----------

def test_desktop_colors(browser):
    """Every feed has a cover in one of the matching colors, and the same one everywhere."""
    api("reset", {})
    ctx = new_context(browser)
    page = open_page(ctx)
    paper = "e => e.querySelector('rect').getAttribute('fill')"
    covers = page.locator(".feed-item .cover")
    check("covers: every feed has one", covers.count() == page.locator(".feed-item").count() == 7, covers.count())
    colors = covers.evaluate_all("l => l.map(e => e.querySelector('rect').getAttribute('fill'))")
    check("covers: they use the three matching colors", len(set(colors)) == 3, colors)
    garden = page.locator(".feed-item", has_text="Garden Notes").locator(".cover")
    check("covers: a feed without a drawing gets its first letter", garden.locator("text").text_content() == "G")
    row(page, "Garden post 1").click()
    frame = page.frame_locator("#readerFrame")
    frame.locator("header .cover").wait_for()
    check("covers: the open post shows the same one", frame.locator("header .cover").evaluate(paper) == garden.evaluate(paper))
    drawn = page.evaluate("(feeds) => feeds.map((f) => [f.url, coverHTML({ id: 'x', ...f })])",
                          json.load(open(os.path.join(REPO, "Feeds.json"), encoding="utf-8"))["feeds"])
    check("covers: a drawing is whole, not cut off by its cover", all(page.evaluate("""(html) => {
      const box = document.createElement('div');
      box.innerHTML = html;
      document.body.append(box);
      const g = box.querySelector('g');
      const b = g && g.getBBox();
      box.remove();
      return !g || (b.x >= 0 && b.y >= 0 && b.x + b.width <= 66 && b.y + b.height <= 72);
    }""", html) for _, html in drawn))
    odd = page.evaluate("[{ id: 'a', title: '  ' }, { id: 'b' }, { id: 'c', title: '<b>' }, { id: 'd', title: '\U0001F98A news' }].map((f) => { const d = document.createElement('div'); d.innerHTML = coverHTML(f); return d.textContent; })")
    check("covers: odd feed names still work", odd == ["?", "?", "<", "\U0001F98A"], odd)
    page.evaluate("index.feeds[0].title = 'What The Fuck Just Happened Today?'; renderAll()")
    check("covers: a long feed name shows whole next to its cover",
          page.locator(".feed-item .nm").first.evaluate("e => e.scrollHeight <= e.clientHeight + 1 && e.getBoundingClientRect().height < e.closest('button').clientHeight"))
    check("covers: no page errors", not page.errors, page.errors)
    ctx.close()


def main():
    if not ONLY and os.path.isdir(SHOTS):
        shutil.rmtree(SHOTS)
    site = build_site()
    server = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "Test Server.py"), site, str(PORT)], stdout=subprocess.PIPE)
    try:
        server.stdout.readline()
        subprocess.run([sys.executable, "-I", os.path.join(REPO, "Fetch Feeds.py")], cwd=site, check=True, capture_output=True)
        tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and ONLY in n]
        with sync_playwright() as pw:
            # Playwright hides scroll bars unless it's told not to.
            bars = dict(ignore_default_args=["--hide-scrollbars"])
            browser = pw.chromium.launch(executable_path=CHROME, **bars) if CHROME else pw.chromium.launch(channel="chrome", **bars)
            for name, fn in tests:
                print(name.replace("test_", ""), flush=True)
                try:
                    fn(site) if name.startswith("test_python") else fn(browser)
                except Exception:
                    check(name + " finished", False, traceback.format_exc(limit=3))
            browser.close()
    finally:
        server.terminate()
        shutil.rmtree(site, ignore_errors=True)
    failed = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(failed)} of {len(results)} checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
