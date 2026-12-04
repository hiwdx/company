import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {runInNewContext} from 'node:vm';

const source = readFileSync(new URL('../app/app.js', import.meta.url), 'utf8');
const functions = (first, next) => source.slice(source.indexOf(first), source.indexOf(next));
const cik = '0001018724';
const accession = '0001018724-26-000001';
const version = 'a'.repeat(64);
const historical = '0001018724-25-000001';
const historicalVersion = 'b'.repeat(64);
const origin = 'https://company.hiwd.com';
const original = report => 'https://www.sec.gov/Archives/edgar/data/1018724/' +
  report.replaceAll('-', '') + '/original.htm';

function filing(report, hash, amount) {
  const date = report === accession ? '2026-03-31' : '2025-03-31';
  const evidence = {source_url: original(report), anchor: 'revenue', period_end: date};
  return {
    issuer: {cik, label: 'Amazon'},
    document: {accession: report, original_sha256: hash, original_url: original(report),
      form: '10-Q', report_end: date, published_on: date, reviewed_on: date},
    dataset_kind: 'real_official_auto_verified',
    acquisition_mode: 'sec_on_demand',
    currency: 'USD',
    unit: '百万美元',
    accounting_label: 'US GAAP',
    narrative: [],
    segments: [],
    rows: [{metric: 'revenue', label: '销售净额', current: evidence, current_display: amount, period_label: '单季'}],
    claims: [{text: '以原文为准'}],
    metric_outcomes: [],
    sections: {announcements: {label: '披露'}, reporting: {label: '来源'}},
  };
}

function reader() {
  const calls = [];
  const events = {};
  const elements = {};
  function node(id = '') {
    return {
      hidden: id !== 'loading', disabled: false, children: [], options: [{}, {}], value: '', textContent: '',
      parentElement: {hidden: false},
      replaceChildren(...items) { this.children = items; },
      append(...items) { this.children.push(...items); },
      addEventListener(event, handler) { events[id + ':' + event] = handler; },
    };
  }
  const $ = id => elements[id] ||= node(id);
  $('report').value = accession;
  $('report').disabled = true;
  $('unit').value = 'millions';
  const link = new URL(origin + '/?cik=' + cik + '&report=' + accession + '&version=' + version + '#financials');
  const location = {href: link.href};
  const sandbox = {
    URL, location, $,
    history: {replaceState: (_a, _b, url) => { location.href = url.href; }},
    document: {querySelectorAll: () => []},
    el: (tag, className, value) => Object.assign(node(), {tag, className, textContent: value ?? ''}),
    published: true, cik, loadID: 1, navigationMode: false, model: null, lastAttempt: null,
    section: 'financials', sections: ['overview', 'financials', 'announcements', 'reporting'], currentIssuer: {cik},
    continuousResearch: false, continuousReason: null, coverageInfo: null,
    currencyNames: {USD: '美元'}, factStatuses: {},
    sourceStatuses: {research_operator_stopped: '研究已暂停'},
    initial: link.searchParams,
    reportList: [{accession, sha256: version}],
    researchInfo: {report: {status: 'retryable_failure'}},
    displaySecurities: () => {},
    startResearch: () => calls.push(['post', sandbox.publicResearchAccession]),
    request: (path, params) => {
      calls.push([path, {...params}]);
      return filing(accession, version, '111.11');
    },
    selectIssuer: (issuer, report, official, hash) => calls.push(['selected', issuer.cik, report, official, hash]),
  };
  runInNewContext([
    functions('function sourceLink(', "\ndocument.querySelectorAll('[data-section]').forEach"),
    functions('function beginLoad(', 'function displaySecurities('),
    functions('function refreshReportOptions(', 'function researchSummary('),
    functions('async function loadCachedAnnouncements(', 'async function readSelected('),
    functions('async function readSelected(', '\ninitialize();'),
  ].join('\n'), sandbox);
  const loadReports = sandbox.loadReports;
  sandbox.loadReports = () => calls.push(['read-list']);
  return {calls, events, elements, sandbox, $, loadReports};
}

