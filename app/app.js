'use strict';

const $ = id => document.getElementById(id);
function el(tag, className = '', value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

const published = document.documentElement.dataset.runtime === 'public';
if (published) $('search-scope').textContent = '输入公司名称或证券代码，例如 AAPL、TSM、600519.SH。';
const sections = ['overview', 'financials', 'announcements', 'reporting'];
const initial = new URL(location.href).searchParams;
const currencyNames = {USD: '美元', TWD: '新台币'};
let section = sections.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'overview';
let cik = '', model = null, loadID = 0, searchID = 0;
let navigationMode = false, currentIssuer = null, selectedTicker = null, researchInfo = null, reportList = [], lastAttempt = null;
let publicResearchAllowed = false, publicResearchAccession = null;
let continuousResearch = false, continuousReason = null, coverageInfo = null;
const sourceStatuses = {
  network_disabled: 'SEC 网络访问未开启', authorization_blocked: 'SEC 拒绝访问，本轮已停止',
  rate_limited: 'SEC 限流，本轮已停止', fetch_failed: 'SEC 请求失败',
  wrong_mime: 'SEC 返回了不支持的格式', error_document: 'SEC 返回了错误页面',
  no_periodic_filing_in_window: '时间窗内未找到定期报告',
  source_validation_failed: 'SEC 目录资料未通过校验',
  daily_task_budget: '今日研究请求已达上限，请稍后再试。',
  daily_request_budget: 'SEC 请求预算已用完，本轮已停止。',
  research_operator_stopped: '新的 SEC 研究已暂停，仍可阅读已核验财报。',
  filing_outside_public_history: '这份报告不在当前可核验的历史范围内。',
  public_research_no_longer_admitted: '本次核验已停止。',
  same_issuer_already_checked_or_cooling_down: '这家公司刚完成过核验，请稍后再试。',
  upstream_stopped: 'SEC 访问已暂停，等待人工检查。',
  maintenance_worker_busy: '研究队列繁忙，请稍后重试。',
  storage_limit: '本地研究存储已达安全上限，已保留可用的核验报告。',
  task_deadline: '本次研究超过时限，已保存完成核验的报告；可稍后继续。',
  blocked: '本次研究未启动，已有核验结果仍可查看。',
  outside_public_research_scope: '该发行人暂不可按需研究。',
  public_research_window_closed: '本轮研究窗口已关闭，已核验财报仍可查看。',
  public_research_task_consumed: '本轮研究名额已使用，已核验财报仍可查看。',
  needs_semantic_review: '这份缓存需按新的主报表口径重新核验。',
  revision_pending: '修订件等待独立审核。现有已核验报告保留。',

  unsupported_filing_form: '该表单已找到，自动财务提取暂未支持',
  partial_history_latest_unproven: '历史目录存在缺口，无法确认最新报告',
  evidence_rejected: '原文或数据核验未通过', source_unavailable: 'SEC 来源暂不可用',
};
const factStatuses = {
  no_candidate: '未找到适用的标准标签', missing_same_filing_companyfacts: '同份申报的结构化旁证缺失',
  ambiguous_concept_or_period: '标签或期间不唯一', unsupported_original_number: '原文数字格式暂不支持',
  conflicting_original_values: '原文候选数值冲突', companyfacts_mismatch: '原文与结构化旁证不一致',
};

function sourceLink(text, source, cikValue, accession) {
  const url = new URL(source.source_url || source.original_url || source.url);
  const prefix = '/Archives/edgar/data/' + Number(cikValue) + '/' + accession.replaceAll('-', '') + '/';
  const filename = url.pathname.slice(prefix.length);
  if (url.origin !== 'https://www.sec.gov' || !url.pathname.startsWith(prefix) ||
      !/^[A-Za-z0-9][A-Za-z0-9_.-]*\.html?$/.test(filename) || filename.includes('..') ||
      url.username || url.password || url.search || url.hash) throw Error('invalid evidence URL');
  if (source.anchor) {
    if (!/^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,159}$/.test(source.anchor)) throw Error('invalid evidence anchor');
    url.hash = source.anchor;
  }
  const node = el('a', '', text);
  node.href = url.href;
  node.target = '_blank';
  node.rel = 'noopener noreferrer';
  return node;
}

function reportUrl(cikValue, accession, version) {
  const url = new URL(location.href);
  for (const key of ['issuer', 'security', 'report', 'version', 'proof']) url.searchParams.delete(key);
  url.searchParams.set('cik', cikValue);
  if (accession) {
    url.searchParams.set('report', accession);
    if (published && version) url.searchParams.set('version', version);
  }
  return url;
}

