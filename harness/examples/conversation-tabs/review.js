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

  class ConversationReview extends HTMLElement {
    #id = 'sq-review-' + (++serial);
    #data = {};
    #width = 43;
    #buttons = [];
    #panels = [];
    #thread;
    #handle;

    set snapshot(value) {
      const source = value && typeof value === 'object' && !Array.isArray(value) ? value : {};
      this.#data = Object.fromEntries(['conversation', ...keys].map(k => [
        k, Object.hasOwn(source, k) ? rows(source[k]) : []
      ]));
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
