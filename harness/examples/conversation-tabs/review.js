// SPDX-License-Identifier: MIT
// S134-15: read-only snapshot. The host supplies plain JSON data, never markup.
(() => {
  'use strict';
  const labels = {
    files: 'Файлы', commits: 'Коммиты', planner: 'План', terminal: 'Терминал',
    browser: 'Браузер', usage: 'Расходы', project: 'Проект', tasklist: 'Задачи'
  };
  const keys = Object.keys(labels);
  let serial = 0;
  function element(tag, attrs = {}, text = '') {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    el.textContent = text;
    return el;
  }
  function rows(value) {
    return Array.isArray(value) ? value.filter(s => typeof s === 'string' && s.trim()) : [];
  }

  // S133-11: a bounded JSON projection of FinishCard, not a raw report or event.
  const sections = {changes: 'Изменения', evidence: 'Доказательства', limitations: 'Ограничения'};
  const counts = ['Шаги', 'Проверки цели', 'Тайм-ауты'];
  const fields = ['summary', 'partial', 'metrics', ...Object.keys(sections)];
  const line = s => typeof s === 'string' && s.length <= 500 && s.trim().length > 0;

  function validFinish(card) {
    if (!card || typeof card !== 'object' || Array.isArray(card) ||
        !fields.every(key => Object.hasOwn(card, key)) || Object.keys(card).length !== fields.length ||
        typeof card.partial !== 'boolean' || !line(card.summary)) return false;
    for (const key of Object.keys(sections)) {
      const items = card[key];
      if (!Array.isArray(items) || items.length > 12) return false;
      for (const item of items) if (!line(item)) return false;
    }
    if (!Array.isArray(card.metrics) || card.metrics.length > counts.length) return false;
    const seen = new Set();
    for (const pair of card.metrics) {
      if (!Array.isArray(pair) || pair.length !== 2 || !counts.includes(pair[0]) ||
          seen.has(pair[0]) || !Number.isSafeInteger(pair[1]) || pair[1] < 0) return false;
      seen.add(pair[0]);
    }
    return true;
  }

  function finishView(card) {
    if (!validFinish(card)) return element('p', {}, 'Итог не показан: проверьте формат карточки.');
    const view = element('article');
    view.append(element('h2', {}, card.partial ? 'Частичный итог' : 'Завершено'),
                element('p', {}, card.summary));
    if (card.metrics.length) {
      const metrics = element('dl');
      for (const [name, value] of card.metrics) {
        metrics.append(element('dt', {}, name), element('dd', {}, String(value)));
      }
      view.append(metrics);
    }
    for (const [key, heading] of Object.entries(sections)) {
      if (!card[key].length) continue;
      const list = element('ul');
      for (const item of card[key]) list.append(element('li', {}, item));
      view.append(element('h3', {}, heading), list);
    }
    return view;
  }

  class ConversationReview extends HTMLElement {
    #id = 'sq-review-' + (++serial);
    #data = {};
    #width = 43;
    #buttons = [];
    #panels = [];
    #thread;
    #finish;
    #handle;

    set snapshot(value) {
      const source = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
      this.#data = Object.fromEntries(['conversation', ...keys].map(k => [
        k, Object.hasOwn(source, k) ? rows(source[k]) : []
      ]));
      this.#finish = Object.hasOwn(source, 'finish') ? finishView(source.finish) : null;
      if (this.#thread) this.#render();
    }

    connectedCallback() {
      if (this.#thread) return;
      this.#thread = element('section', {id: this.#id, 'aria-label': 'Разговор'});
      this.#handle = element('div', {
        role: 'separator', tabindex: '0', 'aria-label': 'Ширина разговора',
        'aria-orientation': 'vertical', 'aria-controls': this.#id,
        'aria-valuemin': '30', 'aria-valuemax': '65'
      });
      const rail = element('div', {role: 'tablist', 'aria-label': 'Материалы разговора'});
      const detail = element('section', {'aria-label': 'Материалы'});
      detail.append(rail);
      keys.forEach((key, i) => {
        const id = this.#id + '-' + key;
        const button = element('button', {
          id: id + '-tab', type: 'button', role: 'tab', 'aria-controls': id
        }, labels[key]);
        const panel = element('section', {
          id, role: 'tabpanel', tabindex: '0', 'aria-labelledby': button.id
        });
        button.addEventListener('click', () => this.#select(i, true));
        button.addEventListener('keydown', e => {
          const targets = {ArrowLeft: i - 1, ArrowRight: i + 1, Home: 0, End: keys.length - 1};
          if (!Object.hasOwn(targets, e.key)) return;
          e.preventDefault();
          this.#select((targets[e.key] + keys.length) % keys.length, true);
        });
        this.#buttons.push(button);
        this.#panels.push(panel);
        rail.append(button);
        detail.append(panel);
      });
      this.#handle.addEventListener('keydown', e => {
        const widths = {ArrowLeft: this.#width - 2, ArrowRight: this.#width + 2,
                        Home: 30, End: 65, Enter: 43};
        if (!Object.hasOwn(widths, e.key)) return;
        e.preventDefault();
        this.#resize(widths[e.key]);
      });
      this.#handle.addEventListener('pointerdown', e => {
        if (e.isPrimary && e.button === 0) this.#handle.setPointerCapture(e.pointerId);
      });
      this.#handle.addEventListener('pointermove', e => {
        if (!this.#handle.hasPointerCapture(e.pointerId)) return;
        const box = this.getBoundingClientRect();
        if (box.width) this.#resize(100 * (e.clientX - box.left - this.#handle.offsetWidth / 2) / box.width);
      });
      this.replaceChildren(this.#thread, this.#handle, detail);
      this.#resize(this.#width);
      this.#select(0, false);
      this.#render();
    }

    #render() {
      this.#thread.replaceChildren(element('h2', {}, 'Разговор'));
      const messages = this.#data.conversation || [];
      for (const line of messages) this.#thread.append(element('p', {}, line));
      if (!messages.length) this.#thread.append(element('p', {}, 'Нет сообщений.'));
      if (this.#finish) this.#thread.append(this.#finish);
      this.#panels.forEach((panel, i) => {
        const items = this.#data[keys[i]] || [];
        const list = element('ul');
        for (const line of items) list.append(element('li', {}, line));
        panel.replaceChildren(items.length ? list : element('p', {}, 'В сводке нет данных.'));
      });
    }

    #select(index, focus) {
      this.#buttons.forEach((button, i) => {
        button.setAttribute('aria-selected', String(i === index));
        button.tabIndex = i === index ? 0 : -1;
        this.#panels[i].hidden = i !== index;
      });
      if (focus) {
        this.#buttons[index].focus({preventScroll: true});
        this.#buttons[index].scrollIntoView({block: 'nearest', inline: 'nearest'});
      }
    }

    #resize(width) {
      this.#width = Math.max(30, Math.min(65, Math.round(width)));
      this.style.setProperty('--thread', this.#width + '%');
      this.#handle.setAttribute('aria-valuenow', this.#width);
      this.#handle.setAttribute('aria-valuetext', this.#width + '%');
    }
  }
  customElements.define('sq-conversation-review', ConversationReview);
})();
