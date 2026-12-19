import test from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, rmSync, mkdirSync, writeFileSync, symlinkSync, readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const SERVER_PATH = join(ROOT, 'server.js');
const INDEX_PATH = join(ROOT, 'index.html');

function makeMultipart(filename, content, contentType = 'application/octet-stream') {
  const boundary = '----secTestBoundary12345';
  const body = Buffer.concat([
    Buffer.from(
      `--${boundary}\r\n` +
      `Content-Disposition: form-data; name="file"; filename="${filename}"\r\n` +
      `Content-Type: ${contentType}\r\n\r\n`
    ),
    content,
    Buffer.from(`\r\n--${boundary}--\r\n`),
  ]);
  return { boundary, body };
}

test('server.js security hardening: CORS, headers, /media, upload allowlist, body cap, query clamp, generic 500', async () => {
  const scratchHome = mkdtempSync(join(tmpdir(), 'amber-x-sec-test-'));
  const dataDir = join(scratchHome, '.local', 'share', 'x-vibepoastry');
  const mediaDir = join(dataDir, 'media');
  mkdirSync(mediaDir, { recursive: true });

  const outsideFile = join(scratchHome, 'secret.txt');
  writeFileSync(outsideFile, 'do-not-leak');
  symlinkSync(outsideFile, join(mediaDir, 'escape.png'));
  writeFileSync(join(mediaDir, 'evil.html'), '<script>alert(1)</script>');
  writeFileSync(join(mediaDir, 'vector.svg'), '<svg onload="alert(1)"/>');
  writeFileSync(join(mediaDir, 'ok.png'), Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]));

  const port = 13932;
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

  // Optional mock VPS on 127.0.0.1:8142 to verify /tweets and /activity count clamping live.
  const vpsPaths = [];
  let mockVps = null;
  try {
    mockVps = http.createServer((req, res) => {
      vpsPaths.push(req.url);
      if (req.url === '/queue') {
        res.writeHead(500, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ detail: 'secret-vps-stack' }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({ ok: true, tweets: [], mentions: [] }));
    });
    await new Promise((resolve, reject) => {
      mockVps.once('error', reject);
      mockVps.listen(8142, '127.0.0.1', resolve);
    });
  } catch {
    mockVps = null;
  }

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
    clearTimeout(startupTimer);

    const base = `http://127.0.0.1:${port}`;

    // 1. CORS: evil origin gets no ACAO; exact loopback origin gets echoed; Vary: Origin always set
    const evilCors = await fetch(`${base}/drafts`, { headers: { Origin: 'https://evil.example' } });
    assert.equal(evilCors.status, 200);
    assert.equal(evilCors.headers.get('access-control-allow-origin'), null);
    assert.equal(evilCors.headers.get('vary'), 'Origin');
    assert.equal(evilCors.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(evilCors.headers.get('x-frame-options'), 'DENY');
    assert.equal(evilCors.headers.get('referrer-policy'), 'strict-origin-when-cross-origin');
    assert.equal(evilCors.headers.get('cache-control'), 'no-store');

    const evilOpt = await fetch(`${base}/drafts`, {
      method: 'OPTIONS',
      headers: { Origin: 'https://evil.example' },
    });
    assert.equal(evilOpt.status, 204);
    assert.equal(evilOpt.headers.get('access-control-allow-origin'), null);
    assert.equal(evilOpt.headers.get('vary'), 'Origin');

    for (const allowed of [`http://127.0.0.1:${port}`, `http://localhost:${port}`]) {
      const okCors = await fetch(`${base}/drafts`, { headers: { Origin: allowed } });
      assert.equal(okCors.headers.get('access-control-allow-origin'), allowed);
      assert.equal(okCors.headers.get('vary'), 'Origin');
    }

    // 2. /media/* traversal, invalid encoding, symlink escape, and attachment disposition
    for (const badPath of [
      '/media/../../secret.txt',
      '/media/..%2f..%2fsecret.txt',
      '/media/escape.png',
      '/media/missing.png',
    ]) {
      const r = await fetch(`${base}${badPath}`);
      assert.equal(r.status, 404, `Expected 404 for ${badPath}`);
    }
    const badEnc = await fetch(`${base}/media/%E0%A4%A`);
    assert.equal(badEnc.status, 400);

    const htmlMedia = await fetch(`${base}/media/evil.html`);
    assert.equal(htmlMedia.status, 200);
    assert.equal(htmlMedia.headers.get('x-content-type-options'), 'nosniff');
    assert.match(htmlMedia.headers.get('content-disposition') || '', /^attachment;/);

    const svgMedia = await fetch(`${base}/media/vector.svg`);
    assert.equal(svgMedia.status, 200);
    assert.equal(svgMedia.headers.get('x-content-type-options'), 'nosniff');
    assert.match(svgMedia.headers.get('content-disposition') || '', /^attachment;/);

    const pngMedia = await fetch(`${base}/media/ok.png`);
    assert.equal(pngMedia.status, 200);
    assert.equal(pngMedia.headers.get('content-type'), 'image/png');
    assert.equal(pngMedia.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(pngMedia.headers.get('content-disposition'), null);

    // 3. Static index.html carries baseline security headers
    const home = await fetch(`${base}/`);
    assert.equal(home.status, 200);
    assert.equal(home.headers.get('x-content-type-options'), 'nosniff');
    assert.equal(home.headers.get('x-frame-options'), 'DENY');
    assert.equal(home.headers.get('referrer-policy'), 'strict-origin-when-cross-origin');

    // 4. Upload extension allowlist on POST /drafts/:id/media and POST /assets
    const created = await fetch(`${base}/drafts`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: 'hello' }),
    });
    assert.equal(created.status, 201);
    const { id: draftId } = await created.json();

    for (const badName of ['x.html', 'x.svg', 'x.js', 'x.htm']) {
      const mp = makeMultipart(badName, Buffer.from('bad'));
      const rDraftMedia = await fetch(`${base}/drafts/${draftId}/media`, {
        method: 'POST',
        headers: { 'Content-Type': `multipart/form-data; boundary=${mp.boundary}` },
        body: mp.body,
      });
      assert.equal(rDraftMedia.status, 400, `draft media should reject ${badName}`);

      const rAsset = await fetch(`${base}/assets`, {
        method: 'POST',
        headers: { 'Content-Type': `multipart/form-data; boundary=${mp.boundary}` },
        body: mp.body,
      });
      assert.equal(rAsset.status, 400, `assets should reject ${badName}`);
    }

    const okPng = makeMultipart('pic.png', Buffer.from([0x89, 0x50, 0x4e, 0x47]), 'image/png');
    assert.equal((await fetch(`${base}/drafts/${draftId}/media`, {
      method: 'POST',
      headers: { 'Content-Type': `multipart/form-data; boundary=${okPng.boundary}` },
      body: okPng.body,
    })).status, 201);
    assert.equal((await fetch(`${base}/assets`, {
      method: 'POST',
      headers: { 'Content-Type': `multipart/form-data; boundary=${okPng.boundary}` },
      body: okPng.body,
    })).status, 201);
    const okMd = makeMultipart('note.md', Buffer.from('# hi'), 'text/markdown');
    assert.equal((await fetch(`${base}/assets`, {
      method: 'POST',
      headers: { 'Content-Type': `multipart/form-data; boundary=${okMd.boundary}` },
      body: okMd.body,
    })).status, 201);

    // 5. Body cap returns 413
    const huge = JSON.stringify({ text: 'x'.repeat(2 * 1024 * 1024 + 128) });
    const tooBig = await fetch(`${base}/drafts`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: huge,
    });
    assert.equal(tooBig.status, 413);

    // 6. Query parameter injection clamped to integer 5..100
    if (mockVps) {
      assert.equal((await fetch(`${base}/tweets?count=${encodeURIComponent('20&refresh=1')}`)).status, 200);
      assert.equal((await fetch(`${base}/tweets?count=999`)).status, 200);
      assert.equal((await fetch(`${base}/tweets?count=-5`)).status, 200);
      assert.equal((await fetch(`${base}/activity?count=${encodeURIComponent('abc')}`)).status, 200);
      assert.deepEqual(vpsPaths, [
        '/tweets?count=20',
        '/tweets?count=100',
        '/tweets?count=5',
        '/activity?count=20',
      ]);

      // 7. Generic HTTP 500 error JSON (no raw leak)
      const r500 = await fetch(`${base}/queue`);
      assert.equal(r500.status, 500);
      const body500 = await r500.text();
      assert.equal(JSON.parse(body500).error, 'Internal server error');
      assert.ok(!body500.includes('secret-vps-stack'));
    }

    // 8. Inline SVG mimeType rejected on POST /post with 400
    const badMime = await fetch(`${base}/post`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tweets: [{ text: 't', media: [{ mimeType: 'image/svg+xml', data: 'PHN2Zz4=' }] }] }),
    });
    assert.equal(badMime.status, 400);
  } finally {
    clearTimeout(startupTimer);
    if (mockVps) await new Promise(resolve => mockVps.close(resolve));
    if (server.exitCode === null && server.signalCode === null && server.pid !== undefined) {
      const exited = once(server, 'exit');
      server.kill('SIGTERM');
      await exited;
    }
    rmSync(scratchHome, { recursive: true, force: true });
  }
});

