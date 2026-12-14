'use strict';
const $ = selector => document.querySelector(selector);
const run = JSON.parse($('#run-data').textContent);
const tests = run.tests;
const passed = tests.filter(t => t.status === 'passed');
const failed = tests.filter(t => t.status === 'failed');
const slowest = [...tests].sort((a, b) => b.duration_ms - a.duration_ms);
const average = Math.round(tests.reduce((sum, t) => sum + t.duration_ms, 0) / tests.length);
const percent = Math.round(100 * passed.length / tests.length);
const groups = new Map();
for (const test of tests) {
  const name = test.group || 'Без группы';
  if (!groups.has(name)) groups.set(name, []);
  groups.get(name).push(test);
}

function el(tag, cls, ...children) {
  const item = document.createElement(tag);
  if (cls) item.className = cls;
  item.append(...children);
  return item;
}

function button(cls, action, ...children) {
  const item = el('button', cls, ...children);
  item.addEventListener('click', action);
  return item;
}

const paths = {
  calendar: 'M5 5h14q2 0 2 2v13H3V7q0-2 2-2ZM7 3v4m10-4v4M3 10h18',
  browser: 'M3 4h18v13H3zM8 21h8m-4-4v4',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0ZM12 7v5l3 2',
  overview: 'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',
  tests: 'M3 6l1.5 1.5L7 4.5M11 6h10M3 12l1.5 1.5L7 10.5M11 12h10M3 18l1.5 1.5L7 16.5M11 18h10',
  analytics: 'M4 20V10m6 10V4m6 16v-7m5 7H2',
  attachments: 'm9 12 6-6a3 3 0 0 1 4.25 4.25l-8.5 8.5a5 5 0 0 1-7-7L13 2.5M7 14l9-9',
  sun: 'M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0ZM12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  moon: 'M21 13A9 9 0 0 1 11 3a9 9 0 1 0 10 10Z',
  passed: 'm5 12 4.5 4.5L19 7', failed: 'M6 6l12 12M6 18 18 6',
  arrow: 'M4 12h16m-6-6 6 6-6 6', next: 'm9 5 7 7-7 7',
  search: 'M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0Zm-2 5 6 6',
  copy: 'M9 9h11v12H9zM5 15H3V3h11v2',
  stopwatch: 'M20 14a8 8 0 1 1-16 0 8 8 0 1 1 16 0ZM10 2h4m-2 4V2m6 6 2-2m-8 8 3-4',
  video: 'M3 5h13v14H3zM16 10l5-3v10l-5-3',
  folder: 'M3 5h7l2 2h9v12H3Z',
};
function svgNode(tag, attrs) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [name, value] of Object.entries(attrs)) node.setAttribute(name, value);
  return node;
}
function icon(name) {
  const svg = svgNode('svg', {viewBox:'0 0 24 24', class:'icon i-' + name, 'aria-hidden':true});
  svg.append(svgNode('path', {d:paths[name]}));
  return svg;
}

function duration(ms) {
  if (ms < 1000) return ms + ' мс';
  if (ms < 60000) return (ms / 1000).toLocaleString('ru-RU', {maximumFractionDigits:1}) + ' с';
  const seconds = Math.round(ms / 1000);
  return (seconds >= 3600 ? Math.floor(seconds / 3600) + ' ч ' : '') +
    Math.floor(seconds / 60) % 60 + ' мин ' + seconds % 60 + ' с';
}

function header() {
  $('h1').textContent = run.project;
  document.title = run.project + ' · Прогон #' + run.id;
  $('#run-id').textContent = '#' + run.id;
  const date = new Date(run.date).toLocaleString('ru-RU', {day:'numeric', month:'long', year:'numeric',
    hour:'2-digit', minute:'2-digit'});
  for (const [key, text] of [['calendar',date], ['browser',run.browser], ['clock',duration(run.duration_ms)]]) {
    $('#metadata').append(el('span', '', icon(key), text));
  }
  for (let i = 0; i < 30; i++) {
    $('.waves g').append(svgNode('path', {
      d:'M0 ' + (94+i*4) + ' C320 ' + (-130+i*9) + ' 405 ' + (328-i*6) + ' 670 ' + (46-i*2) +
        ' S930 ' + (108+i*2) + ' 1000 0'
    }));
  }
  const theme = $('#theme');
  function setLight(light) {
    document.documentElement.classList.toggle('light', light);
    theme.replaceChildren(icon(light ? 'moon' : 'sun'));
    theme.title = light ? 'Тёмная тема' : 'Светлая тема';
    theme.setAttribute('aria-label', theme.title);
  }
  setLight(false);
  theme.onclick = () => setLight(!document.documentElement.classList.contains('light'));
}

