import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import {runInNewContext} from 'node:vm';

const app = readFileSync(new URL('../app/app.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../app/index.html', import.meta.url), 'utf8');
const themeCode = app.slice(app.indexOf('function setTheme('), app.indexOf('\nasync function request('));

test('footer offers only the opposite theme and persists changes', () => {
  const events = {};
  const attrs = {};
  const button = {textContent: '', setAttribute: (key, value) => attrs[key] = value,
    addEventListener: (event, fn) => events[event] = fn};
  const saved = {};
  const doc = {documentElement: {dataset: {}}};
  const sandbox = {document: doc, $: () => button,
    localStorage: {getItem: () => null, setItem: (key, value) => saved[key] = value},
    matchMedia: () => ({matches: false})};
  runInNewContext(themeCode, sandbox);
  assert.match(html, /id="theme"/);
  assert.doesNotMatch(html, /id="theme-(light|dark)"/);
  assert.equal(button.textContent, '夜间');
  assert.equal(attrs['aria-label'], '切换到夜间模式');
  events.click();
  assert.equal(doc.documentElement.dataset.theme, 'dark');
  assert.equal(button.textContent, '白天');
  assert.equal(attrs['aria-label'], '切换到白天模式');
  assert.equal(saved['hiwd-company-theme'], 'dark');
  events.click();
  assert.equal(doc.documentElement.dataset.theme, 'light');
  assert.equal(button.textContent, '夜间');
});
