# Deploying InstaBaileys to Render

The bot talks to Instagram's own API over plain HTTP. There is no browser
in the image, so a free instance is enough: about **70 MB of RAM**, not the
400–500 MB a Chromium would need.

> **Old note.** This file used to describe the previous generation — the
> Chromium bot with `IGBOT_COOKIE`, `IGBOT_PROFILE_DIR` and
> `igbot/selectors.yaml`. Those are gone. The `igbot/` folder and
> `legacy-browser-bot/` are kept only for reference; the running bot is
> `ibot/`.

---

## Deploy (free web service)

### By hand

1. Push the repository to a **private** GitHub repository.
2. In Render: **New > Blueprint**, connect the repository.
3. Render reads `render.yaml` and creates the service.
4. When prompted, enter:
   - `IGBOT_SESSIONID` — the value of the `sessionid` cookie from your
     authenticated browser. This is your account; treat it like a
     password.
   - `IGBOT_API_TOKEN` — any long random string. It protects the control
     API. Without it every route except `/api/health` stays closed.
5. Deploy, then open the service's **Logs** tab.

You should see a successful session check and then `watching as @…`.

### The log tells you what is happening

```
✅ logged in as @yourhandle
🤖 watching as @yourhandle (every 5s, Ctrl-C to stop)
📡 the push channel is connecting — answers will come in seconds
```

The last line is the push channel: when Instagram delivers a message over
the socket, the answer goes out in seconds instead of waiting for the
next poll. When the socket cannot be made, the bot falls back to polling
and says so.

---

## What the environment variables do

| Variable | What it does |
|---|---|
| `IGBOT_SESSIONID` | The login. Required. |
| `IGBOT_USERNAME` | Your handle. Only used for the self-test and `/whoami`. |
| `IGBOT_API_TOKEN` | Protects the HTTP control API. |
| `IGBOT_BASELINE_ONLY` | `true` reads the inbox and answers nothing. |
| `IGBOT_POLL_SECONDS` | How often the inbox is read. The push channel is the fast path. |
| `IGBOT_LOG_LEVEL` | `INFO` by default. |
| `IGBOT_API_ENABLED` / `IGBOT_API_PORT` | Turn the control API on. Off by default. |
| `IGBOT_PROXY` | Only if the account is used from a country Instagram does not expect. |
| `IGBOT_ACCEPT_REQUESTS` | Read message requests as part of the inbox poll. |
| `IGBOT_RISK_CEILING` | The daily ceiling on visible actions. |

Everything else lives in `config.yaml`, which is baked into the image.
Change it there and redeploy.

---

## The settings that matter on a server

### The free plan wipes the disk

A free instance sleeps after 15 minutes of inactivity and loses its
filesystem when it wakes up. That means:

* no SQLite database, no session file, no scanned lists;
* Instagram sees a **new device** every time the bot wakes up.

Two things make that survivable:

1. **The bot primes itself on a cold start.** It records everything in the
   inbox as seen and answers none of it, so it never answers a backlog
   twice. Look for `primed N messages` in the log.
2. **The keep-alive ping.** The bot pings its own `/api/health` endpoint
   every `keepalive.interval_seconds` (240 s by default), which stops
   Render from putting it to sleep at all. If you would rather use an
   outside service, point cron-job.org or UptimeRobot at
   `https://<your-service>.onrender.com/api/health` every 10 minutes.

A **paid worker with a disk** is the better configuration for an account
you care about: one long-lived device, one database, no cold starts.
Replace the service in `render.yaml` with:

```yaml
services:
  - type: worker
    name: instabaileys
    runtime: docker
    plan: starter
    dockerfilePath: ./Dockerfile
    dockerContext: .
    autoDeploy: false
    disk:
      name: instabaileys-state
      mountPath: /app/state
      sizeGB: 1
    envVars:
      - key: IGBOT_SESSIONID
        sync: false
      - key: IGBOT_BASELINE_ONLY
        value: "false"
      - key: IGBOT_POLL_SECONDS
        value: "60"
      - key: IGBOT_LOG_LEVEL
        value: INFO
      - key: IGBOT_LOG_FILE
        value: /app/state/igbot.log
```

A worker cannot receive inbound HTTP traffic, so `/api/health` is only
reachable from a web service.

---

## The Rust engine

The image builds a small Rust binary (`rust/igfast`) that walks the
follower and following lists at full speed and does the diff between
them. It is optional at runtime: if the binary is missing or Instagram
refuses it, the Python engine takes over in the middle of a scan, and the
log says which one ran (`engine : rust` in `/engine`).

The build stage is the slowest part of the deploy. If it fails, check
that the build log shows `cargo build --release` finishing.

---

## Turning the replies on

1. Run with `IGBOT_BASELINE_ONLY=true` for a few days. It reads the inbox
   and logs what it sees; it answers nothing.
2. Watch the log. When you trust it, set it to `false` and redeploy.
3. The reaction rules (`automations.rules`) are off by default too. Turn
   each one on individually.

---

## Before deploying

- Use a **private** repository.
- Never commit `secrets/cookies.txt`, the session file, the SQLite
  database or the logs. `.gitignore` covers all four — check it before
  the first push.
- Never paste a session cookie into source code, Git, a README, an issue
  or a chat. A cookie that has been shared is a cookie to burn: log out
  of Instagram everywhere and get a new one.

---

## Stopping the burn

Render bills compute by the second while a service is running. Suspend
the service when you are not testing it — a suspended service costs
nothing.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Instagram did not accept that cookie` | The session was revoked or expired. Instagram rotates the session cookie when you log in somewhere else. Copy a fresh one. |
| `session expired: ...` in the log | Same thing. The session manager rebuilds it once; if it keeps happening the cookie is dead. |
| The bot never replies | `IGBOT_BASELINE_ONLY` is still `true`, or `behaviour.baseline_only` is `true` in `config.yaml`. |
| `/scan` says the list came back short | Instagram is hiding some accounts. The scan says so instead of pretending; the number on your profile is the cross-check. |
| The service sleeps constantly | The keep-alive ping is not reaching `/api/health`, or it is more than 15 minutes apart. |
| The bot answers the same message twice after a restart | The state was lost (free tier). The priming pass should prevent this — check the log for `primed the inbox`. |
| Exit code 137 | The instance ran out of RAM. Free instances have 512 MB; this bot uses about 70 MB, so something else is wrong. |
| `the Rust engine failed` in the log | The Python engine took over. It is slower but correct. |
