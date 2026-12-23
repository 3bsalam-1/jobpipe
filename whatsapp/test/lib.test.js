const test = require('node:test');
const assert = require('node:assert');
const { parseChannelList, matchesChannel, processChannel, newState, ingestHeaders } = require('../lib');

const POST = 'We are hiring a Junior AI Engineer in Cairo. Send your CV to hr@example.com today please.';
const msg = (id, text = POST) => ({ id: { _serialized: id }, body: text, timestamp: 1 });

test('parseChannelList splits on commas and newlines, trims, drops blanks', () => {
  assert.deepStrictEqual(parseChannelList(' Job Hunters 🚀🔥 ,\n Ai Jobs,, '), ['Job Hunters 🚀🔥', 'Ai Jobs']);
  assert.deepStrictEqual(parseChannelList(''), []);
});

test('matchesChannel matches exact id or case-insensitive full name, never partial', () => {
  const ch = { name: 'Ai Jobs', id: { _serialized: '114@newsletter' } };
  assert.ok(matchesChannel(ch, ['ai jobs']));
  assert.ok(matchesChannel(ch, ['114@newsletter']));
  assert.ok(!matchesChannel(ch, ['Ai']));
  assert.ok(!matchesChannel(ch, []));
});

test('first sight of a channel only records existing posts (no backfill flood)', () => {
  const s = newState();
  const r = processChannel(s, 'c1', [msg('a'), msg('b')]);
  assert.deepStrictEqual(r.toForward, []);
  assert.ok(r.state.initialized.includes('c1') && r.state.seen.includes('a') && r.state.seen.includes('b'));
});

test('later polls forward only new, long-enough, non-duplicate posts', () => {
  let s = processChannel(newState(), 'c1', [msg('a')]).state;
  const r = processChannel(s, 'c1', [msg('a'), msg('b'), msg('b'), msg('c', 'too short'), msg('d', '')]);
  assert.deepStrictEqual(r.toForward.map((p) => p.id), ['b']);
  assert.strictEqual(r.toForward[0].text, POST);
  // a second identical poll forwards nothing
  assert.deepStrictEqual(processChannel(r.state, 'c1', [msg('a'), msg('b')]).toForward, []);
});

test('seen list is capped so the state file cannot grow forever', () => {
  let s = newState();
  const many = Array.from({ length: 6000 }, (_, i) => msg('m' + i));
  s = processChannel(s, 'c1', many).state;
  assert.ok(s.seen.length <= 5000);
});

test('clearChromiumLocks removes stale Singleton* lock files recursively and nothing else', () => {
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const { clearChromiumLocks } = require('../lib');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-'));
  fs.mkdirSync(path.join(dir, 'session', 'Default'), { recursive: true });
  const locks = ['SingletonLock', 'SingletonCookie', 'SingletonSocket'].map((n) => path.join(dir, 'session', n));
  for (const f of locks) fs.writeFileSync(f, 'stale');   // chromium makes symlinks; removal is by name (no symlink rights on Windows)
  fs.writeFileSync(path.join(dir, 'session', 'Default', 'Cookies'), 'keep');
  assert.strictEqual(clearChromiumLocks(dir), 3);
  assert.ok(locks.every((f) => !fs.existsSync(f)));
  assert.ok(fs.existsSync(path.join(dir, 'session', 'Default', 'Cookies')));
  assert.strictEqual(clearChromiumLocks(path.join(dir, 'missing')), 0);
});

const { deliver, loadState, saveState } = require('../lib');

const post = (id, text = 'We are hiring an AI Engineer in Cairo, send your CV to hr@example.com please') =>
  ({ id: { _serialized: id }, body: text });
const seeded = (...ids) => ({ initialized: ['c1'], seen: ids, fails: {} });

