import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

// Exercise the inline UI handler without booting the page or accessing the network.
const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
const [handler] = html.match(/async function cancelScheduled\(id\) \{[\s\S]*?\n  \}/);

for (const [status, body, expected] of [
  [500, { error: 'Cannot cancel: status is posting' }, ['Error: Cannot cancel: status is posting', true]],
  [200, {}, ['Error: Cancellation not confirmed', true]],
  [200, { ok: true }, ['Cancelled', false]],
]) {
  test(`queue cancellation with HTTP ${status} shows ${expected[0]}`, async () => {
    const messages = [];
    let refreshes = 0;
    const cancel = runInNewContext(`(${handler})`, {
      API: '',
      fetch: async (url, options) => {
        assert.equal(url, '/queue/abc');
        assert.equal(options.method, 'DELETE');
        return Response.json(body, { status });
      },
      toast: (message, error = false) => messages.push([message, error]),
      loadQueue: () => refreshes++,
    });
    await cancel('abc');
    assert.deepEqual(messages, [expected]);
    assert.equal(refreshes, 1);
  });
}
