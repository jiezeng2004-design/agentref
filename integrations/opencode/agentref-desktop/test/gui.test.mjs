import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { runInNewContext } from 'node:vm';

const code = readFileSync(new URL('../gui-experimental.cjs', import.meta.url), 'utf8');
const source = { ref: 'claude:session123', title: 'Synthetic', description: '/fixture' };
function fixture(choices, afterRead = () => {}) {
  const operations = [];
  const exports = {};
  const schema = { Struct() {}, Array() {} };
  runInNewContext(code, { exports, AbortController, crypto, require(name) {
    if (name === 'effect') return { Schema: schema };
    if (name === '@opencode/plugin/gui') return { Plugin: { define: x => x }, Ipc: { define: x => x } };
    throw Error('Unexpected module access from window');
  } });
  const session = { id: 'A', server: { id: 'sidecar' } };
  const screen = { composer: { quotable: () => true, attach: part => operations.push(part.text) } };
  const api = {
    list({ offset }) { operations.push(offset); return { rows: [source], more: offset === 0 }; },
    context(ref) { operations.push(ref); afterRead(session); return 'fixture body'; },
  };
  let run;
  const dispose = exports.default.setup({
    main: () => api, add: (_, def) => { run = def().run; },
    dialogs: { select: () => choices.shift() }, sessions: { current: () => session },
    screen: { current: () => screen }, toast: { show: error => assert.fail(error.description) },
  });
  return { run, operations, dispose };
}

test('cancel, unknown choice and pagination never implicitly select a session', async () => {
  for (const choice of [undefined, 'unknown']) {
    const f = fixture(['claude', choice]);
    await f.run();
    assert.deepEqual(f.operations, [0]);
  }
  const f = fixture(['claude', 'next', source.ref]);
  await f.run();
  assert.deepEqual(f.operations, [0, 50, source.ref, 'fixture body']);
});

test('a switched session or unloaded plugin receives no quote', async () => {
  const f = fixture(['claude', source.ref], session => { session.id = 'B'; });
  await f.run();
  assert.deepEqual(f.operations, [0, source.ref]);
  const g = fixture(['claude', source.ref]);
  const pending = g.run();
  g.dispose();
  await pending;
  assert.deepEqual(g.operations, []);
});
