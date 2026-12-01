import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {runInNewContext} from 'node:vm';

const source = readFileSync(new URL('../app/app.js', import.meta.url), 'utf8');
const start = source.indexOf('async function readSelected()');
const end = source.lastIndexOf('initialize();');
const handlers = source.slice(start, end);
const cik = '0001018724';
const accession = '0001018724-26-000001';
const version = 'a'.repeat(64);

function reader() {
  const calls = [];
  const events = {};
  const elements = {
    report: {disabled: true, value: accession},
    unit: {value: 'millions'},
    retry: {},
    'research-action': {},
    loading: {},
  };
  for (const [id, elt] of Object.entries(elements)) {
    elt.addEventListener = (event, handler) => { events[id + ':' + event] = handler; };
  }
  const sandbox = {
    published: true, cik, loadID: 1, navigationMode: false,
    initial: new URLSearchParams({cik, report: accession, version}),
    reportList: [{accession, sha256: version}],
    researchInfo: {report: {status: 'retryable_failure'}},
    $: id => elements[id],
    beginLoad: () => 1,
    displayError: error => { throw error; },
    loadReports: () => calls.push(['read-list']),
    startResearch: () => calls.push(['post']),
    request: (path, params) => {
      calls.push([path, {...params}]);
      return {issuer: {cik}};
    },
    render: () => {},
    selectIssuer: (issuer, report, official, hash) => calls.push(['selected', issuer.cik, report, official, hash]),
  };
  runInNewContext(handlers, sandbox);
  return {calls, events, elements, sandbox};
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
  const {calls, events, elements} = reader();
  await events['unit:change']();
  await events['retry:click']();
  elements.report.disabled = false;
  await events['unit:change']();
  await events['report:change']();
  assert.deepEqual(calls, [
    ['read-list'], ['read-list'],
    ['/api/reader', {cik, accession, version, unit: 'millions'}],
    ['/api/reader', {cik, accession, version, unit: 'millions'}],
  ]);
  events['research-action:click']();
  assert.deepEqual(calls.at(-1), ['post']);
});
