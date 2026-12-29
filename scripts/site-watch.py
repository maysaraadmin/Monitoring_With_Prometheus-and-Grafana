#!/usr/bin/env python3
"""Tell Prometheus when a website's pages or images change.

    python scripts/site-watch.py https://example.com    # runs forever, metrics on :9117
    python scripts/site-watch.py --selftest

Watches the homepage, every page its fixed part links to, and the images in the
fixed part of those pages. The first run learns a baseline (several fetches per
page, so it takes a while); every later run compares against it.

Pages are compared line by line, not by hash, because a page can legitimately
differ on every load (random "featured" blocks, ?ver=<timestamp> cache busters).
Fetching each page several times shows which lines are fixed and which rotate:

  * a fixed line that disappears or is edited      -> changed
  * a new line that is not shaped like a rotating
    one, or that points at a host never seen before -> changed

Accepting a legitimate change means learning again: delete the baseline file
(site-watch/baseline.json.gz) and restart the container.

shortcut: pages reachable only from other pages (individual products) are not
watched, and an edit inside a rotating block that keeps its shape and host is
not seen. Upgrade to file-integrity monitoring on the web server for those.
"""
import gzip
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

DATA = os.environ.get('SITE_WATCH_DATA', '/data')
BASELINE = os.path.join(DATA, 'baseline.json.gz')
INTERVAL = int(os.environ.get('SITE_WATCH_INTERVAL', 3600))   # seconds between runs
# 3s, not 1s: at one request a second the server started refusing connections, which
# also failed the 5-minute uptime probes of the same site.
DELAY = float(os.environ.get('SITE_WATCH_DELAY', 3))          # between requests: never a burst
SAMPLES = int(os.environ.get('SITE_WATCH_SAMPLES', 4))        # fetches per page while learning
MAX_PAGES = int(os.environ.get('SITE_WATCH_MAX_PAGES', 400))
MAX_IMAGES = int(os.environ.get('SITE_WATCH_MAX_IMAGES', 600))
PORT = 9117
UA = 'Mozilla/5.0 (compatible; site-watch)'
NOT_A_PAGE = re.compile(r'\.(jpe?g|png|gif|webp|svg|ico|pdf|zip|css|js|mp4|docx?|xlsx?)$', re.I)

# last_run starts at process start, so a restart is not mistaken for a stalled watcher.
state = {'ready': 0, 'last_run': time.time(), 'changed': {}}   # read by the metrics handler


def log(*a):
    print(time.strftime('%Y-%m-%dT%H:%M:%S'), *a, flush=True)


