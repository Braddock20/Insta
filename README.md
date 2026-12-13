# InstaBaileys — the follow / unfollow bot

**One job, done properly: keeping your Instagram follow graph in the shape
you want it.**

It speaks Instagram's own mobile API over plain HTTP — the same protocol the
phone app uses, without the app. That means about **70 MB of RAM**, answers
in seconds, and no browser fingerprint for Instagram to lock onto.

Every command is sent to yourself in a DM. There are no other commands:

```
/scan                     read every follower and following
/nonfollowers             the people you follow that do not follow back
/unfollowers              remove every one of them
/unfollowall confirm      remove everybody you follow
/follow @someone          follow one account
/unfollow @someone        unfollow one account
/followback               follow the people who followed you
/suggestions              the accounts Instagram suggests
/autofollow on            follow those suggestions by itself
/steal @someone           follow that account's followers
```

---

## Read this first: the honest risk

This talks to Instagram's **private mobile API**. It is unofficial, and
unofficial automation breaks when Instagram changes something.

What this project does about it:

* **It is capped.** Every visible action has an hourly and a daily cap. The
  caps are yours to change in `config.yaml`.
* **It looks like one device.** The device fingerprint and the session are
  saved and restored, so the account does not appear as a new phone on every
  restart. This is the single biggest reason accounts get logged out.
* **It fails quiet.** When Instagram changes an endpoint, the bot reports the
  failure and keeps the state. It never spams retries at an API that is
  refusing it.
* **It never uses a browser.** The old build drove Chromium against
  instagram.com, and that is exactly what got the account restricted — again
  and again, even on the smoke tests.
* **Your password is optional.** A session cookie is enough.

Start with `baseline_only: true` for a day if the account is your business.

---

## Why not a browser?

| | Browser build | InstaBaileys |
|---|---|---|
| RAM | 400–500 MB (Chromium alone) | ~70 MB |
| Render free tier (512 MB) | Out of memory, service killed | Fits with room to spare |
| Time to answer | 20–60 s per page load | ~1 s per call |
| Login | Fresh device fingerprint each start | One saved identity, reused |
| Detection | Headless browser fingerprints | An ordinary app client |
| Dependencies | Chromium + 200 MB of drivers | 2 Python packages + one small binary |

The Chromium build is gone from this repository. There is no Playwright, no
browser, and no code path that can open one.

---

## Quick start

```bash
git clone https://github.com/Braddock20/Insta.git
cd Insta
./install.sh                       # a virtualenv and the two dependencies

# put your session cookie in secrets/cookies.txt
#   the value of the "sessionid" cookie from your browser

.venv/bin/python -m igbot login     # check the cookie
.venv/bin/python -m igbot doctor    # check the session, the engine, the graph
.venv/bin/python -m igbot watch     # run the bot
```

Then send yourself `/help` in a DM.

### The fast engine

The follower and following lists are **cursor paged**: the first page is all
you get for free, and everything after it needs a token only the previous
page hands over. A naive scraper stops at thirty people and calls it a day.

So there is a second engine: a small Rust binary (`igfast`) that walks the
whole chain at full speed, parses the raw JSON without building a single
Python object, and writes the result straight to a file. It is optional —
the bot falls back to pure Python, in the middle of a scan, if the binary is
missing or broken.

```bash
make rust          # build it into bin/igfast
make test         # the test suite (no account, no network)
```

---

## The commands

### Reading the graph

| Command | What it does |
|---|---|
| `/scan` | Read every follower and every following account |
| `/followers [user] [n\|all]` | Who follows that account |
| `/following [user] [n\|all]` | Who that account follows |
| `/profile @user` | The numbers of one account |
| `/mutuals` | Who follows you and you follow back |
| `/fans` | Who follows you that you do not follow back |
| `/nonfollowers` | Who you follow that does not follow back |

`/nonfollowers --sort oldest` puts the accounts you followed longest ago
first — the ones most likely to have stopped following back. That order
costs nothing: the position is already in the list.

### Following

