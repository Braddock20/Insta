# Deploying InstaBaileys to Render

The bot talks to Instagram's own API over plain HTTP. There is no browser
in the image, so a free instance is enough: about **70 MB of RAM**, not the
400–500 MB a Chromium would need.

The Chromium generation of this bot is gone from the repository — there is
no `igbot/`, no `legacy-browser-bot/` and no Playwright anywhere in the
image. That was the thing that kept getting the account restricted.

---

## Deploy (free web service)

### By hand

1. Push the repository to GitHub (it is already there:
   **Braddock20/Insta**).
2. In Render: **New > Web Service**, connect the repository.
   - Runtime: **Docker**
   - Plan: **Free**
   - Region: **Oregon**
3. Environment variables:

   | Variable | What it does |
   |---|---|
   | `IGBOT_SESSIONID` | **The login.** The value of the `sessionid` cookie from your browser - or the whole cookie line you copied, the bot reads both. Treat it like a password. |
   | `IGBOT_API_TOKEN` | Any long random string. It protects the control API. Without it every route except `/api/health` stays closed. |
   | `IGBOT_LOG_LEVEL` | `INFO` by default. |
   | `IGBOT_POLL_SECONDS` | How often the conversation is read. The push channel is the fast path. |
   | `IGBOT_BASELINE_ONLY` | `true` reads the commands and runs nothing. |
   | `IGBOT_UNFOLLOW_ENABLED` | The master switch for every removal. |
   | `IGBOT_FOLLOW_ENABLED` | The master switch for every follow. |
   | `IGBOT_RISK_CEILING` | The daily ceiling on visible actions. |
   | `IGBOT_PROXY` | Only if the account is used from a country Instagram does not expect. |

4. Deploy, then open the service's **Logs** tab.

You should see:

```
✅ logged in as @yourhandle
🤖 watching as @yourhandle (every 5s, Ctrl-C to stop)
📡 the push channel is connecting — answers will come in seconds
```

### The repository is public — the cookie never goes into it

The cookie is a full login to the account. It lives in the Render
environment, never in the repository. `secrets/` and `state/` are in
`.gitignore` for exactly that reason.

---

## Using it

Send yourself a command in a DM — the note-to-self conversation. The bot
answers there.

```
/help                      the whole list
/scan                      read the whole graph (takes a few seconds)
/nonfollowers              who you follow that does not follow back
/unfollowers               remove every one of them
/unfollowall confirm       remove everybody — it asks twice
/suggestions               the accounts Instagram suggests
/autofollow on             follow those suggestions by itself
/steal @someone            follow that account's followers
```

---

## The control API

With `IGBOT_API_TOKEN` set, the service also answers:

| Route | What it does |
|---|---|
| `GET /api/health` | Always open. The health check. |
| `GET /api/stats` | The counters and the graph. |
| `GET /api/actions` | The recent follows and unfollows. |
| `GET /api/logs` | The tail of the log file. |
| `POST /api/follow` | `{"username": "someone"}` — queues a follow. |
| `POST /api/unfollow` | `{"username": "someone"}` — queues an unfollow. |
| `POST /api/suggestions` | Queues a suggestion run. |

The header is `Authorization: Bearer <IGBOT_API_TOKEN>`.

---

## When Instagram revokes the cookie

It happens. The bot does not die: it says so in the log, keeps the health
endpoint answering, and waits.

```
🔒 the session is gone — waiting 900s before trying again
```

Put a fresh cookie in `IGBOT_SESSIONID` and the next deploy picks it up.
The gap between the attempts is deliberately long — every attempt is a
login call, and Instagram counts those against the account.

### Or post it, without a deploy

The cookie can also be handed to the running service:

```bash
curl -X POST https://<your-service>/api/session \
  -H "Authorization: Bearer $IGBOT_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"cookie": "csrftoken=...; sessionid=..."}'
```

The answer says straight away whether Instagram accepted it. The cookie is
written to the session file with mode 600 — never to the repository, never
to a log — and the bot picks it up on its next pass. The environment
variable stays the answer for a cold start; the posted cookie is the
newest one.

This endpoint needs `IGBOT_API_TOKEN`. Without a token the API is closed
to everything except `/api/health`, which is the right default.

---

## The health check

Render probes `/api/health`. It answers while the bot is waiting for a
cookie, which is the point: a container that exits is an outage, a
container that waits is a sentence in a log.

The Docker image compiles the Rust engine during the build, so the fast
engine is there from the first start. `/engine` in the chat tells you
which one is in charge and how fast it is.