function showSection(next, focus = false) {
  section = sections.includes(next) ? next : 'overview';
  const pending = lastAttempt?.message === 'report_not_verified';
  for (const name of sections) {
    const available = model || (!pending && ($('loading').hidden || lastAttempt) &&
      ((name === 'announcements' && researchInfo?.announcements) || (name === 'reporting' && currentIssuer)));
    $(name).hidden = !available || name !== section;
  }
  $('error').hidden = !lastAttempt || (!pending && !['overview', 'financials'].includes(section));
  for (const button of document.querySelectorAll('[data-section]')) {
    if (button.dataset.section === section) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  if (focus && published && section === 'announcements' && cik)
    void loadCachedAnnouncements(cik, loadID);
  const url = model ? reportUrl(model.issuer.cik, model.document.accession, model.document.original_sha256)
    : new URL(location.href);
  url.hash = section;
  history.replaceState(null, '', url);
  if (focus && model) {
    const heading = $(section).querySelector('h2');
    heading.tabIndex = -1;
    heading.focus({preventScroll: true});
  }
}

document.querySelectorAll('[data-section]').forEach(button => {
  button.addEventListener('click', () => showSection(button.dataset.section, true));
});
window.addEventListener('hashchange', () => {
  if (sections.includes(location.hash.slice(1))) showSection(location.hash.slice(1));
});

function setTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $('theme').textContent = theme === 'light' ? '夜间' : '白天';
  $('theme').setAttribute('aria-label', theme === 'light' ? '切换到夜间模式' : '切换到白天模式');
  try { localStorage.setItem('hiwd-company-theme', theme); } catch (_) {}
}
let preference;
try { preference = localStorage.getItem('hiwd-company-theme'); } catch (_) {}
setTheme(preference || (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light'));
$('theme').addEventListener('click', () => setTheme(document.documentElement.dataset.theme === 'light' ? 'dark' : 'light'));

async function request(path, params, body = null) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const suffix = body ? '' : '?' + new URLSearchParams(params);
    const settings = {cache: 'no-store', signal: controller.signal};
    if (body) {
      settings.method = 'POST';
      settings.headers = {'Content-Type': 'application/json'};
      settings.body = JSON.stringify(body);
    }
    const response = await fetch(path + suffix, settings);
    const payload = await response.json();
    if (!response.ok) throw Error(payload.status || 'fetch_failed');
    return payload;
  } finally {
    clearTimeout(timeout);
  }
}

function beginLoad(accession, version) {
  model = null;
  $('history-section').hidden = true;
  $('history-series').replaceChildren();
  lastAttempt = null;
  $('error').hidden = true;
  $('error-source').replaceChildren();
  $('loading').hidden = false;
  for (const name of sections) $(name).hidden = true;
  if (published && cik) {
    $('snapshot-label').hidden = false;
    $('snapshot-label').textContent = '正在核对报告';
    $('provenance-mode').textContent = '正在核对报告来源。';
    history.replaceState(null, '', reportUrl(cik, accession, version));
  }
  return ++loadID;
}

function displayError(error) {
  const messages = {
    evidence_validation_failed: '财报证据校验失败，数字已隐藏。',
    not_found: '本地快照里未找到这份报告。',
    unsupported: '当前目录或财报格式暂未支持。',
    report_not_verified: '报告已发现，财务数字尚未通过核验。',
    ...sourceStatuses,
  };
  lastAttempt = error;
  const pending = error.message === 'report_not_verified';
  $('error-title').textContent = pending ? '这份财报尚未核验' : '暂时无法读取这份财报';
  const empty = error.message === 'not_found' && currentIssuer && !reportList.length;
  $('error-title').textContent = empty ? '暂无已核验财报' : $('error-title').textContent;
  $('error-description').textContent = empty ? '已找到发行人，尚未收录可读报告。' : (messages[error.message] || '读取财报失败，请重试。');
  $('retry').hidden = !!empty;
  if (empty) $('reader-sections').hidden = true;
  if (empty) {
    section = 'overview';
    $('snapshot-label').hidden = true;
  }
  $('snapshot-label').textContent = '财务数字待核验';
  $('provenance-mode').textContent = empty ? '' : pending ? '已发现 SEC 申报，财务数字待核验。' : '本次财报读取或核验未完成。';
  const target = reportList.find(report => report.accession === $('report').value);
  if (target?.original_url) $('error-source').append(sourceLink('打开 SEC 官方原文', target, cik, target.accession));
  const fallback = researchInfo?.report?.last_verified;
  if (fallback && (fallback.accession !== target?.accession ||
      ['blocked','retryable_failure'].includes(researchInfo?.report?.status))) {
    const previous = el('a', '', '读取上次核验报告 · ' + fallback.report_end);
    const url = reportUrl(cik, fallback.accession, fallback.sha256);
    url.searchParams.set('proof', 'last');
    url.hash = 'financials';
    previous.href = url.href;
    $('error-source').append(' · ', previous);
  }
  showSection(section);
}

function showPendingReport() {
  $('loading').hidden = true;
  displayError(Error('report_not_verified'));
}

function displaySecurities(issuer) {
  const security = issuer.securities.find(stock => stock.ticker === selectedTicker) || issuer.securities[0];
  const format = stock => stock.ticker + ' · ' + stock.exchange + ' · ' + stock.type +
    (stock.underlying_shares ? '（每份代表 ' + stock.underlying_shares + ' 股普通股）' : '');
  $('company-intro').textContent = security ? format(security) : 'SEC 发行人';
  const other = $('other-securities');
  const extras = issuer.securities.filter(stock => stock !== security);
  other.open = false;
  other.hidden = !extras.length;
  other.querySelector('summary').textContent = '其他挂牌证券（' + extras.length + '）';
  other.querySelector('ul').replaceChildren(...extras.map(stock => el('li', '', format(stock))));
}