test('each post is remembered right after its own successful forward, so a later failure does not repeat it', async () => {
  const sent = [];
  const forward = async (p) => { if (p.id === 'b') throw new Error('ingest returned 400'); sent.push(p.id); };
  const r = await deliver(seeded('old'), 'c1', [post('a'), post('b'), post('c')], forward);
  assert.deepStrictEqual(sent, ['a', 'c']);
  assert.ok(r.state.seen.includes('a') && r.state.seen.includes('c') && !r.state.seen.includes('b'));
  const again = [];
  await deliver(r.state, 'c1', [post('a'), post('b'), post('c')], async (p) => { again.push(p.id); throw new Error('still failing'); });
  assert.deepStrictEqual(again, ['b']);   // a and c are not forwarded twice
});

test('a post that keeps failing is given up on after three tries', async () => {
  let state = seeded('old');
  for (let i = 0; i < 3; i++) state = (await deliver(state, 'c1', [post('bad')], async () => { throw new Error('x'); })).state;
  assert.ok(state.seen.includes('bad'));
});

test('state is written atomically and a corrupt file is set aside instead of silently resetting', () => {
  const fs = require('fs'); const os = require('os'); const path = require('path');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'wa-'));
  const file = path.join(dir, 'state.json');
  assert.deepStrictEqual(loadState(file).seen, []);                       // missing file: a fresh start
  saveState(file, seeded('x'));
  assert.deepStrictEqual(loadState(file).seen, ['x']);
  assert.strictEqual(fs.readdirSync(dir).filter((f) => f.endsWith('.tmp')).length, 0);
  fs.writeFileSync(file, '{"seen": ["x"');                                // truncated by a crash
  assert.deepStrictEqual(loadState(file).seen, []);
  assert.ok(fs.existsSync(file + '.corrupt'));
});

test('the ingest call carries the shared secret when one is configured', () => {
  assert.deepStrictEqual(ingestHeaders('s3cret'), { 'Content-Type': 'application/json', 'X-Webhook-Secret': 's3cret' });
  assert.deepStrictEqual(ingestHeaders(''), { 'Content-Type': 'application/json' });
});

const outage = () => Object.assign(new Error('fetch failed'), { transient: true });

test('an outage never uses up the tries of a post, and the rest of the poll waits', async () => {
  let state = seeded('old');
  let calls = 0;
  for (let i = 0; i < 6; i++) state = (await deliver(state, 'c1', [post('a'), post('b')], async () => { calls++; throw outage(); })).state;
  assert.strictEqual(calls, 6);                                           // one call per poll, not one per post
  assert.ok(!state.seen.includes('a') && !state.seen.includes('b'));
  const sent = [];
  await deliver(state, 'c1', [post('a'), post('b')], async (p) => { sent.push(p.id); });
  assert.deepStrictEqual(sent, ['a', 'b']);
});

test('only an answer that blames the post itself counts as a try', () => {
  const { isTransient } = require('../lib');
  assert.ok([403, 404, 429, 500, 502, 503].every(isTransient));           // n8n down, workflow off, wrong secret
  assert.ok([400, 413, 422].every((s) => !isTransient(s)));
});

test('followed channels that are not forwarded are listed, so a new one is easy to add', () => {
  const { notForwarded } = require('../lib');
  const ch = (id, name) => ({ id: { _serialized: id }, name });
  assert.deepStrictEqual(notForwarded([ch('1@newsletter', 'Old'), ch('2@newsletter', 'New Jobs')], ['1@newsletter']), ['2@newsletter | New Jobs']);
});

test('after a long gap it reads further back until it meets a post it knows', async () => {
  const { fetchNew } = require('../lib');
  const all = Array.from({ length: 120 }, (_, i) => ({ id: { _serialized: `m${i}` } }));   // oldest first
  const asked = [];
  const fetch = async (limit) => { asked.push(limit); return all.slice(-limit); };
  const r = await fetchNew(fetch, ['m60'], true);
  assert.deepStrictEqual(asked, [15, 50, 100]);
  assert.ok(r.complete && r.messages.length === 60 && r.messages[0].id._serialized === 'm60');   // no history from before the gap
  asked.length = 0;
  assert.ok((await fetchNew(fetch, ['m119'], true)).complete);
  assert.deepStrictEqual(asked, [15]);                              // the normal case stays one small read
  asked.length = 0;
  await fetchNew(fetch, [], false);
  assert.deepStrictEqual(asked, [15]);                              // a new channel starts from now
});