function show(id) {
  for (const section of document.querySelectorAll('main > section')) section.hidden = section.id !== id;
  for (const link of document.querySelectorAll('nav button')) {
    if (link.dataset.section === id) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  }
  window.scrollTo(0, 0);
}

function navigation(count) {
  for (const [id, label, total] of [['overview','Обзор'], ['tests','Тесты',tests.length],
    ['analytics','Аналитика'], ['attachments','Вложения',count]]) {
    const link = button('', () => show(id), icon(id), label);
    if (total !== undefined) link.append(el('span','count',total));
    link.dataset.section = id;
    $('nav').append(link);
  }
  show('overview');
}

function mark(status) {
  const sign = el('span', 'mark ' + status, icon(status));
  sign.setAttribute('role','img');
  sign.setAttribute('aria-label', status === 'passed' ? 'Пройден' : 'Ошибка');
  return sign;
}

const phases = t => [...t.preconditions, ...t.steps, ...t.postconditions];
function flatten(rows) {
  return rows.flatMap(row => row.steps?.length ? flatten(row.steps) : [row]);
}
function panel(title, ...actions) {
  return el('div', 'panel', el('div', 'bar', el('h2','',title), ...actions));
}

function overview() {
  if (run.error) {
    const warning = el('div', 'error-box', el('p', 'failed', run.error));
    if (run.not_started) warning.append(el('p', '', 'Не запущено тестов — ' + run.not_started));
    $('#overview').append(warning);
  }
  const ring = el('div', 'ring', el('strong','',percent + '%'));
  ring.style.setProperty('--percent', percent + '%');
  const summary = el('div', 'panel summary', el('div','success',ring,
    el('div','',el('b','','Успешность'),el('span','muted',passed.length + ' из ' + tests.length))));
  for (const [label, key, amount, symbol] of [['Всего тестов','all',tests.length,'tests'],
    ['Прошли','passed',passed.length,'passed'], ['Упали','failed',failed.length,'failed']]) {
    summary.append(button('metric ' + key, () => browse(key),
      el('span','metric-title',icon(symbol), label), el('strong','',amount)));
  }
  summary.append(el('div', 'metric', el('span','metric-title',icon('stopwatch'),'В среднем'),
    el('strong','',duration(average))));
  $('#overview').append(summary);

  const problem = panel(failed.length ? 'Упавшие тесты' : run.error ? 'Выполненные тесты пройдены' : 'Все тесты пройдены',
    button('link push', () => browse('all'), 'Все тесты', icon('arrow')));
  if (failed.length) {
    problem.querySelector('h2').append(el('span','count failed',failed.length));
    problem.append(el('div','result labels',...['Тест','Группа','Шаг с ошибкой','Время'].map(s => el('span','',s))));
    for (const t of failed) {
      const bad = flatten(phases(t)).find(row => row.status === 'failed');
      problem.append(button('result', () => browse('all',t), el('b','test-name',mark('failed'),t.name),
        el('span','group-name',t.group || 'Без группы'), el('span','step-name',bad?.name || t.error),
        el('span','time',duration(t.duration_ms)), icon('next')));
    }
  } else {
    problem.querySelector('h2').prepend(mark('passed'));
  }
  $('#overview').append(problem, el('div','split',groupChart(),ranking(slowest.slice(0,4), 'Самые долгие тесты')));
}