function assertPending(sandbox, $) {
  assert.equal(sandbox.model, null);
  assert.equal($('overview').hidden, true);
  assert.equal($('financials').hidden, true);
  assert.equal($('announcements').hidden, true);
  assert.equal($('reporting').hidden, true);
  assert.equal($('loading').hidden, true);
  assert.equal($('error').hidden, false);
  assert.match($('error-description').textContent, /尚未通过核验/);
  assert.equal($('error-source').children[0].href, original(historical));
  const url = new URL(sandbox.location.href);
  assert.equal(url.searchParams.get('report'), historical);
  assert.equal(url.searchParams.has('version'), false);
}

function seePendingInSelector(sandbox, $) {
  sandbox.continuousResearch = true;
  sandbox.reportList = [{accession, sha256: version},
    {accession: historical, status: 'discovered', original_url: original(historical)}];
  $('report').disabled = false;
}

test('public share link reads the exact accession and version without the research route', async () => {
  const {calls, sandbox} = reader();
  sandbox.cik = '';
  await sandbox.initialize();
  assert.deepEqual(calls, [
    ['/api/reader', {cik, accession, version}],
    ['selected', cik, accession, false, version],
  ]);
});

test('public unit changes and retries only read data; only the report button submits', async () => {
  const {calls, events, $} = reader();
  await events['unit:change']();
  await events['retry:click']();
  $('report').disabled = false;
  await events['unit:change']();
  await events['report:change']();
  assert.deepEqual(calls, [
    ['read-list'], ['read-list'],
    ['/api/reader', {cik, accession, version, unit: 'millions'}],
    ['/api/reader', {cik, accession, version, unit: 'millions'}],
  ]);
  events['research-action:click']();
  assert.deepEqual(calls.at(-1), ['post', undefined]);
});

test('a pending historical selection hides the previous figures and links only its own original', async () => {
  const {calls, events, sandbox, $} = reader();
  seePendingInSelector(sandbox, $);
  sandbox.render(filing(accession, version, '111.11'));
  assert.equal($('financials').hidden, false);
  assert.equal($('facts-table').children.length, 1);
  assert.equal($('source-summary').children.find(item => item.tag === 'a').href, original(accession));
  $('report').value = historical;
  await events['report:change']();
  await events['unit:change']();
  await events['retry:click']();
  sandbox.showSection('announcements');
  assertPending(sandbox, $);
  assert.deepEqual(calls, []);
  assert.equal($('research-action').textContent, '核验所选报告');

  events['research-action:click']();
  assert.deepEqual(calls, [['post', historical]]);
  sandbox.continuousReason = 'research_operator_stopped';
  await events['report:change']();
  assert.equal($('research-action').disabled, true);
  assert.equal($('research-state').textContent, '研究已暂停');
});

test('late responses cannot render after a pending selection, and verified switches pin the selected version', async () => {
  const {calls, events, sandbox, $} = reader();
  seePendingInSelector(sandbox, $);
  sandbox.render(filing(accession, version, '111.11'));
  let deliverOld;
  sandbox.request = (path, params) => {
    calls.push([path, {...params}]);
    return new Promise(resolve => { deliverOld = resolve; });
  };
  const oldRead = events['unit:change']();
  $('report').value = historical;
  await events['report:change']();
  deliverOld(filing(accession, version, '111.11'));
  await oldRead;
  assertPending(sandbox, $);

  sandbox.reportList[1] = {accession: historical, sha256: historicalVersion, status: 'financials_verified'};
  sandbox.request = (path, params) => {
    calls.push([path, {...params}]);
    return filing(historical, historicalVersion, '22.22');
  };
  await events['report:change']();
  assert.equal($('report').value, historical);
  assert.equal($('financials').hidden, false);
  assert.equal($('facts-table').children[0].children[1].textContent, '22.22');
  assert.equal($('source-summary').children.find(item => item.tag === 'a').href, original(historical));
  assert.equal(new URL(sandbox.location.href).searchParams.get('version'), historicalVersion);
  assert.deepEqual(calls, [
    ['/api/reader', {cik, accession, version, unit: 'millions'}],
    ['/api/reader', {cik, accession: historical, version: historicalVersion, unit: 'millions'}],
  ]);
});

