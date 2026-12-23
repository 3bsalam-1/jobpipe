// Polls the WhatsApp channels listed in WHATSAPP_CHANNELS and forwards new posts to the n8n ingest webhook.
// Read-only: it never sends anything to WhatsApp. Channel posts do not fire live events, so it polls.
const fs = require('fs');
const path = require('path');
const { Client, LocalAuth } = require('whatsapp-web.js');
const qrcode = require('qrcode-terminal');
const { parseChannelList, matchesChannel, notForwarded, fetchNew, giveUpGap, noteGap, deliver, loadState, saveState, clearChromiumLocks, ingestHeaders, isTransient } = require('./lib');

const DATA = process.env.WA_DATA_DIR || '../data';
const STATE_FILE = path.join(DATA, 'whatsapp-state.json');
const INGEST = process.env.N8N_INGEST_URL;
const WANTED = parseChannelList(process.env.WHATSAPP_CHANNELS);
const POLL_MS = Math.min(Number(process.env.WHATSAPP_POLL_SECONDS) || 180, 600) * 1000;   // the health check allows 15 minutes
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const log = (s) => console.log(`${new Date().toISOString()} ${s}`);


const cleared = clearChromiumLocks(path.join(DATA, 'wwebjs_auth'));
if (cleared) log(`removed ${cleared} stale Chromium lock file(s)`);

const client = new Client({
  authStrategy: new LocalAuth({ dataPath: path.join(DATA, 'wwebjs_auth') }),
  puppeteer: {
    headless: true,
    executablePath: process.env.PUPPETEER_EXECUTABLE_PATH || undefined,
    args: ['--no-sandbox', '--disable-dev-shm-usage'],
  },
});

client.on('qr', (qr) => { log('Scan: WhatsApp > Settings > Linked devices > Link a device'); qrcode.generate(qr, { small: true }); });
client.on('auth_failure', (m) => log('AUTH FAILURE: ' + m));
client.on('disconnected', (r) => { log('disconnected: ' + r); process.exit(1); });   // compose restarts us

async function forward(text, source) {
  let res;
  try {   // n8n answers only when the service has handled the post, AI calls included, so this can take a while
    res = await fetch(INGEST, { method: 'POST', headers: ingestHeaders(process.env.WEBHOOK_SECRET),
                                body: JSON.stringify({ text, source }), signal: AbortSignal.timeout(180000) });
  } catch (e) { throw Object.assign(new Error(`n8n not reachable (${e.message})`), { transient: true }); }
  if (!res.ok) throw Object.assign(new Error(`ingest returned ${res.status}`), { transient: isTransient(res.status) });
}

// Docker's health check: written only while channels can be read, so a poll that keeps failing shows as unhealthy.
let healthy = true;
const gapTries = new Map();
let lastUnknown = '';
let lastExtra = '';
function beat() {
  if (!healthy) return;
  try { fs.writeFileSync(path.join(DATA, 'heartbeat-whatsapp'), String(Date.now())); } catch (e) { /* health check only */ }
}

async function pollOnce(state) {
  const all = await client.getChannels();
  if (!WANTED.length) {
    log(`WHATSAPP_CHANNELS is empty. Followed channels (id | name): ${all.length}`);
    for (const ch of all) log(`  ${ch.id._serialized} | ${ch.name}`);
    return state;
  }
  const unknown = WANTED.filter((w) => !all.some((ch) => matchesChannel(ch, [w])));
  if (unknown.length && unknown.join() !== lastUnknown) log(`WHATSAPP_CHANNELS names no channel you follow: ${unknown.join(', ')}`);
  lastUnknown = unknown.join();
  const extra = notForwarded(all, WANTED).join('; ');
  if (extra && extra !== lastExtra) log(`followed but not forwarded (add the id to WHATSAPP_CHANNELS): ${extra}`);
  lastExtra = extra;
  const chosen = all.filter((ch) => matchesChannel(ch, WANTED));
  if (!chosen.length) throw new Error('no followed channel matches WHATSAPP_CHANNELS');
  let readable = 0;
  for (const ch of chosen) {
    try {
      const id = ch.id._serialized;
      const got = await fetchNew((limit) => ch.fetchMessages({ limit }), state.seen, state.initialized.includes(id));
      const { messages: msgs, complete } = got;
      const giveUp = giveUpGap(gapTries, id, got);
      if (got.failed && !giveUp) { readable += 1; log(`${ch.name}: could not read back to the last known post, trying again next poll`); beat(); continue; }
      if (msgs.length > 15) log(`${ch.name}: catching up, reading the last ${msgs.length} posts`);
      if (!complete) log(`${ch.name}: nothing known in the last ${msgs.length} posts, older ones may have been missed`);
      if (!complete) noteGap(path.join(DATA, 'gaps.json'), ch.name);
      const r = await deliver(state, ch.id._serialized, msgs, (post) => forward(post.text, `whatsapp:${ch.name}`));
      if (r.forwarded) log(`${ch.name}: forwarded ${r.forwarded} new post(s)`);
      if (r.failed) log(`${ch.name}: ${r.failed} post(s) failed to forward (will retry next poll)`);
      state = r.state;
      readable += 1;
      saveState(STATE_FILE, state);
    } catch (e) { log(`${ch.name}: ${e.message} (will retry next poll)`); }
    beat();
  }
  if (!readable) throw new Error('no channel could be read');
  return state;
}

client.on('ready', async () => {
  log(`ready; watching ${WANTED.length || 'no'} channel(s); poll every ${POLL_MS / 1000}s`);
  await sleep(30000);                        // channels sync lazily after login
  let state = loadState(STATE_FILE);
  for (;;) {
    try { state = await pollOnce(state); healthy = true; } catch (e) { healthy = false; log('poll failed: ' + e.message); }
    beat();
    await sleep(POLL_MS);
  }
});

if (!INGEST) { console.error('N8N_INGEST_URL is not set'); process.exit(2); }
if ((process.env.WEBHOOK_SECRET || '').length < 16) { console.error('WEBHOOK_SECRET in .env must be at least 16 random characters'); process.exit(2); }
client.initialize();