function selectIssuer(issuer, accession, official = false, version = null) {
  navigationMode = false;
  $('market-navigation').hidden = true;
  $('reader-sections').hidden = false;
  $('report').parentElement.hidden = false;
  cik = issuer.cik;
  currentIssuer = issuer;
  selectedTicker = issuer.matched_tickers?.[0] || null;
  researchInfo = null;
  coverageInfo = null;
  $('coverage-state').textContent = '';
  reportList = [];
  $('company-title').textContent = issuer.label;
  $('company-meta').textContent = 'CIK ' + cik;
  displaySecurities(issuer);
  $('search-results').hidden = true;
  publicResearchAllowed = published && official && issuer.research_available === true;
  publicResearchAccession = publicResearchAllowed ? issuer.research_accession : null;
  continuousResearch = false;
  $('research-action').textContent = '读取最新报告';
  $('research-state').textContent = published && official && !publicResearchAllowed
    ? (sourceStatuses[issuer.research_reason] || '该发行人暂不可按需研究。') : '';
  $('research-action').hidden = published ? !publicResearchAllowed : !official;
  $('research-action').disabled = false;
  $('provenance-mode').textContent = '正在核对报告来源。';
  $('report').replaceChildren(el('option', '', '正在查找报告'));
  $('report').disabled = true;
  if (!published && official && !issuer.has_reviewed_snapshot) startResearch(accession);
  else loadReports(accession, version);
}

const marketHosts = new Set(['www.tencent.com', 'www.alibabagroup.com', 'www.moutaichina.com',
  'www.icbc-ltd.com', 'www.sse.com.cn', 'www.cninfo.com.cn',
  'www.szse.cn', 'www.bse.cn']);
function selectNavigation(issuer) {
  beginLoad();
  navigationMode = true;
  cik = '';
  researchInfo = null;
  coverageInfo = null;
  $('coverage-state').textContent = '';
  publicResearchAllowed = false;
  continuousResearch = false;
  currentIssuer = null;
  selectedTicker = issuer.matched_tickers?.[0] || null;
  $('search-results').hidden = true;
  $('company-title').textContent = issuer.label;
  $('company-meta').textContent = issuer.name;
  displaySecurities(issuer);
  $('report').disabled = true;
  $('report').parentElement.hidden = true;
  $('reader-sections').hidden = true;
  $('research-action').hidden = true;
  $('research-state').textContent = '';
  $('snapshot-label').hidden = false;
  $('snapshot-label').textContent = '官方原文导航';
  $('market-coverage').textContent = '自动接入待授权。可前往官方站点阅读财报和公告。';
  const date = issuer.example;
  $('market-date').textContent = '已核对入口 · ' + date.label + ' · 报告期末 ' + date.end +
    ' · 报告币种 ' + issuer.report_currency + ' · 财年结束 ' + issuer.fiscal_year_end;
  const links = $('market-links');
  links.replaceChildren();
  for (const source of issuer.sources) {
    const url = new URL(source.url);
    if (url.protocol !== 'https:' || !marketHosts.has(url.hostname) || url.port || url.username || url.password) continue;
    const item = el('li'), anchor = el('a', '', source.label);
    anchor.href = url.href;
    anchor.target = '_blank';
    anchor.rel = 'noopener noreferrer';
    item.append(anchor);
    links.append(item);
  }
  $('market-navigation').hidden = false;
  $('loading').hidden = true;
  $('provenance-mode').textContent = '官方入口核对日 ' + date.observed_on;
  const url = new URL(location.href);
  url.searchParams.delete('cik');
  url.searchParams.delete('report');
  url.searchParams.delete('version');
  url.searchParams.set('issuer', issuer.issuer_id);
  if (selectedTicker) url.searchParams.set('security', selectedTicker);
  else url.searchParams.delete('security');
  url.hash = '';
  history.replaceState(null, '', url);
}

async function findCompanies(event) {
  event.preventDefault();
  const query = $('company-query').value.trim();
  const lookupID = ++searchID;
  const list = $('search-results');
  list.hidden = true;
  list.replaceChildren();
  if (!query) {
    $('search-status').textContent = '请输入公司代码或名称。';
    return;
  }
  $('search-status').textContent = '正在查找发行人…';
  try {
    const data = await request('/api/search', {q: query});
    if (lookupID !== searchID) return;
    $('directory-status').textContent = data.directory
      ? ('SEC 目录 · ' + data.directory.date + (data.directory.cache === 'stale' ? ' · 缓存已过期' : ''))
      : data.scope === 'reviewed_market_navigation' ? '港股 / A 股样本 · 官方入口'
      : published ? '公开试用仅覆盖已核验且获准公开的样本。' : '当前只查询可用的本地审阅样本。';
    if (!data.candidates.length) {
      $('search-status').textContent = data.status === 'source_unavailable'
        ? (sourceStatuses[data.reason] || 'SEC 目录暂不可用。')
        : '当前可用的发行人目录未匹配此查询。';
      return;
    }
    const openResult = issuer => {
      $('company-query').value = issuer.matched_tickers?.[0] || issuer.securities[0]?.ticker || query;
      $('search-status').textContent = '';
      if (issuer.kind === 'market_navigation') selectNavigation(issuer);
      else selectIssuer(issuer, null, data.scope === 'sec_directory');
      $('company-title').tabIndex = -1;
      $('company-title').focus({preventScroll: true});
    };
    if (data.candidates.length === 1) {
      openResult(data.candidates[0]);
      return;
    }
    $('search-status').textContent = '找到 ' + data.candidates.length + ' 个发行人。请选择一项。';
    for (const issuer of data.candidates) {
      const item = el('li'), button = el('button', 'candidate', issuer.name);
      button.type = 'button';
      button.append(el('small', '', issuer.securities.map(s => s.ticker + ' · ' + s.exchange + ' · ' + s.type).join(' / ')));
      button.addEventListener('click', () => openResult(issuer));
      item.append(button);
      list.append(item);
    }
    list.hidden = false;
    list.querySelector('button')?.focus();
  } catch (_) {
    if (lookupID === searchID) $('search-status').textContent = '公司搜索暂时不可用，请重试。';
  }
}
$('search-form').addEventListener('submit', findCompanies);
$('search-results').addEventListener('keydown', event => {
  const buttons = [...$('search-results').querySelectorAll('button')];
  if (!buttons.length) return;
  const index = buttons.indexOf(document.activeElement);
  if (event.key === 'Escape') {
    $('search-results').hidden = true;
    $('company-query').focus();
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    buttons[(index + (event.key === 'ArrowDown' ? 1 : -1) + buttons.length) % buttons.length].focus();
  }
});