test('a fallback link never copies the hash of an unrelated selected report', async () => {
  const {events, sandbox, $} = reader();
  seePendingInSelector(sandbox, $);
  sandbox.researchInfo = {report: {last_verified: {accession: '0001018724-24-000001',
    report_end: '2024-03-31', sha256: 'c'.repeat(64)}}};
  sandbox.render(filing(accession, version, '111.11'));
  $('report').value = historical;
  await events['report:change']();
  const fallback = new URL($('error-source').children[2].href);
  assert.equal(fallback.searchParams.get('report'), '0001018724-24-000001');
  assert.equal(fallback.searchParams.get('version'), 'c'.repeat(64));
  delete sandbox.researchInfo.report.last_verified.sha256;
  await events['retry:click']();
  assert.equal(new URL($('error-source').children[2].href).searchParams.has('version'), false);
});

test('a response for the wrong accession or version cannot become the selected report', async () => {
  const {events, sandbox, $} = reader();
  seePendingInSelector(sandbox, $);
  sandbox.render(filing(accession, version, '111.11'));
  $('report').value = historical;
  sandbox.reportList[1] = {accession: historical, sha256: historicalVersion, status: 'financials_verified'};
  for (const incorrect of [filing(accession, historicalVersion, '111.11'),
    filing(historical, version, '22.22')]) {
    sandbox.request = () => incorrect;
    await events['report:change']();
    assert.equal(sandbox.model, null);
    assert.equal($('financials').hidden, true);
    assert.match($('error-description').textContent, /证据校验失败/);
    const url = new URL(sandbox.location.href);
    assert.equal(url.searchParams.get('report'), historical);
    assert.equal(url.searchParams.get('version'), historicalVersion);
  }
});

test('an unversioned pending link reopens the same original without substituting verified figures', async () => {
  const {calls, loadReports, sandbox, $} = reader();
  sandbox.cik = '';
  sandbox.initial = new URLSearchParams({cik, report: historical});
  sandbox.request = (path, params) => {
    calls.push([path, {...params}]);
    if (path === '/api/reader') throw Error('not_found');
    if (path === '/api/research') return {cached: {issuer: {cik}}};
    return {research_mode: 'continuous', reports: [{accession, sha256: version},
      {accession: historical, status: 'discovered', original_url: original(historical)}]};
  };
  let opened;
  sandbox.selectIssuer = (issuer, report, _official, hash) => {
    sandbox.cik = issuer.cik;
    opened = loadReports(report, hash);
  };
  await sandbox.initialize();
  await opened;
  assertPending(sandbox, $);
  assert.deepEqual(calls, [
    ['/api/reader', {cik, accession: historical}],
    ['/api/research', {cik}],
    ['/api/reports', {cik}],
  ]);
});

test('a missing selection and retries retain the requested accession and pinned version', async () => {
  const {calls, events, loadReports, sandbox, $} = reader();
  sandbox.request = (path, params) => {
    calls.push([path, {...params}]);
    if (path === '/api/reports') return {research_mode: 'continuous', reports: [
      {accession, sha256: version, original_url: original(accession)},
    ]};
    throw Error('not_found');
  };
  await loadReports(historical, historicalVersion);
  assert.equal($('report').value, historical);
  assert.match($('report').children[1].textContent, /报告暂不可用/);
  assert.equal($('error-source').children.length, 0);
  assert.equal($('financials').hidden, true);
  await events['retry:click']();
  assert.deepEqual(calls, [
    ['/api/reports', {cik}],
    ['/api/reader', {cik, accession: historical, version: historicalVersion, unit: 'millions'}],
    ['/api/reader', {cik, accession: historical, version: historicalVersion, unit: 'millions'}],
  ]);
});

