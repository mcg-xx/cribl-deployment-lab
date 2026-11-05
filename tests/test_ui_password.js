'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8').replace(/\ninitialize\(\);\s*$/, '');

function fixture({ unavailable = false, missingClipboardItem = false, denied = false, missing = false, switched = false, delayed = false } = {}) {
  const elements = new Map();
  function element(selector) {
    if (!elements.has(selector)) elements.set(selector, {
      value: '', textContent: '', open: false, listeners: {},
      classList: { toggle() {}, add() {} },
      addEventListener(event, listener) { this.listeners[event] = listener; },
      replaceChildren() {},
    });
    return elements.get(selector);
  }
  const requests = [], clipboard = [], writes = [];
  let state, releaseFetch;
  const responseReady = new Promise((resolve) => { releaseFetch = resolve; });
  if (!delayed) releaseFetch();
  const context = vm.createContext({
    document: { querySelector: element, querySelectorAll: () => [] },
    Blob,
    ClipboardItem: missingClipboardItem ? undefined : class {
      constructor(data) { this.data = data; }
    },
    navigator: { clipboard: unavailable ? undefined : { async write(items) {
      assert.equal(element('#copy-password').disabled, true);
      writes.push(items);
      if (denied) throw new Error('Permission denied');
      const contents = await items[0].data['text/plain'];
      assert.equal(contents.type, 'text/plain');
      clipboard.push(await contents.text());
    } } },
    async fetch(url, options) {
      requests.push({ url, headers: options.headers, data: JSON.parse(options.body) });
      await responseReady;
      if (switched) state.status.deployment.workdir = '/tmp/other_4170';
      return { ok: !missing, async json() {
        return missing ? { error: 'The admin password is not available yet.' } : { password: 'test-secret' };
      } };
    },
  });
  vm.runInContext(source, context);
  vm.runInContext(`
    state.config = { csrfToken: 'test-token', features: [], workdir: '/tmp/stale', exitMode: 'keep' };
    state.status = { docker: { available: true }, deployment: { exists: true, features: ['stack'], workdir: '/tmp/labs_4170' }, containers: [] };
    state.connected = true;
    updateControls();
  `, context);
  state = vm.runInContext('state', context);
  return { element, requests, clipboard, writes, state, releaseFetch, updateControls: context.updateControls,
    click: () => element('#copy-password').listeners.click() };
}

test('copy starts during the click, reads the selected deployment on demand, and keeps the password out of the UI and state', async () => {
  const page = fixture({ delayed: true });
  assert.equal(page.requests.length, 0);
  const copying = page.click();
  assert.equal(page.writes.length, 1);
  assert.equal(page.requests.length, 1);
  assert.deepEqual(page.clipboard, []);
  page.releaseFetch();
  await copying;
  assert.deepEqual(page.clipboard, ['test-secret']);
  assert.equal(page.requests[0].url, '/api/password');
  assert.deepEqual(page.requests[0].data, { workdir: '/tmp/labs_4170' });
  assert.equal(page.requests[0].headers['X-CSRF-Token'], 'test-token');
  assert.match(page.element('#notice').textContent, /copied to clipboard/);
  assert.ok(!page.element('#notice').textContent.includes('test-secret'));
  assert.ok(!JSON.stringify(page.state).includes('test-secret'));
  assert.equal(page.element('#copy-password').disabled, false);
});

for (const [options, expected] of [
  [{ unavailable: true }, /Clipboard access is unavailable/],
  [{ missingClipboardItem: true }, /Clipboard access is unavailable/],
  [{ denied: true }, /Clipboard access was denied/],
  [{ missing: true }, /password is not available yet/],
  [{ switched: true }, /selected deployment changed/],
]) {
  test(`copy reports ${Object.keys(options)[0]} without copying or showing the password`, async () => {
    const page = fixture(options);
    await page.click();
    assert.deepEqual(page.clipboard, []);
    assert.match(page.element('#notice').textContent, expected);
    assert.ok(!page.element('#notice').textContent.includes('test-secret'));
    assert.equal(page.state.copyingPassword, false);
    assert.equal(page.element('#copy-password').disabled, false);
    if (options.unavailable || options.missingClipboardItem) assert.equal(page.requests.length, 0);
  });
}

for (const [options, expected] of [
  [{ missing: true }, /password is not available yet/],
  [{ switched: true }, /selected deployment changed/],
]) {
  test(`copy handles delayed ${Object.keys(options)[0]} errors after clipboard permission is rejected`, async () => {
    const page = fixture({ ...options, denied: true, delayed: true });
    const copying = page.click();
    await new Promise(setImmediate);
    page.releaseFetch();
    await copying;
    await new Promise(setImmediate);
    assert.deepEqual(page.clipboard, []);
    assert.match(page.element('#notice').textContent, expected);
    assert.equal(page.state.copyingPassword, false);
  });
}

test('copy is disabled before deployment, when disconnected, and while setup or exit is running', async () => {
  for (const change of [
    (state) => { state.status.deployment.exists = false; },
    (state) => { state.connected = false; },
    (state) => { state.status.job = { status: 'running' }; },
    (state) => { state.exiting = true; },
    (state) => { state.copyingPassword = true; },
  ]) {
    const page = fixture();
    change(page.state);
    page.updateControls();
    assert.equal(page.element('#copy-password').disabled, true);
    await page.click();
    assert.deepEqual(page.requests, []);
  }
});