function refreshReportOptions(reports, accession) {
  reportList = reports;
  const select = $('report');
  select.replaceChildren(...reports.map(entry => {
    const labels = {discovered: ' · 待核验', failed: ' · 读取失败', unsupported: ' · 暂不支持', revision_pending: ' · 修订待审',
      needs_semantic_review: ' · 待重新核验'};
    const status = labels[entry.status] || '';
    const option = el('option', '', entry.form + ' · ' + entry.label + status);
    option.value = entry.accession;
    return option;
  }));
  if (accession && !reports.some(row => row.accession === accession)) {
    const unavailable = el('option', '', '报告暂不可用 · ' + accession);
    unavailable.value = accession;
    select.append(unavailable);
  } else if (!reports.length) select.append(el('option', '', '当前没有可选报告'));
  select.disabled = !reports.length;
  if (accession) select.value = accession;
}

function updateResearchAction() {
  if (!continuousResearch) return;
  const selected = reportList.find(report => report.accession === $('report').value);
  publicResearchAccession = ['discovered', 'failed'].includes(selected?.status) ? selected.accession : null;
  publicResearchAllowed = !continuousReason && !['unsupported', 'revision_pending'].includes(selected?.status);
  const button = $('research-action');
  button.hidden = !publicResearchAllowed;
  button.disabled = !publicResearchAllowed;
  button.textContent = publicResearchAccession ? '核验所选报告' :
    coverageInfo?.coverage_state === 'incomplete' ? '继续发现历史报告' : '读取最新报告';
  if (continuousReason) $('research-state').textContent =
    sourceStatuses[continuousReason] || '该发行人暂不可按需研究。';
  else if (publicResearchAccession) $('research-state').textContent = '这份报告已发现，财务数字尚待核验。';
  else if ($('research-state').textContent === '这份报告已发现，财务数字尚待核验。')
    $('research-state').textContent = '';
}

function applyReportPlan(list, accession) {
  continuousResearch = published && list.research_mode === 'continuous';
  continuousReason = list.research_reason;
  coverageInfo = list.coverage || null;
  const coverage = coverageInfo;
  $('coverage-state').textContent = Number.isInteger(coverage?.annual_found) && Number.isInteger(coverage?.interim_found) ?
    ('已发现年报 ' + coverage.annual_found + '/3 · 中期报告 ' + coverage.interim_found + '/4' +
      ' · 财务已核验 ' + (coverage.financials_verified_count ?? 0) +
      ' · 仅原文 ' + (coverage.document_only_count ?? 0) + ' · 待核验 ' + (coverage.pending_count ?? 0) +
      (coverage.source_cutoff ? ' · 申报目录截至 ' + coverage.source_cutoff : '') +
      (coverage.stale ? ' · 目录已过期' : '') +
      (coverage.coverage_state === 'incomplete' ? ' · 目录尚未查全' :
       coverage.coverage_state === 'exhausted' && (coverage.annual_found < 3 || coverage.interim_found < 4) ? ' · 已查目录中未发现更多报告' : '') +
      (coverage.interim_classification === 'unsupported' ? ' · 外国发行人中期报告暂不支持' : '') +
      ((coverage.amendment_accessions?.length || coverage.review_pending_accessions?.length) ?
        ' · 修订或冲突待审 ' + ((coverage.amendment_accessions?.length || 0) + (coverage.review_pending_accessions?.length || 0)) : '')) : '';
  refreshReportOptions(list.reports, accession);
  $('report').parentElement.hidden = !list.reports.length;
  $('reader-sections').hidden = !list.reports.length;
  updateResearchAction();
}

async function readReport(cikValue, accession, version) {
  const data = await request('/api/reader', {cik: cikValue, unit: $('unit').value,
    ...(accession ? {accession, ...(published && version ? {version} : {})} : {})});
  if (data.issuer.cik !== cikValue || (accession && data.document.accession !== accession) ||
      (published && accession && version && data.document.original_sha256 !== version)) throw Error('evidence_validation_failed');
  return data;
}

async function loadReports(accession, version) {
  const id = beginLoad(accession, version);
  try {
    const list = await request('/api/reports', {cik});
    if (id !== loadID) return;
    applyReportPlan(list, accession);
    if (!list.reports.length) throw Error('not_found');
    if (continuousResearch && !version && list.reports.some(row => row.accession === accession &&
        ['discovered', 'failed', 'unsupported', 'revision_pending'].includes(row.status))) {
      const selected = list.reports.find(row => row.accession === accession);
      if (selected.status === 'revision_pending') { $('loading').hidden = true; return displayError(Error('revision_pending')); }
      if (selected.status === 'unsupported') { $('loading').hidden = true; return displayError(Error('unsupported')); }
      if (selected.status === 'failed') { $('loading').hidden = true; return displayError(Error('source_unavailable')); }
      return showPendingReport();
    }
    const data = await readReport(cik, accession, version);
    if (id !== loadID) return;
    render(data);
  } catch (error) {
    if (id === loadID) displayError(error);
  } finally {
    if (id === loadID) $('loading').hidden = true;
  }
}