test('an issuer without reports shows a concise empty state and restores report navigation later', () => {
  const {sandbox, $} = reader();
  sandbox.researchInfo = null;
  sandbox.applyReportPlan({reports: [], research_mode: 'continuous', research_reason: 'research_operator_stopped'});
  sandbox.displayError(Error('not_found'));
  assert.equal($('report').parentElement.hidden, true);
  assert.equal($('reader-sections').hidden, true);
  assert.equal($('research-action').hidden, true);
  assert.equal($('retry').hidden, true);
  assert.equal($('error-title').textContent, '暂无已核验财报');
  assert.equal($('error-description').textContent, '已找到发行人，尚未收录可读报告。');
  assert.equal($('provenance-mode').textContent, '');
  sandbox.applyReportPlan({reports: [{accession, form: '10-Q', label: '报告'}], research_mode: 'continuous', research_reason: null});
  assert.equal($('report').parentElement.hidden, false);
  assert.equal($('reader-sections').hidden, false);
  assert.equal($('research-action').hidden, false);
  sandbox.render(filing(accession, version, '111.11'));
  assert.equal($('snapshot-label').hidden, false);
});

test('a failed report read remains distinguishable from an empty issuer', () => {
  const {sandbox, $} = reader();
  sandbox.displayError(Error('evidence_validation_failed'));
  assert.equal($('error-title').textContent, '暂时无法读取这份财报');
  assert.equal($('retry').hidden, false);
  assert.match($('error-description').textContent, /校验失败/);
});

test('opening an issuer moves focus away from the search field for single and multiple results', async () => {
  for (const count of [1, 2]) {
    const nodes = {};
    const node = () => ({hidden: false, value: '', textContent: '', children: [],
      replaceChildren() { this.children = []; },
      append(child) { this.children.push(child); },
      addEventListener(_event, handler) { this.handler = handler; },
      querySelector() { return this.children[0]?.children[0]; },
      focus() { focused = this; }});
    const $ = id => nodes[id] ||= node();
    let focused;
    $('company-query').value = 'test';
    const issuer = {name: 'Example', securities: [{ticker: 'TEST', exchange: 'NYSE', type: '普通股'}]};
    const ctx = {$, searchID: 0, published: true, sourceStatuses: {},
      request: async () => ({scope: 'sec_directory', candidates: Array(count).fill(issuer)}),
      selectIssuer() {}, selectNavigation() {}, el: () => node()};
    runInNewContext(functions('async function findCompanies(', "\n$('search-form').addEventListener"), ctx);
    await ctx.findCompanies({preventDefault() {}});
    if (count > 1) $('search-results').children[0].children[0].handler();
    assert.equal(focused, $('company-title'));
    assert.equal($('company-title').tabIndex, -1);
    assert.notEqual(focused, $('company-query'));
  }
});

test('coverage distinguishes incomplete history, unsupported forms and failed reads without posting', async () => {
  const {calls, events, sandbox, $} = reader();
  sandbox.continuousResearch = true;
  sandbox.applyReportPlan({research_mode: 'continuous', research_reason: null,
    coverage: {annual_found: 1, interim_found: 0, coverage_state: 'incomplete',
      interim_classification: 'unsupported', amendment_accessions: ['revision'], financials_verified_count: 1,
      document_only_count: 1, pending_count: 2, source_cutoff: '2026-11-27', stale: true},
    reports: [{accession, sha256: version, form: '10-K', label: '2026', status: 'financials_verified'},
      {accession: historical, form: '20-F', label: '2025', status: 'unsupported', original_url: original(historical)}]}, accession);
  assert.match($('coverage-state').textContent, /目录尚未查全/);
  assert.match($('coverage-state').textContent, /财务已核验 1 · 仅原文 1 · 待核验 2/);
  assert.match($('coverage-state').textContent, /申报目录截至 2026-11-27 · 目录已过期/);
  assert.match($('coverage-state').textContent, /暂不支持/);
  assert.match($('coverage-state').textContent, /修订或冲突待审 1/);
  assert.equal($('research-action').textContent, '继续发现历史报告');
  $('report').value = historical;
  await events['report:change']();
  assert.equal($('research-action').hidden, true);
  assert.equal($('error-title').textContent, '暂时无法读取这份财报');
  assert.equal($('error-description').textContent, '当前目录或财报格式暂未支持。');
  assert.deepEqual(calls, []);
  sandbox.reportList[1].status = 'failed';
  await events['report:change']();
  assert.equal($('research-action').textContent, '核验所选报告');
  assert.match($('error-description').textContent, /失败/);
  assert.deepEqual(calls, []);
});

