# Turnstone patch: Models > Subscriptions

The change is the `subscriptions` branch of the fork
[storrijas97/turnstone](https://github.com/storrijas97/turnstone/tree/subscriptions)
(three commits on top of [turnstonelabs/turnstone](https://github.com/turnstonelabs/turnstone) release
`v1.9.5` (`a00b2f1c`, also `main` on 2026-12-15)), ready to open as a pull request:
[compare with upstream](https://github.com/turnstonelabs/turnstone/compare/main...storrijas97:turnstone:subscriptions).
It adds a **Subscriptions** tab to the console's Models page that drives this bridge.

The same commits are in `turnstone-patch/0001-subscriptions.patch` (a `git format-patch`
series). Apply it with:

```sh
cd turnstone
git checkout -b subscriptions v1.9.5
git am /path/to/turnstone-subscription-bridge/turnstone-patch/0001-subscriptions.patch
```

## What it changes

| File | Change |
|---|---|
| `turnstone/core/settings_registry.py` | Adds a `subscriptions` section: `bridge_url`, `bridge_api_key` (secret), `auto_sync` (bool, off), `context_window` (int, 200000). |
| `turnstone/console/server.py` | Adds five admin routes under `/v1/api/admin/subscriptions` (below), helpers that create model definitions for the bridge, and an hourly auto-sync task in the lifespan. |
| `turnstone/console/static/index.html` | Adds the Subscriptions sub-tab and panel under Models. |
| `turnstone/console/static/admin.js` | Adds the panel: sign-in cards, model picker and auto-sync toggle. It is DOM-built (`textContent` only, no `innerHTML`), and adds a Settings section label. |
| `tests/test_subscriptions_console.py` | 10 tests: settings, alias naming, definition creation, de-duplication, per-model effort support, and auto-sync on and off. |

The diff only adds lines; no existing line changes.

## Routes

All routes require `admin.models`.

| Route | |
|---|---|
| `GET /v1/api/admin/subscriptions[?refresh=1]` | Bridge sign-in state, plus each offered model with the alias it is already defined under (or `null`). |
| `POST /v1/api/admin/subscriptions/chatgpt/login/start` | Returns `{authorize_url}`. |
| `POST /v1/api/admin/subscriptions/chatgpt/login/finish` | `{redirect_url}`. Audited as `subscriptions.chatgpt.sign_in`. |
| `POST /v1/api/admin/subscriptions/chatgpt/logout` | Audited as `subscriptions.chatgpt.sign_out`. |
| `POST /v1/api/admin/subscriptions/models` | `{backend: "chatgpt"\|"claude", models: [...]\|"all"}`. Only models the bridge currently offers are accepted. |

## How models are defined

Each model becomes an `openai-compatible` definition with these fields:

- `base_url` is `<bridge_url>/v1` and `api_key` is the bridge key.
- `max_concurrency` is 2, and `context_window` comes from the setting.
- `supports_effort` and `supports_vision` are on.
- ChatGPT models also get `server_compat.api_surface = "responses"` and replay reasoning.
- Aliases are `<model>-chatgpt` and `<model>-subscription`, with a `-2` suffix on a collision.

Each creation is audited as `model_definition.create` with
`source: subscriptions.<backend>`. After any change, the console runs the same reload
fan-out as *Sync to Nodes*.

## Design notes

- **Why a sidecar:** the bridge keeps the subscription credentials out of Turnstone's
  database and processes. The ChatGPT credential lives in the bridge's volume, and the
  Claude login lives in Claude Code's own config directory, which the bridge never
  reads.
- **No Claude sign-in button.** Anthropic's terms don't allow apps to offer a Claude.ai
  login or handle subscription credentials. Users sign in to the unmodified Claude Code
  binary themselves. The tab reports status and shows the command.
- **ChatGPT redirect:** OpenAI requires a loopback redirect
  (`http://127.0.0.1:<port>/auth/callback`). Turnstone's console is usually on another
  machine, so the user pastes the address the browser lands on. The state is matched
  server-side and expires after 15 minutes.
- **One person only.** These are personal subscriptions, and neither provider allows
  sharing them. A multi-user deployment should restrict these models (for example with
  model governance) to the subscriber.

## Full files

[`turnstone-patch/files/`](turnstone-patch/files/) holds complete copies of the five
changed Turnstone files at the patch's final state, for reading on GitHub.
