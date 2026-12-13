// SPDX-License-Identifier: MIT
const draft = {
  conversation: [
    'Редактор: «Можно напечатать афишу на листе А4?»',
    'Дизайнер: «Да. Подготовила два варианта, но ещё жду время открытия».'
  ],
  files: ['Афиша на белом фоне.pdf', 'Афиша на цветной бумаге.pdf'],
  commits: ['Исправлена дата на афише', 'Увеличен кегль адреса'],
  planner: ['Выбрать бумагу', 'Согласовать время открытия', 'Отдать в печать'],
  project: ['Ярмарка в старой библиотеке', 'Формат: А4, односторонняя печать'],
  tasklist: ['Готово: оба макета', 'Осталось: узнать время открытия'],
  finish: {
    summary: 'Оба варианта афиши готовы к согласованию.',
    partial: true,
    changes: ['Увеличен кегль адреса.'],
    evidence: ['Размер каждого макета сверен с листом А4.'],
    limitations: ['На афише пока нет времени открытия.'],
    metrics: []
  }
};

const approved = {
  ...draft,
  conversation: [...draft.conversation,
    'Редактор: «Открытие в полдень. Печатаем на белой бумаге».',
    'Дизайнер: «Время на афише, макет готов».'],
  files: ['Афиша к печати.pdf'],
  commits: [...draft.commits, 'Добавлено время открытия'],
  planner: ['Отдать в печать'],
  tasklist: ['Готово: согласован макет', 'Осталось: передать в типографию'],
  finish: {
    summary: 'Макет для печати согласован.',
    partial: false,
    changes: ['На афише указано открытие в 12:00.'],
    evidence: ['Редактор утвердил вариант на белой бумаге.'],
    limitations: ['Пробный оттиск ещё не видели.'],
    metrics: []
  }
};

const stage = document.querySelector('#stage');
const review = document.querySelector('sq-conversation-review');
function showStage() {
  review.snapshot = stage.value === 'approved' ? approved : draft;
}
stage.addEventListener('change', showStage);
showStage();