function researchSummary(info) {
  if (!info) return;
  const freshness = info.freshness === 'stale' ? '缓存已过期' : 'SEC 目录';
  const gap = info.history_window?.complete ? '' : ' · 历史窗部分可核验';
  const fallback = info.index_refresh_status ? ' · ' + (sourceStatuses[info.index_refresh_status] || '更新失败') : '';
  const amendment = info.listed_latest_accession && info.listed_latest_accession !== info.latest_accession
    ? ' · 最新修订待审' : '';
  $('research-state').textContent = '来源截至 ' + info.source_cutoff + '（美东） · ' +
    freshness + gap + fallback + amendment;
}

async function waitForResearch(cikValue, accession, id) {
  let result = await request('/api/research', {}, {cik: cikValue, ...(accession ? {accession} : {})});
  for (let checks = 0; result.status === 'pending' && checks < 65 && id === loadID; checks++) {
    await new Promise(resolve => setTimeout(resolve, 2000));
    if (id === loadID) result = await request('/api/research', {cik: cikValue,
      ...(published && continuousResearch && accession ? {accession} : {})});
  }
  return result;
}

async function startResearch(accession) {
  if (published && !publicResearchAllowed) return;
  if (published) accession = publicResearchAccession;
  const id = beginLoad(accession), target = cik;
  $('research-action').disabled = true;
  $('research-state').textContent = '正在核对 SEC 申报目录和原文…';
  try {
    let result = await waitForResearch(target, accession, id);
    if (id !== loadID) return;
    if (published && !continuousResearch) {
      publicResearchAllowed = false;
      $('research-action').hidden = true;
    }
    if (result.status === 'already_verified') {
      await loadReports(result.accession);
      return;
    }
    if (result.status === 'failed' || !result.history) {
      if (result.cached) {
        researchInfo = result.cached;
        const list = await request('/api/reports', {cik: target});
        if (id !== loadID) return;
        applyReportPlan(list, accession ?? researchInfo.latest_accession);
        renderAnnouncements();
      }
      const explanation = result.status === 'busy' ? '已有研究任务在运行，请稍后重试。' :
        (sourceStatuses[result.reason] || '暂时无法完成 SEC 核验。');
      $('research-state').textContent = explanation;
      throw Error(result.reason || 'source_unavailable');
    }
    researchInfo = result;
    researchSummary(result);
    const desired = accession || result.latest_accession;
    const list = await request('/api/reports', {cik: target});
    if (id !== loadID) return;
    applyReportPlan(list, desired);
    renderAnnouncements();
    if (!desired || (desired === result.selected_accession &&
        ['evidence_rejected', 'revision_pending', 'source_unavailable'].includes(result.verification))) {
      const impact = result.report?.candidate?.impact;
      if (impact) $('research-state').textContent += ' · 修订候选：' +
        impact.missing.length + ' 项原证据缺失，' + impact.changed.length + ' 项变更';
      throw Error(result.verification === 'source_unavailable' ? (result.diagnostic || result.verification) : result.verification);
    }
    if (!result.fetched_accessions.includes(desired)) throw Error(result.verification === 'source_unavailable'
      ? (result.diagnostic || result.verification) : result.verification);
    const data = await readReport(target, desired);
    if (id === loadID) render(data);
  } catch (error) {
    if (id === loadID) displayError(error);
  } finally {
    if (id === loadID) {
      $('loading').hidden = true;
      $('research-action').disabled = continuousResearch && !!continuousReason;
    }
  }
}

async function loadCachedAnnouncements(target, id) {
  try {
    // GET reads shared cache and task state only. It never starts research.
    const response = await request('/api/research', {cik: target});
    if (id !== loadID || target !== cik || navigationMode) return;
    const saved = response.cached || response;
    if (saved?.issuer?.cik !== target || !Object.hasOwn(saved, 'announcements')) {
      researchInfo = null;
      renderReportReference(model);
      $('announcement-state').textContent = response.status === 'pending'
        ? '公告目录核验进行中；目前没有可用缓存。' : '暂无已缓存公告；以下为所选报告及附件。';
      return;
    }
    if (!saved.announcements || typeof saved.announcements !== 'object' || Array.isArray(saved.announcements)) {
      researchInfo = null;
      renderReportReference(model);
      $('announcement-state').textContent = '公告缓存格式无效；以下为所选报告及附件。';
      return;
    }
    researchInfo = {...saved, announcementRequestStatus: response.status,
      announcementCacheFreshness: response.announcement_cache_freshness};
    renderAnnouncements();
  } catch (_) {
    if (id !== loadID || target !== cik || navigationMode) return;
    researchInfo = null;
    renderReportReference(model);
    $('announcement-state').textContent = '公告缓存暂不可用；以下为所选报告及附件。';
  }
}

function renderReportReference(data) {
  const disclosures = $('filing-record');
  $('announcement-filter-wrap').hidden = true;
  disclosures.replaceChildren();
  if (!data?.document || !data?.issuer) return;
  const doc = data.document;
  const link = (label, source) => sourceLink(label, source, data.issuer.cik, doc.accession);
  const filing = el('div', 'filing'), filingText = el('div');
  filingText.append(el('h3', '', doc.form + ' · ' + (doc.label || doc.report_end)),
    el('p', '', '申报日 ' + doc.published_on));
  filing.append(filingText, link('查看官方原文', doc));
  disclosures.append(filing);
  for (const attachment of doc.attachments || []) {
    const node = el('p', 'attachment');
    node.append(link(attachment.label, attachment));
    disclosures.append(node);
  }
}