test('revenue composition renders shares, units and evidence, then clears on another report', async () => {
  const {calls, events, sandbox, $} = reader();
  const component = {source_url: original(accession), anchor: 'component', period_end: '2026-03-31'};
  const total = {source_url: original(accession), anchor: 'total', period_end: '2026-03-31'};
  const withComposition = unit => {
    const data = filing(accession, version, '111.11');
    data.unit = unit === 'millions' ? '百万美元' : '亿美元';
    data.segment_groups = [{dimension: '业务分部', total, items: [{
      name: '业务 A', amount: unit === 'millions' ? '12,345.00' : '123.45',
      share: '60.00', fact: component,
    }]}];
    return data;
  };
  sandbox.reportList = [{accession, sha256: version},
    {accession: historical, sha256: historicalVersion, status: 'financials_verified'}];
  sandbox.request = (path, params) => {
    calls.push([path, {...params}]);
    return params.accession === historical ? filing(historical, historicalVersion, '22.22')
      : withComposition(params.unit);
  };
  $('report').disabled = false;
  $('unit').value = 'millions';
  await events['unit:change']();
  let lines = $('composition').children;
  assert.match(lines[0].textContent, /业务分部/);
  assert.equal(lines[0].children[0].href, original(accession) + '#total');
  assert.equal(lines[1].children[0].textContent, '业务 A');
  assert.equal(lines[1].children[1].textContent, '12,345.00 百万美元 · 60.00%');
  assert.equal(lines[1].children[2].href, original(accession) + '#component');

  $('unit').value = 'hundred_millions';
  await events['unit:change']();
  lines = $('composition').children;
  assert.equal(lines[1].children[1].textContent, '123.45 亿美元 · 60.00%');
  assert.equal(lines[1].children[2].href, original(accession) + '#component');

  $('report').value = historical;
  await events['report:change']();
  lines = $('composition').children;
  assert.equal(lines.length, 1);
  assert.equal(lines[0].textContent, '该报告的收入构成尚未核验。');
  assert.deepEqual(calls.map(call => call[0]), ['/api/reader', '/api/reader', '/api/reader']);
  assert.equal(calls[2][1].version, historicalVersion);
});

test('cached official announcements are read without starting research and disclose stale coverage', async () => {
  const {calls, sandbox, $} = reader();
  const item = {accession, form: '8-K/A', published_on: '2026-03-20',
    original_url: original(accession), is_amendment: true,
    items: [{code: '2.02', label: '经营结果及财务状况'}], summary: '公司向 SEC 提交当前报告。'};
  const foreign = {...item, accession: historical, form: '6-K', is_amendment: false,
    original_url: original(historical), items: [], summary: '公司向 SEC 报送外国私人发行人报告。'};
  sandbox.request = async (path, params) => {
    calls.push([path, {...params}]);
    return {status: 'stale', issuer: {cik}, announcements: {
      start: '2026-01-01', end: '2026-03-31', state: 'observed', entries: [item, foreign]}};
  };
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.match($('announcement-state').textContent, /2026-01-01 至 2026-03-31/);
  assert.match($('announcement-state').textContent, /缓存已过期/);
  const cards = $('filing-record').children;
  assert.equal(cards.length, 2);
  assert.equal(cards[0].children[0].children[0].textContent, '经营结果及财务状况 · 修订');
  assert.equal(cards[0].children[1].href, original(accession));
  assert.equal(cards[1].children[0].children[0].textContent, '外国私人发行人报告');
  assert.equal(cards[1].children[1].href, original(historical));
  assert.deepEqual(calls.map(c => c[0]), ['/api/research']);
});

