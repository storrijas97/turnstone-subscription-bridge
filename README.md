# turnstone-subscription-bridge

Use a personal **ChatGPT plan** (Plus/Pro) or **Claude subscription** (Pro/Max) as a
model in [Turnstone](https://github.com/turnstonelabs/turnstone) instead of
pay-per-token API credit.

It runs as a small sidecar container on Turnstone's Docker network. To Turnstone it
looks like any `openai-compatible` endpoint, so Turnstone itself is unchanged:

```
Turnstone node ──openai-compatible──▶ subbridge:8080 ─┬─▶ api.openai.com/v1/responses   (ChatGPT plan token)
                                                      └─▶ claude -p (official Claude Code CLI, your own login)
```

| Route | Backend | Turnstone API surface |
|---|---|---|
| `POST /v1/responses` | ChatGPT plan, via OpenAI's [Sign in with ChatGPT for open-source apps](https://developers.openai.com/siwc/token-sharing-open-source) | `responses` (`capabilities.server_compat.api_surface`) |
| `POST /v1/chat/completions` | Claude subscription, via the unmodified [Claude Code CLI](https://code.claude.com/docs/en/headless) | `chat` (default) |
| `GET /v1/models` | both (`claude-opus`, `claude-sonnet`, `claude-haiku`, `claude-fable`, plus your plan's GPT models) | |
| `GET /health` | sign-in state, no auth | |

A small admin API lets Turnstone's console run the sign-ins and pick models:

| Route | |
|---|---|
| `GET /admin/status[?refresh=1]` | ChatGPT and Claude Code sign-in state |
| `GET /admin/models` | the models each signed-in subscription offers |
| `POST /admin/chatgpt/login/start` | returns the OpenAI `authorize_url` |
| `POST /admin/chatgpt/login/finish` | `{"redirect_url": ...}`: the address the browser ended on |
| `POST /admin/chatgpt/logout` | revokes the refresh token and deletes the record |

Every `/v1` and `/admin` route needs `Authorization: Bearer $SUBBRIDGE_API_KEY`. No host
port is published, so only containers on Turnstone's network can reach it.

## Turnstone UI (Models > Subscriptions)

A companion Turnstone branch,
[`storrijas97/turnstone-sub-bridge@subscriptions`](https://github.com/storrijas97/turnstone-sub-bridge/tree/subscriptions)
(a fork of turnstonelabs/turnstone; also available as a patch, see [TURNSTONE_PATCH.md](TURNSTONE_PATCH.md)),
adds a **Subscriptions** tab under Models. Step-by-step setup and usage instructions are in the fork's
[docs/subscription-bridge.md](https://github.com/storrijas97/turnstone-sub-bridge/blob/subscriptions/docs/subscription-bridge.md).
The tab:

- **ChatGPT plan:** *Sign in with ChatGPT* opens OpenAI's page in a new tab. After you
  approve, the browser lands on a `http://127.0.0.1:1455/auth/callback?...` page that
  can't load. Paste that address into the box and press *Finish sign-in*. There's also
  *Sign out*.
- **Claude subscription:** shows whether Claude Code is signed in and on which plan.
  There's deliberately no sign-in button: Anthropic doesn't allow apps to offer a
  Claude login, so the tab shows the one-line `claude auth login` command to run on
  the bridge host.
- **Models:** Claude models come from the account's own Claude Code model list, grouped by family (Opus, Sonnet, Haiku, Fable), with an "always the latest" option per family plus each specific version. Fable shows a warning where it uses paid credits. Tick the models you want from each subscription and press *Add
  selected*, or *Add all*. Models already added are shown with their alias.
- **Auto-sync (off by default):** adds models that newly appear, checking hourly. It
  never removes models.

It is configured in Settings > Subscriptions: `subscriptions.bridge_url` (for example
`http://subbridge:8080`), `subscriptions.bridge_api_key` (secret) and
`subscriptions.context_window`.

### Screenshots

**Models > Subscriptions**, with both subscriptions signed in. Added models show their
Turnstone alias; Claude models are grouped by family.

![Models > Subscriptions tab](docs/screenshots/subscriptions-overview.png)

**ChatGPT sign-in:** after *Sign in with ChatGPT*, paste the address the browser lands on.

![ChatGPT sign-in with the paste-back box](docs/screenshots/subscriptions-chatgpt-sign-in.png)

**Claude signed out:** the tab shows Claude Code's own sign-in command instead of a button.

![Claude card when Claude Code is signed out](docs/screenshots/subscriptions-claude-signed-out.png)

**Settings > Subscriptions**

![Settings > Subscriptions section](docs/screenshots/settings-subscriptions.png)

Captured from a live console with
[`docs/screenshots/capture.py`](docs/screenshots/capture.py) (Playwright). Account emails
are replaced with `you@example.com` before the page renders. The two sign-in screenshots
use a signed-out status so the sign-in controls are visible.

## Is this allowed?

This is designed for **one person using their own subscription on their own server**.

- **ChatGPT:** OpenAI documents this flow for open-source and self-hosted apps:
  dynamic client registration, PKCE, and a token scoped to `chatgpt.tokens.use.direct`.
  No client secret or partner key is involved. Usage counts against the same plan
  limits as ChatGPT and Codex. OpenAI asks paid or remotely hosted apps to use its
  [interest form](https://openai.com/form/sign-in-with-chatgpt-interest/) instead.
- **Claude:** Anthropic does not let third-party apps offer a Claude.ai login or
  handle subscription credentials
  ([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)). The
  same page says this doesn't "prevent an end user from signing in to the unmodified
  Claude Code binary with their own Claude subscription". So this bridge never
  touches Claude credentials. The user signs in with `claude auth login` inside the
  container, Claude Code keeps the login in its own config directory, and the bridge
  only runs `claude -p`. Anthropic API-key variables are stripped from the child
  environment so requests always use the subscription. Advertised plan limits
  assume ordinary individual use.

**Do not expose either backend to other people.** Both logins belong to one person.

## Setup

```sh
git clone <this repo> && cd turnstone-subscription-bridge
cp .env.example .env && sed -i "s/^SUBBRIDGE_API_KEY=.*/SUBBRIDGE_API_KEY=$(openssl rand -hex 32)/" .env
chmod 600 .env
docker compose up -d --build        # joins the external network turnstone_turnstone-net
```

If your Turnstone network has a different name, set `TURNSTONE_NETWORK` in `.env`.

### Sign in to ChatGPT

The OAuth callback is `http://127.0.0.1:1455/auth/callback` on the machine running
the browser, so forward that port to the server:

```sh
# on the machine with the browser:
ssh -L 1455:127.0.0.1:1455 you@server
# then, in that SSH session:
cd turnstone-subscription-bridge && docker compose --profile login run --rm --service-ports chatgpt-login
```

Open the printed URL, sign in and approve access. The credential record is written to
the `bridge-data` volume (`/data/chatgpt.json`, mode 0600). The access token lasts an
hour and is refreshed automatically; the refresh token rotates and lasts 30 days from
its last use. Check with `docker compose exec subbridge python /app/login_chatgpt.py --status`.
Sign out (revokes the refresh token) with `--logout`.

### Sign in to Claude

```sh
docker compose exec -it subbridge claude auth login
```

This is Claude Code's own login. Open the link, sign in with your Pro/Max account and
paste the code back. The login lives in the `claude-config` volume. Check with
`docker compose exec subbridge claude auth status`.

### Add the models to Turnstone

Create model definitions (admin console → Models, or `POST /v1/api/admin/model-definitions`),
then reload:

```json
{
  "alias": "gpt-6.2-sol-chatgpt",
  "model": "gpt-6.2-sol",
  "provider": "openai-compatible",
  "base_url": "http://subbridge:8080/v1",
  "api_key": "<SUBBRIDGE_API_KEY>",
  "context_window": 200000,
  "max_concurrency": 2,
  "replay_reasoning_to_model": true,
  "capabilities": {"supports_effort": true, "supports_vision": true,
                   "server_compat": {"api_surface": "responses"}}
}
```

```json
{
  "alias": "claude-sonnet-subscription",
  "model": "claude-sonnet",
  "provider": "openai-compatible",
  "base_url": "http://subbridge:8080/v1",
  "api_key": "<SUBBRIDGE_API_KEY>",
  "context_window": 200000,
  "max_concurrency": 2,
  "capabilities": {"supports_effort": true, "supports_vision": true}
}
```

## How each backend works

### ChatGPT plan (`app/chatgpt.py`, `app/login_chatgpt.py`)

- **Sign-in:** first sign-in uses `client_id=dynamic_agent_client` with
  `agent_name_hint` and a stable per-host `ext_agent_host_id`; the callback returns the
  issued `client_id`, which is reused for later sign-ins (with `id_token_hint`).
  ID-token claims (nonce, audience, issuer, expiry) and the granted plan scope are
  checked before anything is saved.
- **Refresh:** serialized with a lock, rotating the refresh token atomically. Terminal
  refresh errors clear the tokens and ask for a new sign-in.
- **Request shaping:** forces `store: false` and `stream: true`. It drops the fields
  the plan route rejects (`max_output_tokens`, `temperature`, `top_p`, `metadata`,
  `truncation`, `previous_response_id`, `service_tier`, …) and turns `system`-role
  input items into `developer` items. It removes unsupported hosted tools (image
  generation, file search, code interpreter, hosted MCP, …). Function tools,
  reasoning effort, encrypted reasoning replay and images pass through.
- **Responses:** the upstream SSE stream is passed through byte for byte. A
  non-streaming client gets the final `response.completed` object. A 401 triggers one
  forced refresh and a retry.

### Claude subscription (`app/claude_bridge.py`, `app/inert_mcp.py`)

Each Chat Completions request is one `claude -p` run:

- **System prompt:** the client's system messages become `--system-prompt-file`.
  Claude Code's own agent prompt and built-in tools are off (`--tools ""`), and so are
  user/project settings, hooks, slash commands and session files.
- **Tools:** the client's tools are advertised through a per-request inert stdio MCP
  server that never answers `tools/call`. The bridge reads the model's `tool_use`
  blocks from the stream and stops Claude Code as soon as the first model response
  ends (`message_stop`). Nothing runs inside the container, and no second model
  request is made. Turnstone executes the tools and sends results next turn, as with
  any other model.
- **History:** sent as one stream-json user message. Earlier turns, tool calls and
  tool results become a tagged transcript, the latest user message follows, and
  images become image blocks. The prefix is stable from turn to turn, so Claude Code's
  prompt caching still applies.
- **Streaming:** text and thinking deltas stream back as Chat Completions chunks
  (`content` / `reasoning_content`), followed by `tool_calls` and usage.
- **Effort:** `reasoning_effort` maps to `--effort`, and `none` disables thinking.
  `max_tokens` and `temperature` are ignored; Claude Code chooses them.
- **Limits:** runs are limited by `CLAUDE_MAX_CONCURRENCY` (default 2). A plan limit
  comes back as HTTP 429.

Known limitations: history is replayed as a transcript rather than native message
turns, so it is not byte-identical to an API conversation. Each request pays Claude
Code's start-up cost (about 1–2 s). The context window is whatever the CLI's model
route allows.

## Tested

Re-checked on 2026-12-21 against upstream Turnstone `main` `3f3adc8c` (1.9.5 plus 10
commits) with the `subscriptions` branch rebased onto it: plain answers and tool calls
through both routes (`claude-haiku` on chat, `gpt-6.3-astra` on responses) worked
through Turnstone's `openai-compatible` provider.

Tested on 2026-12-08 against Turnstone 1.9.4 (`d5eae7ac`) with Claude Code 2.1.337.
Each check was run through Turnstone's own `create_provider` / `create_streaming`
code from a Turnstone node:

- **ChatGPT plan** (`gpt-6.2-sol`): plain answers, parallel function calls, streaming,
  encrypted-reasoning replay over a follow-up turn, and a forced token refresh with
  refresh-token rotation all worked.
- **Claude subscription** (`claude-haiku`, `claude-sonnet`, `claude-opus`): plain
  answers, parallel tool calls, a tool-result round trip, image input and
  `reasoning_effort` all worked. No Claude Code or MCP processes were left behind
  after requests.

## Configuration

| Variable | Default | |
|---|---|---|
| `SUBBRIDGE_API_KEY` | required | shared secret Turnstone sends |
| `TURNSTONE_NETWORK` | `turnstone_turnstone-net` | external Docker network to join |
| `CLAUDE_MAX_CONCURRENCY` | `2` | parallel `claude -p` runs |
| `CLAUDE_REQUEST_TIMEOUT` | `900` | seconds per Claude request |
| `SIWC_APP_NAME` | `Turnstone` | name shown on OpenAI's consent screen |
| `LOG_LEVEL` | `INFO` | tokens and credentials are never logged |

## Notes for Turnstone maintainers

This is a sidecar on purpose: it needs no Turnstone changes. If it were folded into
Turnstone it would map naturally onto:

- **A `chatgpt-plan` provider:** the existing `OpenAIResponsesProvider` with a token
  source that refreshes the SIWC credential, plus the field filtering in
  `chatgpt.sanitize()`. Turnstone always sends `max_output_tokens`, which this route
  rejects. A console flow for the browser sign-in would replace `login_chatgpt.py`.
- **A `claude-code` provider:** an external-process provider that spawns
  `claude -p --input-format stream-json --output-format stream-json
  --include-partial-messages`. Credentials must stay inside Claude Code, and each user
  must sign in with their own subscription.

## License

Apache-2.0, matching Turnstone.