test('server.js clampCount unit behavior and generic 500 on invalid JSON/VPS error', async () => {
  const src = readFileSync(SERVER_PATH, 'utf8');
  const match = src.match(/function clampCount[\s\S]*?\n\}/);
  assert.ok(match, 'clampCount should exist in server.js');
  const clampCount = vm.runInNewContext(`(${match[0]})`);
  assert.equal(clampCount('20&refresh=1'), 20);
  assert.equal(clampCount('999'), 100);
  assert.equal(clampCount('-5'), 5);
  assert.equal(clampCount('abc'), 20);
  assert.equal(clampCount(undefined), 20);

  // Also ensure no wildcard CORS or raw e.message 500 response remains
  assert.doesNotMatch(src, /Access-Control-Allow-Origin['"]\s*,\s*['"]\*/);
  assert.doesNotMatch(src, /send\([^)]*500,\s*\{\s*error:\s*e\.message/);
});

test('index.html inline script parses and XSS helpers block dangerous URLs and SVG data URIs', () => {
  const html = readFileSync(INDEX_PATH, 'utf8');
  const m = html.match(/<script>([\s\S]*?)<\/script>/);
  assert.ok(m, 'inline script exists');
  new vm.Script(m[1], { filename: 'index.html' });

  const escMatch = m[1].match(/function esc\(t\)[\s\S]*?\n  \}/);
  const safeBlock = m[1].match(/function safeUrl\(u\)[\s\S]*?function safePreviewSrc\(img\)[\s\S]*?\n  \}/);
  assert.ok(escMatch && safeBlock);

  const ctx = {
    document: {
      createElement: () => ({
        _text: '',
        appendChild(n) { this._text = n.text; },
        get innerHTML() {
          return this._text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
        },
      }),
      createTextNode: text => ({ text }),
    },
  };
  const helpers = vm.runInNewContext(
    `${escMatch[0]}\n${safeBlock[0]}\n({ esc, safeUrl, safeImgDataUrl, safePreviewSrc });`,
    ctx
  );

  assert.equal(helpers.safeUrl('javascript:alert(1)'), '');
  assert.equal(helpers.safeUrl('data:text/html,<script>alert(1)</script>'), '');
  assert.equal(helpers.safeUrl('https://x.com/a"b'), 'https://x.com/a&quot;b');
  assert.equal(helpers.safeImgDataUrl('image/svg+xml', 'PHN2Zz4='), '');
  assert.equal(helpers.safeImgDataUrl('image/png', 'iVBORw0KGgo='), 'data:image/png;base64,iVBORw0KGgo=');
  assert.equal(helpers.safePreviewSrc({ preview: 'data:image/svg+xml;base64,PHN2Zz4=' }), '');
  assert.equal(helpers.safePreviewSrc({ preview: 'data:image/png;base64,iVBORw0KGgo=' }), 'data:image/png;base64,iVBORw0KGgo=');
});