function appendNarrative(target, kind, label, evidence, link) {
  const entry = evidence.find(item => item.kind === kind);
  if (entry) target.replaceChildren(el('p', '', entry.text), link(label, entry));
  else target.replaceChildren(el('p', 'minor', '该报告的相关内容尚未核验。'));
}

function renderHistory(data) {
  const section = $('history-section'), container = $('history-series');
  container.replaceChildren();
  const series = data.history_comparison?.series || [];
  section.hidden = !series.length;
  for (const item of series) {
    const block = el('div', 'history-series');
    block.append(el('h4', '', item.label));
    if (item.sparkline) block.append(el('p', 'history-spark', '趋势（由早到晚）：' + item.sparkline));
    else block.append(el('p', 'minor', '部分期间缺失或冲突，暂不绘制连续趋势。'));
    const table = el('table', 'history-table');
    const body = el('tbody');
    for (const point of item.points) {
      const row = el('tr');
      row.append(el('th', '', point.period_end), el('td', '', point.value + ' ' + data.unit),
        el('td', '', point.period_start ? point.period_start + ' 至 ' + point.period_end : '期末余额'));
      const source = el('td');
      source.append(sourceLink('原文', point.fact, data.issuer.cik, point.accession));
      row.append(source);
      body.append(row);
    }
    table.append(body);
    block.append(table);
    if (item.excluded_conflict_periods)
      block.append(el('p', 'minor', '存在数值冲突或版本不唯一的期间，已排除 ' + item.excluded_conflict_periods + ' 期。'));
    container.append(block);
  }
}

function render(data) {
  if (!['real_official_reviewed_snapshot', 'real_official_auto_verified'].includes(data.dataset_kind))
    throw Error('evidence_validation_failed');
  const {document: doc, issuer} = data;
  const link = (label, source) => sourceLink(label, source, issuer.cik, doc.accession);
  $('company-title').textContent = issuer.label;
  $('company-meta').textContent = 'CIK ' + issuer.cik;
  displaySecurities(issuer);
  $('summary-period').textContent = doc.form + ' · ' + doc.report_end;
  const mode = data.acquisition_mode === 'sec_on_demand' ? 'SEC 按需核验' :
    data.acquisition_mode === 'manual_import' ? '人工导入原文' : 'SEC 官方快照';
  $('snapshot-label').textContent = mode + ' · ' + (data.rows.length ? '已核验' : '仅原文');
  $('snapshot-label').hidden = false;
  $('provenance-mode').textContent = mode + ' · 核验日 ' + doc.reviewed_on + (published ? ' · 公开快照' : ' · 本地读取');
  const unit = $('unit');
  unit.options[0].textContent = '亿' + currencyNames[data.currency];
  unit.options[1].textContent = '百万' + currencyNames[data.currency];
  unit.disabled = !data.rows.length;
  if (issuer.industry && !data.narrative.some(item => item.kind === 'business')) {
    $('business').replaceChildren(el('p', '', 'SEC 行业分类 · ' + issuer.industry));
  } else {
    appendNarrative($('business'), 'business', '报告中的业务说明', data.narrative, link);
  }
  $('management').replaceChildren(el('p', 'minor', '管理层归因待原文语义核验。'));
  const components = $('composition');
  components.replaceChildren();
  const groups = data.segment_groups || [];
  for (const group of groups) {
    const heading = el('li', 'minor', group.dimension + ' · 与合并收入核对 · ');
    heading.append(link('收入合计原文', group.total));
    components.append(heading);
    for (const item of group.items) {
      const node = el('li');
      node.append(el('span', '', item.name),
        el('strong', '', item.amount + ' ' + data.unit + ' · ' + item.share + '%'), link('原文', item.fact));
      components.append(node);
    }
  }
  if (!groups.length) components.append(el('li', 'minor', '该报告的收入构成尚未核验。'));

  $('source-summary').replaceChildren(el('h3', '', '报告来源'),
    el('p', '', 'CIK ' + issuer.cik + ' · ' + data.accounting_label),
    el('p', '', doc.form + ' · 申报日 ' + doc.published_on), link('打开 SEC 官方原文', doc),
    el('p', 'source-hash', '文档版本 ' + doc.accession));
  $('report-context').replaceChildren(el('p', '', '报告期末 ' + doc.report_end + ' · ' + data.currency + ' · ' + data.accounting_label),
    el('p', '', '每项数字保留原文锚点、XBRL 期间、币种、倍率和版本。比较期使用同一份报告所列的数据。'));
  $('facts-caption').textContent = data.rows.length + ' 项指标 · ' + data.unit + ' · ' + data.accounting_label;
  $('financial-table').hidden = !data.rows.length;
  $('financial-empty').hidden = !!data.rows.length;
  $('financial-empty').textContent = doc.attachments?.length
    ? '已核验官方披露与附件。附件财务数字尚未结构化。'
    : '报告原文已找到，当前没有通过核验的财务数字。';
  const gaps = $('financial-gaps');
  const missing = data.metric_outcomes.filter(item => item.status !== 'verified');
  gaps.replaceChildren(...missing.map(item => el('li', '', item.label + ' · ' +
    (factStatuses[item.status] || '尚未核验'))));
  gaps.hidden = !missing.length;
  renderReportReference(data);
  if (researchInfo?.announcements) renderAnnouncements();
  else $('announcement-state').textContent = '暂无已缓存公告；以下为所选报告及附件。';
  if (published && section === 'announcements' && cik)
    void loadCachedAnnouncements(cik, loadID);
  $('media-state').textContent = data.sections.reporting.label;
  renderRows(data, link);
  renderHistory(data);
  $('report').value = doc.accession;
  updateResearchAction();
  model = data;
  showSection(section);
}

