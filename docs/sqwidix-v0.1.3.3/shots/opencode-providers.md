<!-- Источник: https://github.com/sst/opencode/blob/dc5307426a86a0949beb8d55f6e8d5a5b9ebf59e/services/site/src/docs/content/providers.mdx
     Лицензия репозитория: MIT. Снимок официальной документации для сравнения, 2026-12-11. -->

---
title: "Providers"
description: "Connect OpenCode to model providers such as OpenCode Go, ChatGPT, a Google AI Ultra plan, Amazon Bedrock, Google Vertex, GitHub Copilot, and Ollama, or add a custom one."
---

OpenCode includes a provider and model catalog from [models.dev](https://models.dev). For most providers, connect an
account first, then select a model.

## Setup

Run `/connect`, choose a provider, and enter its credentials. Then run `/models` to select one of its models.

```text
/connect
/models
```

## Go

[OpenCode Go](/console/go) is an optional subscription for coding models tested by the OpenCode team. Subscribe in the
[console](https://opencode.ai/console), then connect your **OpenCode** account.

```text
/connect
# Select OpenCode, then sign in with your OpenCode account.
/models
```

See the [Go guide](/console/go) for usage limits, endpoints, and privacy details.

## ChatGPT

Use a ChatGPT Plus or Pro plan instead of an OpenAI API key. Connect **OpenAI**, then choose **Sign in with ChatGPT**
or one of the legacy **Codex** sign-in methods. Usage counts against your plan, so these models show no cost.

```text
/connect
/models
```

### Context limits

By default, OpenCode caps the context window for these sign-ins below each model's real limit. The caps match the
defaults in Codex, so your plan usage is consumed at a similar rate as it would be in other OpenAI products.

| Model                 | Input limit |
| --------------------- | ----------- |
| GPT-6.1 Sol and newer | 500,000     |
| Older models          | 272,000     |

To opt out, disable the cap plugin in your config. The `-` prefix turns off a built-in plugin; all other plugins stay
enabled.

```jsonc title="opencode.jsonc"
{
  "plugins": ["-opencode.provider.openai-context-caps"],
}
```

## Claude Agent

Use your Claude plan or another Claude Code login. Claude Agent runs Claude Code on your machine, so install Claude Code
2.1.248 or later and sign in first.

```bash
claude auth login
```

Then connect **Claude Agent** and choose a model. The model list comes from Claude Code. Effort levels are variants, such
as `claude-agent/opus#high`.

```text
/connect
# Select Claude Agent.
/models
```

See [Claude Agent](/claude-agent) for details.

## Google

OpenCode supports Gemini models from Google with a Google AI Ultra plan or a Gemini API key. Run `/connect`, pick
Google AI Ultra plan and choose Sign in with Google (AI Ultra), or pick Gemini API key and paste a key from
[Google AI Studio](https://aistudio.google.com/apikey).

Signing in with your Google AI Ultra plan is a pilot. It includes a monthly allowance shared across all Gemini models,
separate from your limits in other Google apps. These requests follow Google's
[Unpaid Services Terms](https://ai.google.dev/gemini-api/terms#unpaid-services): Google logs prompts, code, tool calls
and responses to improve its models, including through human review. Use a Gemini API key if you need Google's paid
data terms. [Learn more](https://ai.dev/connect) about using your plan in other apps.

## Custom

Add a provider when its API is not already in the catalog. This OpenAI-compatible example defines the credential,
runtime package, endpoint, and first model together.

```jsonc title="opencode.jsonc"
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "acme": {
      "name": "Acme",
      "env": ["ACME_API_KEY"],
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "https://llm.acme.example/v1",
      },
      "models": {
        "qwen3-coder": {
          "name": "Qwen 3 Coder",
        },
      },
    },
  },
}
```

The `providers` object is keyed by the provider ID used in model references, such as `acme/qwen3-coder`.

| Field | Purpose |
| --- | --- |
| `name` | Display name. |
| `env` | Ordered environment variable names that can provide the credential. |
| `package` | Runtime provider package. |
| `canonical` | Built-in provider ID whose catalog defaults this provider inherits. |
| `compatibility` | API quirks shared by every model of this provider. See [Compatibility](/models#compatibility). |
| `settings` | Typed OpenCode controls and JSON options passed to the runtime package. |
| `headers` | String-valued HTTP headers added to requests. |
| `body` | JSON fields merged into request bodies. |
| `models` | Models to add or override, keyed by the OpenCode model ID. |

## Endpoint

Override `settings.baseURL` to send a catalog provider through a proxy or compatible endpoint. Its existing package,
models, and connection still apply.

```jsonc title="opencode.jsonc"
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "anthropic": {
      "settings": {
        "baseURL": "https://llm-proxy.example.com/anthropic",
      },
    },
  },
}
```

`settings` is package-specific. A field only has an effect when the selected package supports it.

## Requests

Use `headers` for additional HTTP headers and `body` for JSON fields that should be merged into every request body.

```jsonc title="opencode.jsonc"
{

<!-- Сокращено до первых 160 строк; полный файл — в клоне по ссылке в шапке. -->