def fetch(url, method='GET'):
    """-> (status, headers, body). status 0 means the request itself failed."""
    time.sleep(DELAY)
    req = urllib.request.Request(url, method=method,
                                 headers={'User-Agent': UA, 'Accept-Encoding': 'gzip'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read()
            if r.headers.get('Content-Encoding') == 'gzip':
                body = gzip.decompress(body)
            return r.status, r.headers, body
    except urllib.error.HTTPError as e:
        return e.code, e.headers, b''
    except Exception as e:
        log('fetch failed', url, e)
        return 0, {}, b''


def lines(body):
    text = body.decode('utf-8', 'replace')
    text = re.sub(r'\?ver=\d+', '', text)        # cache buster, new on every load
    return {l.strip() for l in text.splitlines() if l.strip()}


def skeleton(line):
    """The shape of a line: tags and attribute names, without values or text."""
    s = re.sub(r'"[^"]*"|\'[^\']*\'', '""', line)
    if '<' in s:
        s = re.sub(r'^[^<]*', '', re.sub(r'>[^<]*', '>', s))
    return re.sub(r'\d+', '0', s)


def hosts(line):
    return set(re.findall(r'//([\w.-]+\.[a-z]{2,})', line.lower()))


def learn(samples):
    union, fixed = set().union(*samples), set.intersection(*samples)
    rot = {skeleton(l) for l in union - fixed}
    # A rotating line can be present in every sample by chance; its shape gives it away.
    core = {l for l in fixed if skeleton(l) not in rot}
    return {'core': sorted(core), 'extra': sorted(union - core), 'rot': sorted(rot),
            'hosts': sorted(set().union(*map(hosts, union)))}


def diff(base, cur):
    """-> (fixed lines now missing, new lines that are not ordinary rotation)."""
    core, rot, known = set(base['core']), set(base['rot']), set(base['hosts'])
    missing = core - cur
    unknown = {l for l in cur - core - set(base['extra'])
               if skeleton(l) not in rot or not hosts(l) <= known}
    return sorted(missing), sorted(unknown)


def refs(base_lines, page_url, pattern):
    """URLs matched by `pattern` in a page's fixed lines, resolved like a browser would."""
    text = '\n'.join(base_lines)
    b = re.search(r'<base[^>]+href="([^"]+)"', text)
    root = urllib.parse.urljoin(page_url, b.group(1)) if b else page_url
    out = []
    for ref in re.findall(pattern, text):
        if not re.match(r'(?i)(mailto|tel|javascript|data):', ref):
            out.append(urllib.parse.urljoin(root, ref.strip()).split('#')[0])
    return out


def image_sig(url):
    # shortcut: size and modification date from a HEAD, not the bytes. An attacker who
    # keeps both identical is missed; download and hash if that ever matters.
    st, h, _ = fetch(url, 'HEAD')
    return [st, h.get('Content-Length'), h.get('Last-Modified'), h.get('ETag')]


def learn_page(url):
    samples = []
    for _ in range(SAMPLES):
        st, _, body = fetch(url)
        if st == 200:
            samples.append(lines(body))
    return learn(samples) if len(samples) >= 2 else None


def build(site):
    log('learning baseline for', site, '- this takes a while')
    home = learn_page(site)
    if not home:
        sys.exit('cannot fetch %s, no baseline learned' % site)
    host = urllib.parse.urlparse(site).netloc
    links = [u for u in refs(home['core'], site, r'<a[^>]+href="([^"#]+)"')
             if urllib.parse.urlparse(u).netloc == host and not NOT_A_PAGE.search(u)]
    urls = list(dict.fromkeys([site] + links))
    if len(urls) > MAX_PAGES:
        log('page limit: watching %d of %d linked pages' % (MAX_PAGES, len(urls)))
    pages = {site: home}
    for i, u in enumerate(urls[1:MAX_PAGES], 2):
        p = learn_page(u)
        if p:
            pages[u] = p
        else:
            log('not watching (could not fetch)', u)
        if i % 25 == 0:
            log('learned %d of %d pages' % (i, min(len(urls), MAX_PAGES)))
    imgs = list(dict.fromkeys(i for u, p in pages.items()
                              for i in refs(p['core'], u, r'<img[^>]+src="([^"]+)"')))
    if len(imgs) > MAX_IMAGES:
        log('image limit: watching %d of %d images' % (MAX_IMAGES, len(imgs)))
    base = {'pages': pages, 'images': {i: image_sig(i) for i in imgs[:MAX_IMAGES]}}
    os.makedirs(DATA, exist_ok=True)
    with gzip.open(BASELINE + '.tmp', 'wt', encoding='utf-8') as fh:
        json.dump(base, fh)
    os.replace(BASELINE + '.tmp', BASELINE)
    log('baseline saved: %d pages, %d images' % (len(pages), len(base['images'])))
    return base


def page_changed(url, base):
    for attempt in (1, 2):                 # twice, so one odd response is not an alarm
        st, _, body = fetch(url)
        if st in (404, 410):
            log('CHANGED page gone (%d)' % st, url)
            return 1
        if st != 200:
            return None                    # down or erroring: the uptime probe's business
        missing, unknown = diff(base, lines(body))
        if not (missing or unknown):
            return 0
        if attempt == 1:
            time.sleep(10)
    log('CHANGED', url, '- %d fixed line(s) missing, %d new line(s)' % (len(missing), len(unknown)))
    for l in missing[:5]:
        log('   missing:', l[:200])
    for l in unknown[:5]:
        log('   new:    ', l[:200])
    return 1


def image_changed(url, sig):
    for _ in (1, 2):
        now = image_sig(url)
        if now == sig:
            return 0
        if now[0] not in (200, 404, 410):
            return None
    log('CHANGED image', url, 'was', sig, 'now', now)
    return 1


def run(base):
    for kind, items, check in (('page', base['pages'], page_changed),
                               ('image', base['images'], image_changed)):
        for url, known in items.items():
            r = check(url, known)
            if r is not None:              # None: could not tell, keep the last answer
                state['changed'][(kind, url)] = r
    state['last_run'] = time.time()
    log('run done: %d changed of %d watched' % (sum(state['changed'].values()), len(state['changed'])))


class Metrics(BaseHTTPRequestHandler):
    def do_GET(self):
        out = ['site_watch_baseline_ready %d' % state['ready'],
               'site_watch_last_run_timestamp_seconds %d' % state['last_run']]
        for (kind, url), v in sorted(state['changed'].items()):
            out.append('site_watch_changed{kind="%s",url="%s"} %d'
                       % (kind, url.replace('\\', '\\\\').replace('"', '\\"'), v))
        body = ('\n'.join(out) + '\n').encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain; version=0.0.4')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def selftest():
    page = lambda *rot: {'<title>Shop</title>', '<script src="js/app.js"></script>',
                         '<p>Welcome to the shop</p>',
                         '<a href="//cdn.shop.com/x">cdn</a>'} | set(rot)
    item = '<a href="p/%s" class="thumb"><img src="i/%s.jpg"> %s</a>'
    base = learn([page(item % (n, n, n)) for n in ('a1', 'b2', 'c3', 'd4')])
    assert diff(base, page(item % ('zz9', 'zz9', 'New Product'))) == ([], []), 'rotation is not a change'
    assert diff(base, page() | {'<script src="js/evil.js"></script>'})[1], 'injected script'
    assert diff(base, page() | {'<a href="p/x" class="thumb"><img src="//evil.io/x.jpg"> x</a>'})[1], \
        'rotating shape, unknown host'
    edited = (page() - {'<p>Welcome to the shop</p>'}) | {'<p>Hacked</p>'}
    assert diff(base, edited) == (['<p>Welcome to the shop</p>'], ['<p>Hacked</p>']), 'edited text'
    assert lines(b'<img src="a.jpg?ver=123">\n') == {'<img src="a.jpg">'}
    print('selftest ok')


def main():
    if sys.argv[1:] == ['--selftest']:
        return selftest()
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    site = sys.argv[1]
    threading.Thread(target=HTTPServer(('', PORT), Metrics).serve_forever, daemon=True).start()
    if os.path.exists(BASELINE):
        with gzip.open(BASELINE, 'rt', encoding='utf-8') as fh:
            base = json.load(fh)
        log('baseline loaded: %d pages, %d images' % (len(base['pages']), len(base['images'])))
    else:
        base = build(site)
    state['ready'] = 1
    while True:
        run(base)
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()