test('announcement cache errors, invalid sources and issuer switches fail closed', async () => {
  const {calls, sandbox, $} = reader();
  sandbox.request = async (path, params) => {
    calls.push([path, {...params}]);
    return {status: 'complete', issuer: {cik}, announcements: {
      start: '2026-01-01', end: '2026-03-31', state: 'partial', entries: [
        {accession, form: '8-K', published_on: '2026-03-20', items: [],
          original_url: 'https://example.org/not-official.htm'},
      ]}};
  };
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.match($('announcement-state').textContent, /全部公告来源校验失败/);
  assert.equal($('filing-record').children.length, 0);
  let resolveOld;
  sandbox.request = () => new Promise(resolve => {resolveOld = resolve;});
  const pending = sandbox.loadCachedAnnouncements(cik, 1);
  sandbox.cik = '0000000001';
  resolveOld({status: 'complete', issuer: {cik}, announcements: {entries: []}});
  await pending;
  assert.match($('announcement-state').textContent, /全部公告来源校验失败/);
  assert.equal(calls.length, 1);
});

test('opening announcements requests cached status only, and never posts research', async () => {
  const {calls, sandbox, $} = reader();
  sandbox.request = async (path, params) => { calls.push([path, {...params}]); return {status: 'not_requested'}; };
  sandbox.showSection('announcements', true);
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, [['/api/research', {cik}]]);
  assert.match($('announcement-state').textContent, /暂无已缓存公告/);
});

test('missing cache restores the selected filing and clears earlier announcement cards', async () => {
  const {sandbox, $} = reader();
  const data = filing(accession, version, '111.11');
  sandbox.render(data);
  sandbox.request = async () => ({status: 'complete', issuer: {cik}, announcements: {
    start: '2026-01-01', end: '2026-03-31', state: 'observed', entries: [{
      accession, form: '8-K', published_on: '2026-03-20', original_url: original(accession),
      is_amendment: false, items: [], summary: '公司向 SEC 提交当前报告。'}]}});
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.equal($('filing-record').children[0].tag, 'article');
  sandbox.request = async () => ({status: 'not_requested'});
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.match($('announcement-state').textContent, /暂无已缓存公告/);
  assert.equal($('filing-record').children.length, 1);
  assert.equal($('filing-record').children[0].children[1].href, original(accession));
});

test('pending and failed status do not hide stale nested cache age', async () => {
  for (const status of ['pending', 'failed']) {
    const {sandbox, $, calls} = reader();
    const cached = {status: 'complete', freshness: 'fresh', issuer: {cik}, announcements: {
      start: '2026-01-01', end: '2026-03-31', state: 'observed', entries: []}};
    sandbox.request = async (path, params) => {
      calls.push([path, {...params}]);
      return {status, cached, announcement_cache_freshness: 'stale'};
    };
    await sandbox.loadCachedAnnouncements(cik, 1);
    assert.match($('announcement-state').textContent, /缓存已过期/);
    assert.match($('announcement-state').textContent, status === 'pending' ? /研究进行中/ : /更新失败/);
    assert.deepEqual(calls.map(call => call[0]), ['/api/research']);
  }
});

