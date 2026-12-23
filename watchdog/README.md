# Watchdog

A Cloudflare Worker (free plan) that asks the bot's `/health` every 5 minutes. After
three bad answers in a row it restarts the service on Render and says so in Telegram, and
again when the bot is back. It tries at most three restarts, half an hour apart: with the
free hours used up, nothing helps until the 1st.

A 401, 403 or 429 is somebody refusing the question, not the bot being down, and is
only logged.

## Setup

In this folder. Each `secret put` asks for the value, so none of them ends up in the
repo or in the shell history.

```bash
npx wrangler@4 login
npx wrangler@4 deploy                        # creates the Worker and its storage
npx wrangler@4 secret put HEALTH_URL         # https://<service>.onrender.com/health
npx wrangler@4 tail                          # wait up to 5 min for "bot is up (200)"
```

If that says "unknown (HTTP 403)", Render refuses Cloudflare too: stop here. Otherwise:

```bash
npx wrangler@4 secret put RENDER_API_KEY     # permission: Services, read and write
npx wrangler@4 secret put RENDER_SERVICE_ID  # srv-..., in the service's address on Render
npx wrangler@4 secret put BOT_TOKEN
npx wrangler@4 secret put ALERT_CHAT_ID      # /chatid in a private chat with the bot
```

The deploy writes the storage's id into `wrangler.jsonc`. It is not a secret; keep it, so
the next deploy uses the same storage.

Tests: `npm test`, nothing to install.
