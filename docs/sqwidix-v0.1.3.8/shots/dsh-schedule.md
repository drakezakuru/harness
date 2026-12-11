<!-- Источник: docs/user/guide/schedule.md (строки 1,20), репозиторий deepseek-ai/deepseek-harness, commit 741a7ae1a55f760398cf93ae3fd9dbd97cb07e90, лицензия MIT -->
<!-- Cron-аналог: Host Schedule, RFC 5545, четыре инструмента, страница Automation tasks -->

# Schedule reminders

English | [中文](schedule.zh.md)

## Summary

Ask the model in a conversation to create, list, view, edit, pause, resume, or delete reminders. Each reminder repeats by its rule and delivers its instruction to an existing conversation, to one new conversation, or to a new conversation at every occurrence. The Automation tasks page lists every reminder of the Host and can create, edit, run, pause, resume, and delete one. Delivered one-shot tasks remain available until you explicitly delete them.

## Table of Contents

- [Create reminders](#create-reminders)
- [Inspect, run, and delete tasks](#manage-tasks)
- [Edit a task](#edit-timing)
- [Timing and delivery reference](#timing-and-delivery)
- [Further Exploration](#further-exploration)

<a id="create-reminders"></a>
## Create reminders

The shipped Web profile includes the Host Schedule service and the Automation tasks page. Configure a model provider before asking it to create reminders.