test('invalid window, malformed entries and all-invalid sources restore report and attachments', async () => {
  for (const kind of ['window', 'format', 'sources']) {
    const {sandbox, $} = reader();
    const data = filing(accession, version, '111.11');
    data.document.attachments = [{label: '财报附件', url: original(accession)}];
    sandbox.render(data);
    const announcement = {start: '2026-01-01', end: '2026-03-31', state: 'observed', entries: []};
    if (kind === 'window') announcement.start = '2026-03-30';
    if (kind === 'format') announcement.entries = 'invalid';
    if (kind === 'sources') announcement.entries = [{accession, form: '8-K', published_on: '2026-03-20',
      original_url: 'https://invalid.example/filing.htm', is_amendment: false, items: []}];
    sandbox.request = async () => ({status: 'complete', issuer: {cik},
      announcements: announcement, announcement_cache_freshness: 'fresh'});
    await sandbox.loadCachedAnnouncements(cik, 1);
    assert.match($('announcement-state').textContent, kind === 'window' ? /时间窗无效/ :
      kind === 'format' ? /格式无效/ : /全部公告来源校验失败/);
    const refs = $('filing-record').children;
    assert.equal(refs.length, 2);
    assert.equal(refs[0].children[1].href, original(accession));
    assert.equal(refs[1].children[0].href, original(accession));
  }
});

test('partially invalid announcements retain valid entries with an explicit omission warning', async () => {
  const {sandbox, $} = reader();
  const valid = {accession, form: '8-K', published_on: '2026-03-20', original_url: original(accession),
    is_amendment: false, items: [], summary: '公司向 SEC 提交当前报告。'};
  sandbox.request = async () => ({status: 'complete', issuer: {cik}, announcement_cache_freshness: 'fresh',
    announcements: {start: '2026-01-01', end: '2026-03-31', state: 'observed',
      entries: [valid, {...valid, original_url: 'https://invalid.example/bad.htm'}]}});
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.match($('announcement-state').textContent, /部分公告来源未通过校验/);
  assert.equal($('filing-record').children[0].children[1].href, original(accession));
  assert.match($('filing-record').children[1].textContent, /已隐藏/);
});

test('malformed announcement objects recover the report instead of saying there is no cache', async () => {
  for (const bad of [null, 'invalid', []]) {
    const {sandbox, $} = reader();
    sandbox.render(filing(accession, version, '111.11'));
    sandbox.request = async () => ({status: 'complete', issuer: {cik}, announcements: bad});
    await sandbox.loadCachedAnnouncements(cik, 1);
    assert.match($('announcement-state').textContent, /公告缓存格式无效/);
    assert.equal($('filing-record').children[0].children[1].href, original(accession));
  }
});


test('announcement filtering and date ordering reuse validated cache without another request', async () => {
  const {sandbox, $, calls, events} = reader();
  const first = {accession, form: '8-K', published_on: '2026-03-01', original_url: original(accession),
    is_amendment: false, items: [], summary: '原始公告'};
  const second = {accession: historical, form: '8-K/A', published_on: '2026-03-20',
    original_url: original(historical), is_amendment: true, items: [], summary: '修订公告'};
  sandbox.request = async (path, params) => {
    calls.push([path, {...params}]);
    return {status: 'complete', issuer: {cik}, announcement_cache_freshness: 'fresh',
      announcements: {start: '2026-01-01', end: '2026-03-31', state: 'observed',
        entries: [first, second]}};
  };
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.equal($('announcement-filter-wrap').hidden, false);
  assert.equal($('filing-record').children[0].children[1].href, original(historical));
  $('announcement-filter').value = 'originals';
  events['announcement-filter:change']();
  assert.equal($('filing-record').children.length, 1);
  assert.equal($('filing-record').children[0].children[1].href, original(accession));
  $('announcement-filter').value = 'amendments';
  events['announcement-filter:change']();
  assert.equal($('filing-record').children[0].children[1].href, original(historical));
  assert.deepEqual(calls.map(call => call[0]), ['/api/research']);
});