function groupChart() {
  const card = panel('Результаты по группам');
  for (const [name, list] of groups) {
    const ok = list.filter(t => t.status === 'passed').length;
    const track = el('span','track');
    track.style.setProperty('--percent', 100 * ok / list.length + '%');
    const row = el('div','group-data',el('span','',name),track,el('b','',ok + ' / ' + list.length));
    row.title = 'Прошли ' + ok + ' из ' + list.length;
    card.append(row);
  }
  return card;
}

function ranking(items, title) {
  const card = panel(title);
  for (const t of items) {
    const bar = el('span','track speed');
    bar.style.setProperty('--percent', 100 * t.duration_ms / (slowest[0].duration_ms || 1) + '%');
    card.append(button('ranking',() => browse('all',t),el('span','test-name',mark(t.status),t.name),
      bar,el('span','time',duration(t.duration_ms))));
  }
  return card;
}

function analytics() {
  const steps = tests.flatMap(t => flatten(phases(t)).map(row => ({row, test:t, ms:row.stop - row.start})));
  const card = panel('Самые долгие шаги');
  for (const {row, test, ms} of steps.sort((a,b) => b.ms - a.ms).slice(0,5)) {
    card.append(button('slow-step', () => browse('all', test), mark(row.status),
      el('span','',row.name,el('small','muted',test.name)), el('span','time',duration(ms))));
  }
  $('#analytics').append(ranking(slowest, 'Длительность тестов'), card);
}

const dialog = $('dialog');
$('#close').append(icon('failed'));
$('#close').onclick = () => dialog.close();
dialog.onclose = () => $('#preview').replaceChildren();

function preview(item) {
  $('#caption').textContent = item.test.name + ' · ' + item.label;
  const media = el(item.video ? 'video' : 'img');
  if (item.video) media.controls = true;
  else media.alt = item.label;
  media.src = run.media[item.source];
  $('#preview').replaceChildren(media);
  dialog.showModal();
}

function thumbnail(item) {
  const visual = item.video ? icon('video') : el('img');
  if (!item.video) {
    visual.alt = '';
    visual.loading = 'lazy';
    visual.src = run.media[item.source];
  }
  const link = button('thumbnail', () => preview(item),visual);
  link.setAttribute('aria-label',(item.video ? 'Открыть видео' : 'Открыть скриншот') + ' · ' + item.label);
  return link;
}

const attachments = [];
function collectMedia(test) {
  const items = new Map();
  function add(source, label) {
    if (source && run.media[source] && !items.has(source)) {
      items.set(source, {test,source,label,video:source.endsWith('.webm')});
    }
  }
  function collect(rows, prefix = '') {
    for (const row of rows) {
      const label = prefix + row.name;
      for (const file of row.attachments || []) add(file.source, label);
      if (row.steps) collect(row.steps, label + ' · ');
    }
  }
  collect(phases(test));
  add(test.screenshot, 'Скриншот падения');
  add(test.video, 'Видео падения');
  attachments.push(...items.values());
  return items;
}

function gallery() {
  const grid = $('#attachments');
  for (const item of attachments) {
    const link = button('link',() => browse('all',item.test),item.test.name,icon('arrow'));
    grid.append(el('div','panel attachment',thumbnail(item),link,el('span','muted',item.label)));
  }
  if (!attachments.length) grid.append(el('div','panel empty','В этом прогоне нет скриншотов и видео.'));
}

function errorBox(message, parameters = []) {
  const details = el('div','diagnostics',el('p','',message));
  const parts = [message];
  if (parameters.length) {
    const list = el('dl');
    for (const param of parameters) {
      list.append(el('dt','',param.name), el('dd','',param.value));
      parts.push(param.name + ' — ' + param.value);
    }
    details.append(list);
  }
  const copy = button('copy', async () => {
    try {
      await navigator.clipboard.writeText(parts.join('\n'));
    } catch {
      // The inline viewer runs in a sandbox without Clipboard API permission.
      const selection = window.getSelection();
      selection.selectAllChildren(details);
      if (!document.execCommand('copy')) {
        copy.textContent = 'Текст выделен';
        return;
      }
      selection.removeAllRanges();
    }
    copy.textContent = 'Скопировано';
    setTimeout(() => copy.replaceChildren(icon('copy'),'Копировать'), 1800);
  },icon('copy'),'Копировать');
  return el('div','error-box',el('div','error-title','Ошибка',copy),details);
}

