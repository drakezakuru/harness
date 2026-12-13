// SPDX-License-Identifier: MIT
// Browser-only smoke tests, local synthetic strings and DOM events.
(() => {
  'use strict';
  const out = document.querySelector('output');
  const root = document.querySelector('sq-conversation-review');
  let count = 0;
  function check(yes, message) {
    if (!yes) {
      out.textContent = 'FAIL: ' + message;
      throw Error(message);
    }
    out.textContent = 'Running ' + (++count);
  }
  const tabs = Array.from(root.querySelectorAll('[role=tab]'));
  const panels = Array.from(root.querySelectorAll('[role=tabpanel]'));
  const handle = root.querySelector('[role=separator]');
  const press = (node, key) => node.dispatchEvent(new KeyboardEvent('keydown', {key}));
  const current = i => tabs[i].tabIndex === 0 && !panels[i].hidden &&
    tabs[i].getAttribute('aria-selected') === 'true' &&
    panels.filter(p => !p.hidden).length === 1 && tabs.filter(t => !t.tabIndex).length === 1;
  check(tabs.length === 8 && panels.length === 8 && current(0), 'default view');
  const snapshot = {conversation: ['Тема']};
  const keys = ['files', 'commits', 'planner', 'terminal', 'browser', 'usage', 'project', 'tasklist'];
  for (const key of keys) snapshot[key] = ['Пример ' + key];
  root.snapshot = snapshot;
  for (const [i, tab] of tabs.entries()) {
    tab.click();
    check(current(i) && panels[i].textContent === snapshot[keys[i]][0], 'tab ' + i);
    check(tab.getAttribute('aria-controls') === panels[i].id &&
      panels[i].getAttribute('aria-labelledby') === tab.id, 'linked tab ' + i);
  }
  press(tabs[7], 'ArrowRight');
  check(current(0), 'wrap next');
  press(tabs[0], 'ArrowLeft');
  check(current(7), 'wrap previous');
  press(tabs[7], 'Home');
  check(current(0), 'first');
  press(tabs[0], 'End');
  check(current(7), 'last');
  const literal = '<b>Только текст</b>';
  root.snapshot = {conversation: [literal], tasklist: [null, 42, ' ', literal], files: {}};
  check(current(7) && panels[7].textContent === literal && !root.querySelector('b'), 'literal text');
  check(!panels[0].querySelector('li'), 'invalid entry ignored');
  root.snapshot = null;
  check(!root.textContent.includes(literal), 'no stale data');
  const size = () => Number(handle.getAttribute('aria-valuenow'));
  press(handle, 'Home');
  press(handle, 'ArrowLeft');
  check(size() === 30, 'lower bound');
  press(handle, 'End');
  press(handle, 'ArrowRight');
  check(size() === 65, 'upper bound');
  press(handle, 'Enter');
  check(size() === 43 && root.style.getPropertyValue('--thread') === '43%', 'reset');
  const second = document.createElement('sq-conversation-review');
  second.snapshot = snapshot;
  document.body.append(second);
  check(second.querySelector('[role=tab]').id !== tabs[0].id &&
    second.textContent.includes('Тема') && !root.textContent.includes('Тема'), 'separate instances');
  root.style.width = '720px';
  const right = root.lastElementChild;
  const first = root.firstElementChild;
  check(first.offsetTop === right.offsetTop && handle.offsetWidth > 0, 'side by side');
  const old = first.offsetWidth;
  press(handle, 'ArrowRight');
  check(first.offsetWidth > old, 'pane width changed');
  root.style.width = '340px';
  check(!handle.offsetWidth && first.offsetTop < right.offsetTop &&
    root.scrollWidth <= root.clientWidth, 'stacked on narrow screens');
  root.remove();
  document.body.append(root);
  check(root.querySelectorAll('[role=tab]').length === 8 && current(7), 'reconnect');
  const finish = {
    summary: literal, partial: true, changes: [literal], evidence: ['Сверено'],
    limitations: ['Пробный оттиск'], metrics: [['Шаги', 0]]
  };
  const article = () => root.querySelector('article');
  tabs[7].focus();
  root.snapshot = {...snapshot, finish};
  check(current(7) && document.activeElement === tabs[7] && size() === 45, 'review state kept');
  check(article().querySelector('h2').textContent === 'Частичный итог' &&
    article().querySelector('p').textContent === literal, 'partial summary');
  check(!article().querySelector('b') && article().querySelector('li').textContent === literal &&
    article().querySelectorAll('h3').length === 3, 'literal sections');
  check(article().querySelector('dd').textContent === '0' && article().querySelectorAll('dd').length === 1,
    'zero, no inferred metrics');
  root.snapshot = {finish: {...finish, partial: false, metrics: [], limitations: []}};
  check(article().querySelector('h2').textContent === 'Завершено' &&
    !article().querySelector('dl') && !article().textContent.includes('Пробный оттиск'), 'complete refresh');
  const maximum = 'Я'.repeat(500);
  root.snapshot = {finish: {...finish, summary: maximum, changes: Array(12).fill(maximum)}};
  check(article().querySelectorAll('li').length === 14 && root.scrollWidth <= root.clientWidth,
    'long text in narrow pane');
  const invalid = [
    null, {}, {...finish, partial: 'false'}, {...finish, summary: ' '},
    {...finish, summary: maximum + '!'}, {...finish, changes: Array(13).fill('x')},
    {...finish, evidence: [null]}, {...finish, limitations: 'x'}, {...finish, extra: literal},
    {...finish, metrics: [['Нет', 0]]}, {...finish, metrics: [['Шаги', 0], ['Шаги', 1]]},
    {...finish, metrics: [['Шаги', -1]]}, {...finish, metrics: [['Шаги', Number.MAX_SAFE_INTEGER + 1]]}
  ];
  for (const [i, value] of invalid.entries()) {
    root.snapshot = {...snapshot, finish: value};
    check(!article() && first.textContent.includes('Итог не показан') && !first.textContent.includes(literal) &&
      first.textContent.includes('Тема') && current(7), 'invalid finish ' + i);
  }
  root.snapshot = {finish};
  root.snapshot = snapshot;
  check(!article() && !first.textContent.includes('Итог не показан'), 'optional finish cleared');
  out.textContent = 'PASS ' + count;
})();