function renderRows(data, link) {
  const explanations = $('explanations'), keys = $('key-facts'), table = $('facts-table');
  explanations.replaceChildren();
  keys.replaceChildren();
  table.replaceChildren();
  for (const [index, row] of data.rows.entries()) {
    const claim = data.claims[index], fact = row.current;
    const explanation = el('section', 'explanation'), trace = el('div', 'claim-source');
    trace.append(link('本期原文', fact));
    if (row.prior) trace.append(link('比较期原文', row.prior));
    explanation.append(el('h4', '', row.label), el('p', '', claim.text), trace);
    explanations.append(explanation);

    const key = el('div', 'key-fact'), top = el('div', 'key-fact-top'), bottom = el('div', 'fact-bottom');
    top.append(el('span', 'fact-label', row.label), el('span', 'fact-value', row.current_display));
    const inspect = el('a', '', '查看证据');
    inspect.href = '#financials';
    inspect.addEventListener('click', event => {
      event.preventDefault();
      showSection('financials');
      const tr = $('row-' + row.metric);
      tr.classList.add('is-focused');
      tr.tabIndex = -1;
      tr.focus({preventScroll: true});
      tr.scrollIntoView({block: 'center'});
    });
    bottom.append(el('span', '', data.unit + ' · ' + row.period_label), inspect);
    key.append(top, bottom);
    keys.append(key);

    const tr = el('tr');
    tr.id = 'row-' + row.metric;
    const title = el('th', '', row.label);
    title.scope = 'row';
    title.append(el('small', '', row.period_label));
    const now = el('td', '', row.current_display), prior = el('td', '', row.prior_display ?? '待核验');
    now.append(el('small', '', fact.period_end));
    if (row.prior) prior.append(el('small', '', row.prior.period_end));
    const reference = el('td');
    reference.append(link('本期原文', fact), el('small', '', fact.source_row || row.statement));
    if (row.prior) reference.append(link('比较期原文', row.prior));
    tr.append(title, now, prior, el('td', '', row.yoy ? row.yoy.value + '%' : '暂不计算'), reference);
    table.append(tr);
  }
  const revenue = data.rows.find(row => row.metric === 'revenue'), detail = $('calculation-detail');
  detail.replaceChildren();
  if (revenue?.yoy) {
    detail.append(el('p', 'calculation-line',
      '收入同比 =（' + revenue.current.value + ' ÷ ' + revenue.prior.value + ' − 1）× 100 = ' +
      revenue.yoy.value + '%。输入为基础' + currencyNames[data.currency] + '，保留两位小数。'));
  }
}

function renderAnnouncements() {
  const current = researchInfo?.announcements;
  if (!current) return;
  const day = /^\d{4}-\d{2}-\d{2}$/;
  const startTime = day.test(current.start || '') ? Date.parse(current.start + 'T00:00:00Z') : NaN;
  const endTime = day.test(current.end || '') ? Date.parse(current.end + 'T00:00:00Z') : NaN;
  if (!Number.isFinite(startTime) || !Number.isFinite(endTime) || endTime - startTime !== 89 * 86400000
      || new Date(startTime).toISOString().slice(0, 10) !== current.start
      || new Date(endTime).toISOString().slice(0, 10) !== current.end) {
    renderReportReference(model);
    $('announcement-state').textContent = '公告缓存时间窗无效；以下为所选报告及附件。';
    return;
  }
  const cache = researchInfo.announcementRequestStatus || researchInfo.status;
  const age = researchInfo.announcementCacheFreshness ||
    (cache === 'stale' || researchInfo.freshness === 'stale' ? 'stale' : 'unknown');
  const state = current.state === 'observed' ? '该时间窗内目录已覆盖' : '该时间窗内目录覆盖不完整';
  const freshness = age === 'stale' ? ' · 缓存已过期' :
    age === 'fresh' ? ' · 缓存有效' : ' · 缓存时效待确认';
  const activity = cache === 'pending' ? ' · 研究进行中，展示已有缓存' :
    cache === 'failed' ? ' · 更新失败，展示已有缓存' :
    cache === 'blocked' ? ' · 更新受限，展示已有缓存' : '';
  $('announcement-state').textContent = current.start + ' 至 ' + current.end + '（美东申报日） · ' + state +
    freshness + activity + '。事项名称来自 SEC 目录，正文请查看原文。';
  const list = $('filing-record');
  list.replaceChildren();
  $('announcement-filter-wrap').hidden = true;
  if (!Array.isArray(current.entries)) {
    renderReportReference(model);
    $('announcement-state').textContent = '公告缓存格式无效；以下为所选报告及附件。';
    return;
  }
  if (!current.entries.length) {
    list.append(el('p', 'minor', current.state === 'observed'
      ? '该时间窗的已覆盖目录中未找到 8-K 或 6-K。' : '当前可读目录中未找到公告，覆盖仍待核验。'));
    return;
  }
  let omitted = 0;
  const valid = [];
  for (const entry of current.entries) {
    try {
      if (!Array.isArray(entry.items) || !entry.items.every(item => item && typeof item === 'object'
            && typeof item.code === 'string' && typeof item.label === 'string')
          || !['8-K', '8-K/A', '6-K', '6-K/A'].includes(entry.form)
          || !/^\d{10}-\d{2}-\d{6}$/.test(entry.accession || '')
          || !day.test(entry.published_on || '') || entry.published_on < current.start || entry.published_on > current.end
          || !!entry.is_amendment !== entry.form.endsWith('/A'))
        throw Error('invalid announcement');
      const date = Date.parse(entry.published_on + 'T00:00:00Z');
      if (!Number.isFinite(date) || new Date(date).toISOString().slice(0, 10) !== entry.published_on)
        throw Error('invalid announcement date');
      const source = sourceLink('查看 SEC 原文', entry, cik, entry.accession);
      const card = el('article', 'filing'), copy = el('div');
      const codes = entry.items.filter(item => item.code !== '9.01');
      const title = codes[0]?.label || (entry.form.startsWith('6-K') ? '外国私人发行人报告' : '当前报告');
      const codeText = entry.items.map(item => item.code + ' ' + item.label).join(' · ');
      copy.append(el('h3', '', title + (entry.is_amendment ? ' · 修订' : '')),
        el('p', 'filing-meta', entry.form + ' · ' + entry.published_on),
        el('p', '', codeText ? 'SEC 事项分类：' + codeText : entry.summary));
      card.append(copy, source);
      valid.push({entry, card});
    } catch (_) {
      omitted++;
    }
  }
  if (omitted === current.entries.length) {
    renderReportReference(model);
    $('announcement-state').textContent = '全部公告来源校验失败；以下为所选报告及附件。';
    return;
  }
  $('announcement-filter-wrap').hidden = false;
  const selection = $('announcement-filter').value;
  const filtered = valid.filter(({entry}) => selection === 'amendments' ? entry.is_amendment :
    selection === 'originals' ? !entry.is_amendment : true);
  filtered.sort((a, b) => b.entry.published_on.localeCompare(a.entry.published_on));
  if (!filtered.length) list.append(el('p', 'minor', '当前筛选条件下没有已缓存公告。'));
  for (const {card} of filtered) list.append(card);
  if (omitted) {
    $('announcement-state').textContent += ' 部分公告来源未通过校验，已隐藏。';
    list.append(el('p', 'minor', '部分公告来源未通过校验，已隐藏。'));
  }
}