| Command | What it does |
|---|---|
| `/follow @user` | Follow one account |
| `/unfollow @user` | Unfollow one account |
| `/followback` | Follow the people who followed you and you do not follow back |
| `/followrequests` | The accounts waiting to follow you |
| `/approve @user` | Accept a follow request |
| `/decline @user` | Refuse a follow request |
| `/suggestions [n]` | The accounts Instagram suggests |
| `/autofollow on\|off\|run\|status` | Follow the suggestions by itself |
| `/steal @user [n] [--min 1000]` | Follow another account's followers |

### Cleaning up

| Command | What it does |
|---|---|
| `/unfollowers [n] [dry]` | Unfollow every account that does not follow back |
| `/unfollowall [n] [dry]` | Unfollow everybody — asks twice |
| `/whitelist add @user` | An account that is never unfollowed |

`/unfollowall` answers with a preview and waits for `confirm`:

```
/unfollowall
⚠️ this would unfollow everybody — 528 account(s).
...
send  /unfollowall confirm  to do it for real.
```

### The bot itself

`/status`, `/whoami`, `/health`, `/ping`, `/engine`, `/risk`,
`/caps`, `/jobs`, `/tasks`, `/cancel`, `/quiet`, `/help`.

---

## How it works

```
   your DM ──▶ Instagram push channel ──▶ InstaBaileys ──▶ the command
            (or the poll, if push is down)     │
                                               └──▶ risk guard (caps, gaps, safe mode)
```

* **The scanner** walks the whole follower and following chain, writes both
  lists to disk and into SQLite, and works out the three groups: the
  non-followers, the mutuals and the fans. The next question about the
  graph is answered from the database in milliseconds.
* **The engine** is the Rust binary when it is there, Python otherwise. Both
  return the same thing, so nothing above it knows which one ran.
* **The risk guard** holds the hourly and daily caps, the gap between two
  visible actions, the warm-up ramp for a new account, and the safe mode
  that stops everything when Instagram pushes back.
* **The commands** are parsed, run and answered. The long ones — a scan, a
  cleanup — run in the background, so the bot keeps answering while they
  work.

### Why the cleanup is safe

* The picture is taken again first, so the list is not from yesterday.
* **A picture that is not the whole truth is refused.** Instagram answers
  a request it does not trust with an empty list and no error at all. An
  empty follower list would say "everybody you follow does not follow you
  back", so zero is treated as a failure and never as a fact, the diff is
  only made from two whole lists, and a cleanup stops with an explanation
  instead of unfollowing the account.
* The order is shuffled, because a person does not unfollow in alphabetical
  order.
* The removals go through the fast engine, which does them in parallel.
* The whitelist always wins, and the daily caps still apply.

### Why it is fast

| What | How |
|---|---|
| The whole graph | The Rust engine walks both lists at once, without building Python objects |
| A page of the list | About 1.2 seconds through the small door, instead of 6.5 - 9.5 through the app fingerprint |
| The removals | The engine does them in parallel (`unfollow.concurrency`) |
| The follows | The same, through the engine's `follow` op |
| The command | The note-to-self thread is cached by id — one request a poll, not twenty |
| The pushes | Instagram's push channel delivers a command in seconds |

The gaps between the actions are still there — they are what keeps the
account from looking automated. `follow.gap_min`, `follow.concurrency` and
`unfollow.concurrency` in `config.yaml` are the knobs.

---

## How the bot stays unremarkable

Instagram's private API does not only check *what* you ask for — it checks
*how* you ask. The same account and the same cookie, seen from two
different clients, is flagged in minutes. So the bot keeps one identity and
one rhythm:

- **One phone, and it is the right one.** The fast engine does not invent a
  client of its own. It borrows the live client's device headers (device id,
  android id, family device id, timezone, capabilities, the nav chain, the
  app version), its cookie jar and its `Authorization` header. A request
  that carries the right sessionid but the wrong fingerprint is a request
  from a stranger.

  And the phone is not invented either: the `ig_did` cookie is the device
  id of the phone that owns the session, so that is the one the bot wears.
  Two runs in a row wearing two different device ids with the same cookie
  is one account on two devices at once - the shape of a stolen session,
  and the shape Instagram answers slowly and thinly.
- **One way of speaking.** Actions go out the way the app sends them:
  `friendships/create/{id}/` and `friendships/destroy/{id}/`, with the body
  wrapped in `signed_body=SIGNATURE.…` and the device fields inside it.
