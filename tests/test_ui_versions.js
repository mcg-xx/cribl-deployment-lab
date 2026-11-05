'use strict';

const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(path.join(__dirname, '../ui/app.js'), 'utf8').replace(/\ninitialize\(\);\s*$/, '');

function fixture({ previous = '4.16.1', installed = null, setup = 'cluster', features = ['stack', 'edge'], catalog = {}, error = null } = {}) {
  function element(tag) {
    return {
      tag, children: [], value: '', textContent: '', hidden: true, listeners: {},
      classList: { toggle() {} },
      addEventListener(event, handler) { this.listeners[event] = handler; },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
    };
  }
  function Option(text, value) {
    return Object.assign(element('option'), { textContent: text, value });
  }
  const select = element('select');
  let selected = null;
  Object.defineProperties(select, {
    options: { get: () => select.children.flatMap((child) => child.tag === 'optgroup' ? child.children : [child]) },
    value: {
      get: () => selected === null ? select.options[0]?.value || '' : selected,
      set: (value) => { selected = select.options.some((option) => option.value === value) ? value : ''; },
    },
  });
  select.replaceChildren = (...children) => { select.children = children; selected = null; };
  if (previous) select.append(new Option(previous, previous));
  const hint = element('p');
  const notice = element('div');
  const elements = new Map([['#version', select], ['#version-hint', hint], ['#notice', notice]]);
  function querySelector(selector) {
    if (!elements.has(selector)) elements.set(selector, element('div'));
    return elements.get(selector);
  }
  const components = features.filter((id) => id !== 'stack').map((value) => ({
    value, checked: true, parentElement: { querySelector: () => element('small') },
  }));
  const requests = [];
  const context = vm.createContext({
    document: {
      querySelector, createElement: element,
      querySelectorAll: (selector) => selector === '#components input' ? components
        : selector === '#components input:checked' ? components.filter((input) => input.checked) : [],
    },
    Option,
    async fetch(url) {
      requests.push(url);
      if (error) throw new Error(error);
      return { ok: true, async json() {
        return { versions: ['4.18.0', '4.16.1', '4.14.2'], source: 'test registry', stale: false, ...catalog };
      } };
    },
  });
  // Exercise the real loader, notices and selection handler without polling or a browser.
  vm.runInContext(source, context);
  context.state = vm.runInContext('state', context);
  Object.assign(context.state, {
    config: { exitMode: 'keep', setups: [{ id: setup, features: [], minMajor: 4 }] },
    status: { deployment: { exists: Boolean(installed), version: installed, setup, features: [] }, containers: [], docker: { available: true } },
    connected: true,
  });
  querySelector('#setup-variant').value = setup;
  querySelector('#workdir-base').value = '/tmp/labs';
  return { context, select, hint, notice, requests };
}

test('explicit refresh selects the newest compatible release and refreshes selected components', async () => {
  const page = fixture({ features: ['stack', 'edge', 'datagen'] });
  await page.context.loadVersions(true);
  assert.equal(page.select.value, '4.18.0');
  assert.equal(page.requests[0], '/api/versions?features=stack,edge,datagen&refresh=1');
  assert.match(page.hint.textContent, /Latest compatible release: 4\.18\.0\./);
  assert.equal(page.context.state.versionsLoading, false);
});

test('automatic reload preserves a compatible manual selection', async () => {
  const page = fixture();
  await page.context.loadVersions();
  assert.equal(page.select.value, '4.16.1');
  assert.equal(page.requests[0], '/api/versions?features=stack,edge');
});

test('an automatic version notice clears after a manual selection and review uses that selection', async () => {
  const page = fixture({ previous: '4.0.0' });
  await page.context.loadVersions();
  assert.equal(page.select.value, '4.18.0');
  assert.match(page.notice.textContent, /Version 4\.18\.0 is now selected/);
  assert.equal(page.notice.hidden, false);
  page.context.updateControls();
  assert.equal(page.notice.hidden, false);

  page.select.value = '4.14.2';
  page.select.listeners.change();
  assert.equal(page.notice.hidden, true);
  assert.equal(page.notice.textContent, '');
  let deployment;
  page.context.reviewDeployment = (data) => { deployment = data; };
  vm.runInContext("$('#deploy-form').listeners.submit({ preventDefault() {} })", page.context);
  assert.equal(deployment.version, '4.14.2');
});