async function readSelected() {
  const params = new URL(location.href).searchParams;
  if ($('report').disabled)
    return !cik ? initialize() : published ? loadReports(params.get('report'), params.get('version')) : startResearch();
  const accession = $('report').value;
  const report = reportList.find(item => item.accession === accession);
  if (!published && report && ['discovered', 'revision_pending', 'needs_semantic_review'].includes(report.status))
    return startResearch(accession);
  const pending = continuousResearch && ['discovered', 'failed', 'unsupported', 'revision_pending'].includes(report?.status);
  const pinned = params.get('report') === accession ? params.get('version') : null;
  const version = published && !pending ? pinned || report?.sha256 : null;
  const id = beginLoad(accession, version);
  if (continuousResearch) {
    updateResearchAction();
    if (pending) {
      if (report.status === 'revision_pending') { $('loading').hidden = true; return displayError(Error('revision_pending')); }
      if (report.status === 'unsupported') { $('loading').hidden = true; return displayError(Error('unsupported')); }
      if (report.status === 'failed') { $('loading').hidden = true; return displayError(Error('source_unavailable')); }
      return showPendingReport();
    }
  }
  try {
    const data = await readReport(cik, accession, version);
    if (id === loadID) render(data);
  } catch (error) {
    if (id === loadID) displayError(error);
  } finally {
    if (id === loadID) $('loading').hidden = true;
  }
}
$('announcement-filter').addEventListener('change', renderAnnouncements);
$('report').addEventListener('change', readSelected);
$('unit').addEventListener('change', readSelected);
$('retry').addEventListener('click', () => {
  const last = researchInfo?.report;
  if (!published && last && ['retryable_failure', 'blocked', 'rejected'].includes(last.status))
    startResearch(last.requested_accession);
  else readSelected();
});
$('research-action').addEventListener('click', () => startResearch());

async function initialize() {
  try {
    const marketIssuer = initial.get('issuer');
    if (marketIssuer) {
      const issuer = await request('/api/navigation', {issuer: marketIssuer});
      if (!cik && !navigationMode)
        selectNavigation({...issuer, matched_tickers: initial.get('security') ? [initial.get('security')] : []});
      return;
    }
    const initialCik = initial.get('cik');
    if (initialCik && !published) {
      const saved = await request('/api/research', {cik: initialCik});
      if (!cik && !navigationMode && saved.issuer) {
        selectIssuer(saved.issuer, initial.get('report'), false);
        researchInfo = saved;
        $('research-action').hidden = false;
        researchSummary(saved);
        if (initial.get('proof') === 'last' && saved.report?.last_verified)
          $('research-state').textContent += ' · 上次财报核验 ' +
            (saved.report.last_verified.verified_at || saved.observed_at).slice(0, 10);
        renderAnnouncements();
        return;
      }
    }
    const report = initial.get('report'), version = published ? initial.get('version') : null;
    const params = initialCik ? {cik: initialCik,
      ...(published && report ? {accession: report, ...(version ? {version} : {})} : {})} : {};
    let issuer;
    try {
      issuer = (await request('/api/reader', params)).issuer;
    } catch (error) {
      if (!published || !initialCik || !report || version || error.message !== 'not_found') throw error;
      const saved = await request('/api/research', {cik: initialCik});
      issuer = (saved.cached || saved).issuer;
      if (issuer?.cik !== initialCik) throw error;
    }
    if (!cik && !navigationMode) selectIssuer(issuer, report, false, version);
  } catch (error) {
    if (cik || navigationMode) return;
    $('loading').hidden = true;
    $('company-query').focus();
    displayError(error);
  }
}
initialize();
