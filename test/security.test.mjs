import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT_DIR = join(dirname(fileURLToPath(import.meta.url)), '..');
const SERVER_PATH = join(ROOT_DIR, 'server.js');
const INDEX_HTML_PATH = join(ROOT_DIR, 'index.html');

function multipartBody(boundary, filename, content, mime = 'application/octet-stream') {
  return Buffer.concat([
    Buffer.from(
      `--${boundary}\r\n` +
      `Content-Disposition: form-data; name="file"; filename="${filename}"\r\n` +
      `Content-Type: ${mime}\r\n\r\n`
    ),
    Buffer.from(content),
    Buffer.from(`\r\n--${boundary}--\r\n`),
  ]);
}

async function startServer(port, scratchHome) {
  const server = spawn(process.execPath, [SERVER_PATH], {
    env: {
      PATH: process.env.PATH || '/usr/local/bin:/usr/bin:/bin',
      HOME: scratchHome,
      TMPDIR: scratchHome,
      PORT: String(port),
      NO_TUNNEL: '1',
      XVP_AUTH_TOKEN: 'synthetic-vps-token',
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let diagnostics = '';
  server.stderr.on('data', chunk => { diagnostics += chunk.toString(); });
  let startupTimer;
  try {
    await Promise.race([
      new Promise(resolve => server.stdout.on('data', chunk => {
        if (chunk.toString().includes(`http://127.0.0.1:${port}`)) resolve();
      })),
      once(server, 'exit').then(() => { throw new Error('Server failed: ' + diagnostics); }),
      new Promise((_, reject) => { startupTimer = setTimeout(() => reject(new Error('Server startup timed out')), 5000); }),
    ]);
  } finally {
    clearTimeout(startupTimer);
  }
  return server;
}

test('server removes CORS wildcard, confines /media/*, allowlists uploads with nosniff, and validates count', async () => {
  const scratchHome = mkdtempSync(join(tmpdir(), 'amber-x-sec-test-'));
  const port = 13932;
  const server = await startServer(port, scratchHome);
  const base = `http://127.0.0.1:${port}`;
  const dataDir = join(scratchHome, '.local', 'share', 'x-vibepoastry');
  const mediaDir = join(dataDir, 'media');
  const siblingDir = join(dataDir, 'media-secret');
  mkdirSync(siblingDir, { recursive: true });
  writeFileSync(join(siblingDir, 'secret.png'), 'top-secret');
  writeFileSync(join(mediaDir, 'ok.png'), 'valid-png');
  symlinkSync(join(siblingDir, 'secret.png'), join(mediaDir, 'escape.png'));

  try {
    // No wildcard CORS headers on normal responses or OPTIONS preflight
    for (const [method, url] of [
      ['GET', '/drafts'],
      ['GET', '/'],
      ['OPTIONS', '/drafts'],
      ['GET', '/media/ok.png'],
      ['GET', '/media/missing.png'],
    ]) {
      const res = await fetch(`${base}${url}`, { method, headers: { Origin: 'https://evil.example' } });
      assert.equal(res.headers.get('access-control-allow-origin'), null, `${method} ${url} leaked ACAO`);
      assert.equal(res.headers.get('access-control-allow-methods'), null, `${method} ${url} leaked ACAM`);
      assert.equal(res.headers.get('access-control-allow-headers'), null, `${method} ${url} leaked ACAH`);
    }

    // Valid media serves with X-Content-Type-Options: nosniff
    const okMedia = await fetch(`${base}/media/ok.png`);
    assert.equal(okMedia.status, 200);
    assert.equal(okMedia.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(await okMedia.text(), 'valid-png');

    // Traversal, sibling prefix bypass, symlink escape, directory, null bytes, bad percent-encoding
    // Use raw http.request so dot-segments are not normalized away client-side by fetch().
    const rawGet = (reqPath) => new Promise((resolve, reject) => {
      const req = http.request({ host: '127.0.0.1', port, path: reqPath, method: 'GET' }, res => {
        let body = '';
        res.on('data', chunk => { body += chunk; });
        res.on('end', () => resolve({ status: res.statusCode, body }));
      });
      req.on('error', reject);
      req.end();
    });
    for (const [badPath, expected] of [
      ['/media/../data.db', 404],
      ['/media/%2e%2e/data.db', 404],
      ['/media/../media-secret/secret.png', 404],
      ['/media/..%2fmedia-secret%2fsecret.png', 404],
      ['/media/escape.png', 404],
      ['/media/assets', 404],
      ['/media/ok.png%00.jpg', 400],
      ['/media/%E0%A4%A', 400],
    ]) {
      const res = await rawGet(badPath);
      assert.equal(res.status, expected, `${badPath} returned ${res.status}`);
      assert.doesNotMatch(res.body, /top-secret/);
    }

    // Create draft for multipart upload tests
    const draftRes = await fetch(`${base}/drafts`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: 'test draft' }),
    });
    assert.equal(draftRes.status, 201);
    const { id: draftId } = await draftRes.json();

    // Draft media upload allowlist
    const boundary = '----secboundary';
    for (const badName of ['evil.html', 'xss.svg', 'bin.exe', 'noext']) {
      const r = await fetch(`${base}/drafts/${draftId}/media`, {
        method: 'POST',
        headers: { 'Content-Type': `multipart/form-data; boundary=${boundary}` },
        body: multipartBody(boundary, badName, 'payload', 'text/html'),
      });
      assert.equal(r.status, 400, `draft upload accepted ${badName}`);
    }
    const okDraftMedia = await fetch(`${base}/drafts/${draftId}/media`, {
      method: 'POST',
      headers: { 'Content-Type': `multipart/form-data; boundary=${boundary}` },
      body: multipartBody(boundary, 'video.MP4', 'mp4-bytes', 'text/html'),
    });
    assert.equal(okDraftMedia.status, 201);
    const dmJson = await okDraftMedia.json();
    const servedVideo = await fetch(`${base}${dmJson.path}`);
    assert.equal(servedVideo.status, 200);
    assert.equal(servedVideo.headers.get('content-type'), 'video/mp4');
    assert.equal(servedVideo.headers.get('x-content-type-options'), 'nosniff');

    // Asset upload allowlist
    for (const badName of ['evil.html', 'xss.svg', 'noext']) {
      const r = await fetch(`${base}/assets`, {
        method: 'POST',
        headers: { 'Content-Type': `multipart/form-data; boundary=${boundary}` },
        body: multipartBody(boundary, badName, 'payload', 'text/html'),
      });
      assert.equal(r.status, 400, `asset upload accepted ${badName}`);
    }
    const okAsset = await fetch(`${base}/assets`, {
      method: 'POST',
      headers: { 'Content-Type': `multipart/form-data; boundary=${boundary}` },
      body: multipartBody(boundary, 'photo.jpg', 'jpg-bytes', 'image/jpeg'),
    });
    assert.equal(okAsset.status, 201);

    // count param validation rejects invalid/injected values with 400
    for (const endpoint of ['/tweets', '/activity']) {
      for (const qs of ['?count=0', '?count=101', '?count=-5', '?count=abc', '?count=1.5', '?count=20%26refresh%3D1']) {
        const r = await fetch(`${base}${endpoint}${qs}`);
        assert.equal(r.status, 400, `${endpoint}${qs} returned ${r.status}`);
      }
    }
  } finally {
    if (server.exitCode === null && server.signalCode === null && server.pid !== undefined) {
      const exited = once(server, 'exit');
      server.kill('SIGTERM');
      await exited;
    }
    rmSync(scratchHome, { recursive: true, force: true });
  }
});

test('index.html safeUrl and tweet sinks block javascript:/data: URLs and inline JS injection', () => {
  const html = readFileSync(INDEX_HTML_PATH, 'utf8');
  const scriptStart = html.indexOf('<script>');
  const scriptEnd = html.lastIndexOf('</script>');
  const script = html.slice(scriptStart + '<script>'.length, scriptEnd);

  // Minimal DOM stub just for esc(), tweetTextHtml(), tweetCard(), openRtMenu()
  const makeEl = (tag) => ({
    tag,
    className: '',
    innerHTML: '',
    children: [],
    style: {},
    listeners: {},
    append(...nodes) { this.children.push(...nodes); },
    appendChild(node) { this._child = node; this.children.push(node); return node; },
    addEventListener(evt, fn) { this.listeners[evt] = fn; },
    get textContent() { return this._child?.text || ''; },
    remove() {},
  });
  const ctx = {
    URLSearchParams,
    Map,
    Date,
    Math,
    String,
    Object,
    Array,
    RegExp,
    JSON,
    Number,
    isNaN,
    innerWidth: 1200,
    innerHeight: 800,
    location: { origin: 'http://127.0.0.1:3131' },
    document: {
      createElement(tag) {
        const el = makeEl(tag);
        if (tag === 'div') {
          Object.defineProperty(el, 'innerHTML', {
            get() {
              if (this._raw !== undefined) return this._raw;
              return String(this._child?.text ?? '')
                .replace(/&/g, '&amp;')
                .replace(/</g, '&lt;')
                .replace(/>/g, '&gt;');
            },
            set(v) { this._raw = v; },
          });
        }
        return el;
      },
      createTextNode(t) { return { text: t }; },
      addEventListener() {},
      removeEventListener() {},
      getElementById() { return null; },
      querySelectorAll() { return []; },
      body: makeEl('body'),
    },
    fetch: async () => { throw new Error('unexpected fetch'); },
    setTimeout: () => 0,
    clearTimeout() {},
    localStorage: { getItem: () => null, setItem() {} },
    addEventListener() {},
  };
  vm.createContext(ctx);
  // Extract only pure helper + tweet render functions so startup DOM code does not run
  const slice = [
    script.slice(script.indexOf('function tweetMedia('), script.indexOf('async function toggleLike(')),
    script.slice(script.indexOf('let _rtMenuEl = null;'), script.indexOf('async function doRepost(')),
    script.slice(script.indexOf('function esc('), script.indexOf('function fmtDate(')),
  ].join('\n');
  vm.runInContext(slice, ctx);

  assert.equal(ctx.safeUrl('https://x.com/_welf/status/1'), 'https://x.com/_welf/status/1');
  assert.equal(ctx.safeUrl('http://example.com'), 'http://example.com');
  assert.equal(ctx.safeUrl('  https://example.com/a?b=1&c=2  '), 'https://example.com/a?b=1&amp;c=2');
  assert.equal(ctx.safeUrl('javascript:alert(1)'), '');
  assert.equal(ctx.safeUrl('data:text/html,<script>alert(1)</script>'), '');
  assert.equal(ctx.safeUrl(null), '');

  // tweetTextHtml blocks javascript: expanded_url when t.co url is also unsafe, and falls back to safe url
  const badBoth = ctx.tweetTextHtml({
    text: 'click https://t.co/evil',
    urls: [{ url: 'https://t.co/evil', expanded_url: 'javascript:alert(1)', display_url: 'bad' }],
  });
  assert.match(badBoth, /href="https:\/\/t\.co\/evil"/);
  assert.doesNotMatch(badBoth, /javascript:/i);

  const badAll = ctx.tweetTextHtml({
    text: 'click foo',
    urls: [{ url: 'foo', expanded_url: 'javascript:alert(1)', display_url: 'bad' }],
  });
  assert.equal(badAll, 'click bad');
  assert.doesNotMatch(badAll, /<a\b/);

  // tweetCard wraps avatar in safeUrl and uses dataset attributes instead of JS string interpolation
  const card = ctx.tweetCard({
    id: "1');alert(1);//",
    text: 'hello',
    author_username: "bob'+alert(1)+'",
    author_name: 'Bob',
    author_image: 'javascript:alert(1)',
    created_at: new Date().toISOString(),
    metrics: { likes: 0, retweets: 0, replies: 0 },
  });
  assert.doesNotMatch(card, /<img[^>]*javascript:/i);
  assert.match(card, /<div class="tw-avatar">B<\/div>/);
  assert.match(card, /onclick="startReply\(this\.dataset\.tweetId, this\.dataset\.username\)"/);
  assert.match(card, /onclick="openRtMenu\(event, this\.dataset\.tweetId, this\.dataset\.username\)"/);
  assert.doesNotMatch(card, /onclick="startReply\('/);
  assert.doesNotMatch(card, /onclick="openRtMenu\(event, '/);

  // openRtMenu uses DOM listeners instead of inline onclick strings
  ctx.openRtMenu(
    { stopPropagation() {}, currentTarget: { getBoundingClientRect: () => ({ left: 10, bottom: 20 }) } },
    "1');alert(1)",
    "bob');alert(2)",
  );
  const menu = ctx.document.body.children.at(-1);
  assert.equal(menu.children.length, 2);
  assert.equal(typeof menu.children[0].listeners.click, 'function');
  assert.equal(typeof menu.children[1].listeners.click, 'function');

  // Queue item.tweet_url rendering uses safeUrl()
  assert.match(html, /const u = safeUrl\(item\.tweet_url\);/);
  assert.doesNotMatch(html, /href="\$\{item\.tweet_url\}"/);
});
