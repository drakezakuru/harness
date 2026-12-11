# shots — сравнительные материалы 0.1.3.5

Все файлы сняты 2026-12-11 из клонов `--depth 1` и локального CLI. Ничего не выдумано; каждый файл — копия официального документа/кода или машинный capture.

## Наши экраны (машинный capture, без модели)

Рецепт (из корня worktree, `PYTHONPATH=harness/src`, модель и сеть не используются):

```bash
PYTHONPATH=harness/src python3 -c "import sys; sys.argv=['sqwidix','surfaces']; from sqwidix.cli import main; main()" \
  > docs/sqwidix-v0.1.3.5/shots/ours-surfaces.txt 2>&1
PYTHONPATH=harness/src python3 -c "import sys; sys.argv=['sqwidix','--help']; from sqwidix.cli import main; main()" \
  > docs/sqwidix-v0.1.3.5/shots/ours-help.txt 2>&1
# аналогично для code-search/sessions/handoff/plan/chat --help
```

| Файл | Что | Команда | SHA-256 |
|---|---|---|---|
| `ours-surfaces.txt` | контракт поверхностей (CLI/TUI/web/panel) | `sqwidix surfaces` | `dc6e12092913b176de99df1df6a28b98a203f5da93dc5fb7d3c873325b976b2b` |
| `ours-help.txt` | верхнеуровневый help, 23 команды | `sqwidix --help` | `f914e5fea359b6f66675945b71800aae35937139cc9fed415b98eea50c5053ca` |
| `ours-code-search-help.txt` | AST+BM25 поиск | `sqwidix code-search --help` | `bb3245fc9cf2a4b22e5bcd9c145f70c3b7ca370d74fb268486931cc4c14f6519` |
| `ours-sessions-help.txt` | list/show/export/resume/fork/archive/steer/pause/cancel | `sqwidix sessions --help` | `8a326a44774c800fdd006b0976776af4dd7fa76ed2b61dba24b1005fafd5f204` |
| `ours-handoff-help.txt` | терминальная квитанция | `sqwidix handoff --help` | `6346f2caa5f278005de0d3ff9a480fb4dc29336960998b6cd7c939e71f488708` |
| `ours-plan-help.txt` | plan ingest | `sqwidix plan --help` | `62191c85801b59cdd53feaf51c2496ed3d5bc97b8cbf3bdc937132fa2a38a1ba` |
| `ours-chat-help.txt` | интерактивный REPL | `sqwidix chat --help` | `67e23ebdbf4aaf4826a8b1f24731c617f5b53890eb0c5e7f5b21f66b40966777` |

## Официальная документация Aider

Клон `https://github.com/Aider-AI/aider`, commit `5dc9490bb35f9729ef2c95d00a19ccd30c26339c`, лицензия Apache-2.0. Файлы скопированы из `aider/website/docs/` без изменений.

| Файл | Источник в клоне | URL | SHA-256 |
|---|---|---|---|
| `aider-docs-repomap.md` | `aider/website/docs/repomap.md` | https://aider.chat/docs/repomap.html | `ac41c8843d66c04bb5951155015118ef702f107417be62f280cb8955baf1eec8` |
| `aider-docs-git.md` | `aider/website/docs/git.md` | https://aider.chat/docs/git.html | `1469e351b879780852b550b3b1d702d26cba36e2a7738b3613e2577441bbcf8c` |
| `aider-docs-benchmarks.md` | `aider/website/docs/benchmarks.md` | https://aider.chat/docs/benchmarks.html | `9a51e7200f672b532c9ebbf177646ac453ebe0dc35cff754c13f28c65c6aa521` |
| `aider-docs-unified-diffs.md` | `aider/website/docs/unified-diffs.md` | https://aider.chat/docs/unified-diffs.html | `16b627c7e09beb169494b32ea4b5177008f72e96daaa2bed1e43cac180c7d0c1` |
| `aider-code-repomap-excerpt.txt` | `aider/repomap.py` строки 100–180, 360–520 | — | `49a8a406d7991e3a3c3add3493770709a1f4729d35bedcefa98ba9e1d9ec0cf3` |
| `aider-code-autocommit-excerpt.txt` | `aider/coders/base_coder.py` строки 1590–1630, 2375–2420 | — | `7038040c739d3dd9ae6c4f48279faa51163dcacc027ee9dd6d3bb2ce1f49b850` |

## Официальная документация Cline

Клон `https://github.com/cline/cline`, commit `271201e0432e841a32e04ed4b00ee95d75cf7624`, лицензия Apache-2.0. Файлы скопированы из `docs/` и `sdk/` без изменений.

| Файл | Источник в клоне | URL | SHA-256 |
|---|---|---|---|
| `cline-docs-plan-and-act.mdx` | `docs/core-workflows/plan-and-act.mdx` | https://docs.cline.bot/core-workflows/plan-and-act | `2e0380afa33d4f3aca2117106a81bdaa803725b0c27b25f02b9c28cd18f810da` |
| `cline-docs-checkpoints.mdx` | `docs/core-workflows/checkpoints.mdx` | https://docs.cline.bot/core-workflows/checkpoints | `a7da9a10d10456f40460a1f7d038b4fe2e223a7448bf5e45e8f791807c6cb4f6` |
| `cline-docs-cline-rules.mdx` | `docs/customization/cline-rules.mdx` | https://docs.cline.bot/customization/cline-rules | `0af9ce3d0d87e7c1ad601fc414cc80e45599b22016b3db163bd7dd8851c61828` |
| `cline-docs-auto-approve.mdx` | `docs/features/auto-approve.mdx` | https://docs.cline.bot/features/auto-approve | `50fa4c19be284e83f684ca27f393ff96a1d731d4bdfe899e27697f3330fc71a2` |
| `cline-docs-tools.mdx` | `docs/tools-reference/all-cline-tools.mdx` | https://docs.cline.bot/tools-reference/all-cline-tools | `40ea1314c7d5e7a4ab5d633bb4c7344b6e211b9015aa7cd2521d9230204f9030` |
| `cline-code-checkpoints-excerpt.txt` | `sdk/packages/core/src/hooks/checkpoint-hooks.ts` строки 330–440, 580–720 | — | `3ee335fe46b13d9ef919d33eb577fb79ce2679f999207dc59831fdff8b722605` |
| `cline-code-planmode-excerpt.txt` | `sdk/packages/shared/src/prompt/cline.ts` строки 1–60 | — | `5743ebf32f6a3252e0511f77323a3a268d6dd757a5a234491808281c37e94373` |

## Замечания

- WebFetch использовался для проверки официальных страниц `aider.chat/docs/repomap.html`, `aider.chat/docs/git.html`, `docs.cline.bot/core-workflows/plan-and-act`, `docs.cline.bot/core-workflows/checkpoints`, `docs.cline.bot/customization/cline-rules`, `docs.cline.bot/features/auto-approve`; локальные копии в этом каталоге — первоисточник, потому что они привязаны к commit SHA.
- Скриншотов UI нет: слот выполнялся в headless-окружении, а официальные изображения — чужие ассеты; вместо них машинные текстовые capture нашего CLI и точные копии документации.
- `aider-docs-benchmarks.md` — страница с историческими числами; в AUDIT они помечены как исторические, не как текущее состояние.
