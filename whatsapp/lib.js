// Pure logic for the WhatsApp channel forwarder (no WhatsApp or network access, so it is unit-testable).
const fs = require('fs');
const path = require('path');

const MIN_TEXT_LENGTH = 40;   // same threshold as the Telegram listener
const MAX_SEEN = 5000;

const newState = () => ({ initialized: [], seen: [] });

function parseChannelList(raw) {
  return String(raw || '').split(/[,\n]/).map((s) => s.trim()).filter(Boolean);
}

function matchesChannel(channel, wanted) {
  const id = channel.id && channel.id._serialized;
  const name = (channel.name || '').trim().toLowerCase();
  return wanted.some((w) => w === id || w.trim().toLowerCase() === name);
}

/** Channels you follow that are not forwarded, as "id | name": this is how a newly followed one is found. */
function notForwarded(channels, wanted) {
  return channels.filter((ch) => !matchesChannel(ch, wanted)).map((ch) => `${ch.id._serialized} | ${ch.name}`);
}

/**
 * Decide what to forward from one channel poll.
 * First sight of a channel only records what is already there (no flood of old posts).
 * Afterwards only unseen posts with enough text are returned; ids repeated inside one poll count once.
 */
function processChannel(state, channelId, messages) {
  const seen = new Set(state.seen);
  const first = !state.initialized.includes(channelId);
  const toForward = [];
  for (const m of messages) {
    const id = m.id && m.id._serialized;
    if (!id) continue;
    // A post that is still visible moves to the end of the list, or a busy channel would push a quiet one's posts off it.
    if (seen.delete(id)) { seen.add(id); continue; }
    seen.add(id);
    const text = (m.body || '').toWellFormed().trim();   // half an emoji would be refused on every try
    if (!first && text.length >= MIN_TEXT_LENGTH) toForward.push({ id, text });
  }
  return {
    toForward,
    state: {
      initialized: first ? [...state.initialized, channelId] : state.initialized,
      seen: [...seen].slice(-MAX_SEEN),
    },
  };
}

/**
 * Chromium leaves Singleton* lock symlinks in its profile. After a container is replaced they point at the old
 * hostname and Chromium refuses to start ("profile in use on another computer"). Delete them; returns how many.
 */
function clearChromiumLocks(dir) {
  let removed = 0;
  let entries;
  try { entries = fs.readdirSync(dir, { withFileTypes: true }); } catch { return 0; }
  for (const e of entries) {
    const p = path.join(dir, e.name);
    if (/^Singleton(Lock|Cookie|Socket)$/.test(e.name)) { fs.rmSync(p, { force: true }); removed++; }
    else if (e.isDirectory()) removed += clearChromiumLocks(p);
  }
  return removed;
}

const READ_STEPS = [15, 50, 100, 200];

/**
 * The newest posts of a channel, read further back only while none of them is known: that is a gap (the PC was off).
 * Posts older than the oldest known one are left out, or a deep read would forward history from before the channel was added.
 * `complete` is false when a gap is longer than the last step, so posts in it are lost. `failed`: a deeper read broke off.
 */
async function fetchNew(fetch, seenIds, initialized) {
  const known = new Set(seenIds);
  let messages = [];
  for (const limit of READ_STEPS) {
    try {
      messages = await fetch(limit);
    } catch (e) {
      if (limit === READ_STEPS[0]) throw e;
      return { messages, complete: false, failed: true };
    }
    if (!initialized) return { messages, complete: true };
    messages = [...messages].sort((a, b) => (a.timestamp || 0) - (b.timestamp || 0));
    const first = messages.findIndex((m) => m.id && known.has(m.id._serialized));
    if (first >= 0) return { messages: limit === READ_STEPS[0] ? messages : messages.slice(first), complete: true };
    if (messages.length < limit) return { messages, complete: true };   // the whole channel
  }
  return { messages, complete: false };
}

const GAP_TRIES = 10;   // polls, about half an hour