test('it says so when even the longest read meets nothing known', async () => {
  const { fetchNew } = require('../lib');
  const fetch = async (limit) => Array.from({ length: limit }, (_, i) => ({ id: { _serialized: `x${i}` } }));
  assert.strictEqual((await fetchNew(fetch, ['old'], true)).complete, false);
  const failsLater = async (limit) => { if (limit > 15) throw new Error('no history'); return fetch(15); };
  const r = await fetchNew(failsLater, ['old'], true);
  assert.ok(r.messages.length === 15 && !r.complete && r.failed);   // the newest posts are still there, and the caller is told
});

test('a short post does not hide the older posts that wait after an outage', async () => {
  const { fetchNew } = require('../lib');
  const all = [...Array.from({ length: 40 }, (_, i) => post(`old${i}`)), ...Array.from({ length: 16 }, (_, i) => post(`p${i}`)), post('s', 'ok')]
    .map((m, i) => ({ ...m, timestamp: i }));
  const fetch = async (limit) => all.slice(-limit);
  let state = seeded('old39');
  state = (await deliver(state, 'c1', (await fetchNew(fetch, state.seen, true)).messages, async () => { throw outage(); })).state;
  const got = [];
  for (let i = 0; i < 2; i++) {
    state = (await deliver(state, 'c1', (await fetchNew(fetch, state.seen, true)).messages, async (p) => { got.push(p.id); })).state;
  }
  assert.deepStrictEqual(got, Array.from({ length: 16 }, (_, i) => `p${i}`));   // all of them, once
});

test('half an emoji in a post cannot make every try fail', () => {
  const r = processChannel(seeded('old'), 'c1', [post('a', POST + ' \ud83d')]);
  assert.ok(r.toForward[0].text.isWellFormed());
});

test('a very busy channel does not make a quiet one forget what it has seen', async () => {
  const { fetchNew } = require('../lib');
  const quiet = Array.from({ length: 50 }, (_, i) => ({ ...post(`q${i}`), timestamp: i }));
  let state = { ...seeded(...quiet.map((m) => m.id._serialized)), initialized: ['c1', 'quiet'] };
  let again = 0;
  for (let k = 0; k < 6000; k += 200) {
    state = (await deliver(state, 'c1', Array.from({ length: 200 }, (_, j) => post(`b${k + j}`, 'ok')), async () => {})).state;
    const { messages } = await fetchNew(async (n) => quiet.slice(-n), state.seen, true);
    state = (await deliver(state, 'quiet', messages, async () => { again += 1; })).state;
  }
  assert.strictEqual(again, 0);
});

test('a failed deeper read is tried again before the older posts are given up', () => {
  const { giveUpGap, GAP_TRIES } = require('../lib');
  const tries = new Map();
  for (let i = 1; i < GAP_TRIES; i++) assert.strictEqual(giveUpGap(tries, 'c1', { failed: true }), false);
  assert.strictEqual(giveUpGap(tries, 'c1', { failed: true }), true);
  assert.strictEqual(giveUpGap(tries, 'c1', { failed: true }), false);   // the next gap starts counting again
  giveUpGap(tries, 'c1', { failed: false });
  assert.strictEqual(tries.size, 0);
});

test('missing posts are noted for the daily summary, and the list stays short', () => {
  const { noteGap } = require('../lib');
  const fs = require('node:fs'), os = require('node:os'), path = require('node:path');
  const file = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'gap-')), 'gaps.json');
  for (let i = 0; i < 60; i++) noteGap(file, `ch${i}`, new Date(1e12 + i));
  const list = JSON.parse(fs.readFileSync(file, 'utf8'));
  assert.ok(list.length === 50 && list.at(-1).channel === 'ch59' && list.at(-1).at.startsWith('2001-'));
  fs.writeFileSync(file, '{broken');
  noteGap(file, 'x');
  assert.strictEqual(JSON.parse(fs.readFileSync(file, 'utf8')).length, 1);
});
