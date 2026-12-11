# shots/ — что здесь лежит и откуда

Все файлы — либо машинный capture нашего CLI, либо дословные копии официальных документов и
тестовых снапшотов интерфейса из клонов (Apache-2.0). Ничего не редактировалось и не
перерисовывалось вручную. SHA-256 — первые 16 hex-символов, для сверки.

Клоны: `/home/deck/.cache/harness-research-2026-12/codex` (`55616cb8eac4e7e05162eed041442bc3e6854fba`),
`/home/deck/.cache/harness-research-2026-12/gemini-cli` (`3b93d2adadb078e516eb71c51b97d5150ff05c15`).

## Наши экраны (машинный capture)

Рецепт из задания слота, из корня worktree `2f3ccc2`:

```bash
PYTHONPATH=harness/src python3 -c "import sys; sys.argv=['sqwidix','surfaces']; from sqwidix.cli import main; main()"
```

| Файл | Размер | sha256[:16] | Команда/источник |
|---|---:|---|---|
| `ours-surfaces.txt` | 477 | `dc6e12092913b176` | `sqwidix surfaces` |
| `ours-surfaces.json` | 959 | `5e45aad65d5f193c` | `sqwidix surfaces --json` (валидный JSON) |
| `ours---help.txt` | 2636 | `f914e5fea359b6f6` | `sqwidix --help` |
| `ours-run---help.txt` | 3304 | `eb2ae55559631dd5` | `sqwidix run --help` |
| `ours-chat---help.txt` | 1138 | `67e23ebdbf4aaf48` | `sqwidix chat --help` |
| `ours-handoff---help.txt` | 329 | `6346f2caa5f27800` | `sqwidix handoff --help` |
| `ours-execution-policy---help.txt` | 165 | `db5b35796e4cae5b` | `sqwidix execution-policy --help` |
| `ours-chat-slash-help.txt` | 1881 | `05712b233d5013d5` | вызов `_handle_slash(state, "/help", print)` из `harness/src/harness/tui/chat_repl.py`; первая строка добавлена командой capture, остальное — дословный текст `/help` |

Коды возврата всех capture — 0. Модель не вызывалась, сеть не использовалась.

## Codex CLI (дословные копии из клона)

| Файл | Размер | sha256[:16] | Источник в клоне |
|---|---:|---|---|
| `codex-approval-modal-exec.snap` | 548 | `6d1120d5645c6f8c` | `codex-rs/tui/src/chatwidget/snapshots/codex_tui__chatwidget__tests__approval_modal_exec.snap` |
| `codex-approvals-selection-popup.snap` | 473 | `8051778117c0b5aa` | `codex-rs/tui/src/chatwidget/snapshots/codex_tui__chatwidget__tests__approvals_selection_popup.snap` |
| `codex-status-widget-and-approval-modal.snap` | 1566 | `6a2531dc01cf9e44` | `codex-rs/tui/src/chatwidget/snapshots/codex_tui__chatwidget__tests__status_widget_and_approval_modal.snap` |
| `codex-docs-exec-stub.md` | 146 | `49eac6fd452d2176` | `codex/docs/exec.md` — доказательство, что docs в репозитории являются заглушкой со ссылкой на developers.openai.com |

Снапшоты — машинно сгенерированный тестами текст экрана (vt100), то есть официальное
представление интерфейса, а не скриншот и не пересказ.

## Gemini CLI (дословные копии из клона)

| Файл | Размер | sha256[:16] | Источник в клоне |
|---|---:|---|---|
| `gemini-headless.md` | 1578 | `42718e00f5acac2a` | `docs/cli/headless.md` |
| `gemini-checkpointing.md` | 3115 | `cb4261f5390134e5` | `docs/cli/checkpointing.md` |
| `gemini-rewind.md` | 2330 | `ed3e2ea2d3f021b1` | `docs/cli/rewind.md` |
| `gemini-sandbox.md` | 18348 | `e916b37d7ea09a78` | `docs/cli/sandbox.md` |
| `gemini-policy-engine.md` | 21653 | `147bb923c0612db5` | `docs/reference/policy-engine.md` |
| `gemini-plan-mode.md` | 19595 | `373ead37591eff0f` | `docs/cli/plan-mode.md` |
| `gemini-keyboard-shortcuts.md` | 23917 | `ebce6750916d66c5` | `docs/reference/keyboard-shortcuts.md` |

## Чего здесь нет и почему

- **Скриншотов Codex/Gemini нет:** их CLI не запускался (правило слота — не исполнять чужой код),
  а рисовать интерфейс «по памяти» запрещено. Вместо этого — официальные TUI-снапшоты и docs.
- **Живых прогонов моделей нет:** ни наш, ни чужой CLI не вызывал модель.
- **Официальный сайт Codex не сохранён:** `developers.openai.com/codex/*` отдаёт 308 на
  `learn.chatgpt.com`; страницы не архивировались, чтобы не тащить в репозиторий чужой HTML.
  Факт редиректа зафиксирован в `AUDIT.md`.