test('filter never conceals invalid sources and disappears when cached data is absent', async () => {
  const {sandbox, $, events} = reader();
  const valid = {accession, form: '8-K', published_on: '2026-03-01', original_url: original(accession),
    is_amendment: false, items: [], summary: '原始公告'};
  sandbox.request = async () => ({status: 'complete', issuer: {cik}, announcements: {
    start: '2026-01-01', end: '2026-03-31', state: 'observed',
    entries: [valid, {...valid, published_on: '2026-02-30'}]}});
  await sandbox.loadCachedAnnouncements(cik, 1);
  $('announcement-filter').value = 'amendments';
  events['announcement-filter:change']();
  assert.match($('announcement-state').textContent, /部分公告来源未通过校验/);
  assert.match($('filing-record').children[0].textContent, /没有已缓存公告/);
  sandbox.model = filing(accession, version, '111.11');
  sandbox.request = async () => ({status: 'not_requested'});
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.equal($('announcement-filter-wrap').hidden, true);
  assert.equal($('filing-record').children[0].children[1].href, original(accession));
});


test('malformed announcement items are isolated across filtering with no extra requests', async () => {
  const {sandbox, $, calls, events} = reader();
  const valid = {accession, form: '8-K', published_on: '2026-03-01', original_url: original(accession),
    is_amendment: false, items: [{code: '2.02', label: '经营结果及财务状况'}]};
  const bad = {...valid, accession: historical, original_url: original(historical),
    form: '8-K/A', is_amendment: true, items: [null]};
  sandbox.request = async (path, params) => {
    calls.push([path, {...params}]);
    return {status: 'complete', issuer: {cik}, announcements: {
      start: '2026-01-01', end: '2026-03-31', state: 'observed', entries: [valid, bad]}};
  };
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.equal($('filing-record').children[0].children[1].href, original(accession));
  assert.match($('announcement-state').textContent, /部分公告来源未通过校验/);
  $('announcement-filter').value = 'amendments';
  events['announcement-filter:change']();
  assert.match($('announcement-state').textContent, /部分公告来源未通过校验/);
  assert.match($('filing-record').children[0].textContent, /没有已缓存公告/);
  $('announcement-filter').value = 'originals';
  events['announcement-filter:change']();
  assert.equal($('filing-record').children[0].children[1].href, original(accession));
  assert.match($('announcement-state').textContent, /部分公告来源未通过校验/);
  assert.deepEqual(calls.map(call => call[0]), ['/api/research']);
  sandbox.model = filing(accession, version, '111.11');
  sandbox.model.document.attachments = [{label: '财报附件', url: original(accession)}];
  sandbox.request = async () => ({status: 'complete', issuer: {cik}, announcements: {
    start: '2026-01-01', end: '2026-03-31', state: 'observed', entries: [bad]}});
  await sandbox.loadCachedAnnouncements(cik, 1);
  assert.match($('announcement-state').textContent, /全部公告来源校验失败/);
  assert.equal($('filing-record').children.length, 2);
  assert.equal($('filing-record').children[0].children[1].href, original(accession));
  assert.equal($('filing-record').children[1].children[0].href, original(accession));
});

test('history renders version-specific evidence and clears when another report has no history', () => {
  const {sandbox, $, calls} = reader();
  const data = filing(accession, version, '111.11');
  const first = {accession: historical, period_start: '2024-04-01', period_end: '2025-03-31',
    value: '22.22', fact: {source_url: original(historical), anchor: 'old-revenue'}};
  const second = {accession, period_start: '2025-04-01', period_end: '2026-03-31',
    value: '111.11', fact: {source_url: original(accession), anchor: 'new-revenue'}};
  data.history_comparison = {series: [{label: '收入', sparkline: '▁█',
    excluded_conflict_periods: 0, points: [first, second]}]};
  sandbox.render(data);
  assert.equal($('history-section').hidden, false);
  const block = $('history-series').children[0];
  assert.equal(block.children[0].textContent, '收入');
  assert.match(block.children[1].textContent, /▁█/);
  const rows = block.children[2].children[0].children;
  assert.equal(rows[0].children[3].children[0].href, original(historical) + '#old-revenue');
  assert.equal(rows[1].children[3].children[0].href, original(accession) + '#new-revenue');
  sandbox.render(filing(historical, historicalVersion, '22.22'));
  assert.equal($('history-section').hidden, true);
  assert.equal($('history-series').children.length, 0);
  assert.deepEqual(calls, []);
});