/**
 * A deeper read failed: false while it is worth waiting for the next poll, because taking the newest posts now would mark
 * the channel as caught up and lose the older ones. True when it failed too often, or a broken channel would never move on.
 */
function giveUpGap(tries, channelId, { failed }) {
  const n = failed ? (tries.get(channelId) || 0) + 1 : 0;
  if (failed && n < GAP_TRIES) { tries.set(channelId, n); return false; }
  tries.delete(channelId);
  return Boolean(failed);
}

/** For the daily summary: posts of this channel may be missing. A broken file starts over. */
function noteGap(file, channel, now = new Date()) {
  let list = [];
  try { list = JSON.parse(fs.readFileSync(file, 'utf8')); } catch { /* none yet, or broken */ }
  if (!Array.isArray(list)) list = [];
  saveState(file, [...list, { channel, at: now.toISOString() }].slice(-50));
}

const MAX_TRIES = 3;

/** Only these answers blame the post itself. Anything else (n8n down, workflow off, wrong secret) is an outage. */
const isTransient = (status) => ![400, 413, 422].includes(status);

/**
 * Forward the new posts of one channel. Every post is remembered right after its own successful forward, so one bad post
 * cannot make the earlier ones repeat. A post that fails is retried on later polls and given up after MAX_TRIES.
 * An error marked `transient` is an outage: it costs no try, and the rest of the channel waits for the next poll.
 * `forward` gets {id, text}. Returns the next state and the counts.
 */
async function deliver(state, channelId, messages, forward) {
  const { toForward, state: next } = processChannel(state, channelId, messages);
  const seen = new Set(next.seen);
  const fails = { ...(state.fails || {}) };
  let forwarded = 0, failed = 0;
  for (const [i, post] of toForward.entries()) {
    try {
      await forward(post);
      delete fails[post.id];
      forwarded += 1;
    } catch (e) {
      if (e.transient) {
        // Forget everything new from this post on, short posts too: a known one there would hide the waiting posts before it.
        const before = new Set(state.seen);
        const from = messages.findIndex((m) => m.id && m.id._serialized === post.id);
        for (const m of messages.slice(from)) if (m.id && !before.has(m.id._serialized)) seen.delete(m.id._serialized);
        failed += toForward.length - i;
        break;
      }
      failed += 1;
      fails[post.id] = (fails[post.id] || 0) + 1;
      if (fails[post.id] < MAX_TRIES) seen.delete(post.id);   // not remembered: it comes back on the next poll
      else delete fails[post.id];                              // given up
    }
  }
  return { state: { ...next, seen: [...seen].slice(-MAX_SEEN), fails }, forwarded, failed };
}

/** Missing file: a fresh start. A corrupt file (a crash mid-write) is set aside, not silently reset. */
function loadState(file) {
  let raw;
  try { raw = fs.readFileSync(file, 'utf8'); } catch (e) { if (e.code === 'ENOENT') return newState(); throw e; }
  try { return { fails: {}, ...JSON.parse(raw) }; } catch {
    fs.renameSync(file, file + '.corrupt');
    return newState();
  }
}

/** Write to a temp file and rename, so a crash leaves the old file and never a half-written one. */
function saveState(file, state) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const tmp = file + '.tmp';
  fs.writeFileSync(tmp, JSON.stringify(state));
  fs.renameSync(tmp, file);
}

/** Headers for the call to the n8n ingest webhook; the shared secret is what makes n8n accept it. */
function ingestHeaders(secret) {
  const headers = { 'Content-Type': 'application/json' };
  if (secret) headers['X-Webhook-Secret'] = secret;
  return headers;
}

module.exports = { isTransient, ingestHeaders, clearChromiumLocks, parseChannelList, matchesChannel, notForwarded, fetchNew, giveUpGap, noteGap, GAP_TRIES, processChannel, newState, deliver, loadState, saveState, MIN_TEXT_LENGTH };