function stepList(rows, media) {
  const list = el('ol','steps');
  for (const row of rows) {
    const item = el('li','',el('div','step',mark(row.status),el('span','',row.name),
      el('span','time',duration(row.stop - row.start))));
    if (row.statusDetails?.message) item.append(errorBox(row.statusDetails.message, row.parameters));
    for (const file of row.attachments || []) {
      if (media.has(file.source)) item.append(thumbnail(media.get(file.source)));
    }
    if (row.steps?.length) item.append(stepList(row.steps, media));
    list.append(item);
  }
  return list;
}

function caseDetails(t) {
  const media = collectMedia(t);
  const title = el('summary','',icon('next'),mark(t.status),el('b','',t.name),el('span','time',duration(t.duration_ms)));
  const body = el('div','detail');
  if (t.tags.length) body.append(el('div','tags',...t.tags.map(s => el('span','count',s))));
  for (const fixture of t.preconditions) body.append(el('h3','',fixture.name),stepList(fixture.steps,media));
  if (t.steps.length) body.append(el('h3','', 'Шаги теста · ' + t.steps.length), stepList(t.steps,media));
  for (const fixture of t.postconditions) body.append(el('h3','',fixture.name),stepList(fixture.steps,media));
  const rows = flatten(phases(t));
  if (t.error && !rows.some(row => row.statusDetails?.message === t.error)) body.append(errorBox(t.error));
  if (t.screenshot && !rows.some(row => row.attachments?.some(file => file.source === t.screenshot))) {
    if (media.has(t.screenshot)) body.append(thumbnail(media.get(t.screenshot)));
  }
  if (media.has(t.video)) body.append(thumbnail(media.get(t.video)));
  if (t.media_error) body.append(el('p','failed',t.media_error));
  return el('details','case',title,body);
}

const search = $('input');
const cases = new Map();
let filter = 'all';
function applyFilters() {
  const query = search.value.toLowerCase().trim();
  let total = 0;
  for (const [t, entry] of cases) {
    entry.hidden = (filter !== 'all' && t.status !== filter) ||
      ![t.name, t.group || 'Без группы', ...t.tags].some(s => s.toLowerCase().includes(query));
    if (!entry.hidden) total++;
  }
  for (const group of document.querySelectorAll('.group')) {
    const visible = group.querySelectorAll('.case:not([hidden])');
    group.hidden = !visible.length;
    group.querySelector('.count').textContent = visible.length;
    if (query || filter !== 'all') group.open = true;
  }
  for (const btn of $('#filters').children) btn.setAttribute('aria-pressed', btn.dataset.status === filter);
  $('#nothing').hidden = total > 0;
}

function browse(status, test) {
  search.value = '';
  filter = status;
  applyFilters();
  show('tests');
  if (test) {
    const entry = cases.get(test);
    entry.parentElement.open = true;
    entry.open = true;
    entry.firstElementChild.focus({preventScroll:true});
    const target = entry.offsetHeight > window.innerHeight ? entry.querySelector('.error-box') : entry;
    (target || entry.firstElementChild).scrollIntoView({block:'nearest'});
  } else {
    $('#filters [aria-pressed=true]').focus({preventScroll:true});
  }
}

function testList() {
  for (const [key,label,count] of [['all','Все',tests.length],['failed','Упали',failed.length],['passed','Прошли',passed.length]]) {
    const btn = button('', () => { filter = key; applyFilters(); },label,el('span','count',count));
    if (key !== 'all') btn.prepend(mark(key));
    btn.dataset.status = key;
    $('#filters').append(btn);
  }
  $('.search').prepend(icon('search'));
  search.oninput = applyFilters;
  for (const [name, list] of groups) {
    const group = el('details','group',el('summary','',icon('next'),icon('folder'),name,el('span','count')));
    group.open = true;
    for (const t of list) {
      const entry = caseDetails(t);
      cases.set(t,entry);
      group.append(entry);
    }
    $('#cases').append(group);
  }
  applyFilters();
}

header();
overview();
testList();
analytics();
gallery();
navigation(attachments.length);