for (const versions of [['4.19.0', '4.18.0'], []]) {
  test(`${versions.length ? 'a refreshed' : 'an empty'} catalog clears an outdated version notice`, async () => {
    const catalog = {};
    const page = fixture({ previous: '4.0.0', catalog });
    await page.context.loadVersions();
    assert.equal(page.notice.hidden, false);
    catalog.versions = versions;
    await page.context.loadVersions(true);
    assert.equal(page.select.value, versions[0] || '');
    assert.equal(page.notice.hidden, true);
  });
}

test('changing versions preserves an unrelated notice that replaced the automatic version notice', async () => {
  const page = fixture({ previous: '4.0.0' });
  await page.context.loadVersions();
  page.context.message('Connection failed', true);
  page.select.value = '4.14.2';
  page.select.listeners.change();
  assert.equal(page.notice.textContent, 'Connection failed');
  assert.equal(page.notice.hidden, false);
});

test('preset changes request the matching version catalog', async () => {
  const page = fixture({ setup: 'hybrid', features: ['stack', 'edge'] });
  await page.context.loadVersions();
  assert.equal(page.requests[0], '/api/versions?features=stack,edge&setup=hybrid');
});

test('refresh uses the component-compatible catalog even when its newest release is older', async () => {
  const page = fixture({ features: ['stack', 'datagen'], catalog: { versions: ['4.14.2', '4.14.1'] } });
  await page.context.loadVersions(true);
  assert.equal(page.select.value, '4.14.2');
  assert.equal(page.requests[0], '/api/versions?features=stack,datagen&refresh=1');
});

test('existing stacks remain pinned while the hint reports the newest available release', async () => {
  const page = fixture({ installed: '4.16.0' });
  await page.context.loadVersions(true);
  assert.equal(page.select.value, '4.16.0');
  assert.match(page.hint.textContent, /Latest compatible release: 4\.18\.0\./);
  assert.match(page.hint.textContent, /Installed: 4\.16\.0; existing stacks keep their version\./);
  assert.match(page.select.options.at(-1).textContent, /installed \(not in available catalog\)/);
});

test('new deployments can choose a different version without changing the active stack', async () => {
  const page = fixture({ installed: '4.16.0' });
  page.context.state.newDeployment = true;
  await page.context.loadVersions(true);
  assert.equal(page.select.value, '4.18.0');
  assert.equal(page.select.disabled, false);
  assert.equal(page.context.state.status.deployment.version, '4.16.0');
  assert.doesNotMatch(page.hint.textContent, /Installed:/);
});

for (const catalog of [{ stale: true }, { error: 'Registry unavailable; showing cached versions.' }]) {
  test(`refresh preserves a compatible selection without a latest claim for ${catalog.stale ? 'stale' : 'failed'} lookups`, async () => {
    const page = fixture({ catalog });
    await page.context.loadVersions(true);
    assert.equal(page.select.value, '4.16.1');
    assert.doesNotMatch(page.hint.textContent, /Latest compatible release/);
    if (catalog.error) assert.equal(page.hint.textContent, catalog.error);
  });
}

test('an empty catalog leaves no selectable release and explains why', async () => {
  const page = fixture({ catalog: { versions: [] } });
  await page.context.loadVersions(true);
  assert.equal(page.select.value, '');
  assert.equal(page.select.options[0].textContent, 'No compatible releases available');
  assert.doesNotMatch(page.hint.textContent, /Latest compatible release/);
});

test('request failures clear the unavailable selection and allow retry', async () => {
  const page = fixture({ error: 'Network unavailable' });
  await page.context.loadVersions(true);
  assert.equal(page.select.value, '');
  assert.match(page.hint.textContent, /Network unavailable.*Refresh releases to retry/);
  assert.equal(page.context.state.catalog, null);
  assert.equal(page.context.state.versionsLoading, false);
});