- **Two doors.** A read and an action are not the same request. An action
  is an action, and it goes out the way the app sends it. A read is only
  a question, so it goes out through the small door: two cookies, five
  headers, no token, no device ids, no claim.

  The difference was measured on the live account, on the same page, in
  the same minute:

  | | time per page | the answer |
  |---|---|---|
  | the app fingerprint | 6.5 - 9.5 s | 35 KB - and after a while, an empty list |
  | the small door | 1.2 - 2.8 s | the same accounts, every time |

  Instagram is not slow because the request is wrong. It is slow because
  the request claims more than it can prove, and the claim is where the
  time goes.
- **One rhythm.** No pause is ever exactly the same length twice — the
  page delay and the gaps between the follows and the unfollows are all
  jittered.
- **No bursts.** The visible actions run one at a time. The app never
  sends two follows in the same instant, and the daily cap is the real
  limit anyway; four at a time only makes the traffic burstier.
- **A scan that behaves like a scroll.** Instagram hands the follower list
  back twenty-five names at a time, so an account with six thousand
  followers is a few hundred pages. The engine pauses a little longer
  every twenty pages, the way a person looks at the screen before
  scrolling again — and a scan is reused for fifteen minutes, so a cleanup
  walks the list once instead of twice.
- **The library is the fallback, not a second identity.** When the engine
  cannot be reached, the Python path does the same work with the same
  session and the same headers.

The most conservative setup there is: `speed.engine: python` in
`config.yaml`. Every request then goes through the library itself — one
client, one fingerprint, one voice. The scan takes longer.

## The suggestion list

Instagram's own "Suggested for you" panel is `discover/chaining/` — the exact
surface the phone app renders. The bot asks for it, and for the expanded
`fetch_suggestion_details` when it wants the mutual-follower context.

Some accounts are refused there ("something went wrong"). When that happens
the bot falls back to the accounts you already follow: chaining for an
account you follow returns the accounts Instagram considers *similar* to it,
which is the same kind of list and works on an account Instagram refuses to
chain. The anchors are configurable in `suggestions.anchors`.

`/autofollow on` turns the automatic run on. It follows at most
`suggestions.follow_per_run` accounts per run, every
`suggestions.every_seconds` seconds, with the same gaps and the same caps
as a manual command.

---

## Deploying to Render

See [RENDER_DEPLOY.md](RENDER_DEPLOY.md). The short version:

1. Create a web service from this repository (Docker runtime, free plan).
2. Put the session cookie in `IGBOT_SESSIONID` and a token in
   `IGBOT_API_TOKEN`.
3. Deploy. The health endpoint answers on `/api/health`.

The image has **no browser in it** — the Rust engine is compiled in the
Docker build, the Python side is the only runtime.

---

## Configuration

Everything you are likely to change is in `config.yaml`. The parts that
matter most:

| Setting | What it does |
|---|---|
| `speed.engine` | `auto`, `rust` or `python` |
| `unfollow.enabled` | The master switch for every removal |
| `unfollow.all_enabled` | The switch for `/unfollowall` |
| `unfollow.concurrency` | How many removals happen at the same time |
| `unfollow.whitelist` | Accounts that are never removed |
| `follow.concurrency` | How many follows happen at the same time |
| `suggestions.every_seconds` | How often the automatic run happens |
| `steal.min_followers` | The smallest account that still counts as "active" |
| `behaviour.action_caps` | The hourly and daily caps |
| `risk.*` | The gaps, the burst window and the safe mode |

---

## Tests

```bash
make test
```

The suite runs against an in-memory fake Instagram — no account, no
network, no browser. It covers the command surface, the graph, the
cleanup, the whitelist, the caps and the command loop.

---

## Layout

```
ibot/
  client/      the contract, the live client (instagrapi), the fake
  bulk.py      the graph: the scanner, the diff, the engine
  commands.py  the command router
  dm.py        the command loop
  auto.py      the automatic follow from the suggestion list
  risk.py      the risk guard
  guardrails.py the caps
  store.py     SQLite: the graph, the counters, the queue
  session.py   the login and the device identity
  protocol.py  the app identity
rust/igfast/   the fast engine
tools/         the read-only probes
```
