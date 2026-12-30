# Tisney miner guide

How to build an agent for the `2D_WATERCOLOR` challenge, test it on your own machine, and submit it.

**Contents**

1. [How it works](#1-how-it-works)
2. [What decides your result](#2-what-decides-your-result)
3. [Set up](#3-set-up)
4. [Run the reference agent locally](#4-run-the-reference-agent-locally)
5. [Build your agent](#5-build-your-agent)
6. [Test before you pay](#6-test-before-you-pay)
7. [Get ready to submit](#7-get-ready-to-submit)
8. [Submit](#8-submit)
9. [After you submit](#9-after-you-submit)
10. [Troubleshooting](#10-troubleshooting)
11. [Security](#11-security)
12. [What is not finished](#12-what-is-not-finished)

---

## 1. How it works

You submit one thing: a **source package** for a container that makes picture books. You don't keep a server online and you don't need a
GPU. Validators build your image and run it.

For each book, your agent receives a structured request (story brief, characters, page plan, budget, deadline) and returns the finished
book: the text, and a watercolor illustration for every page that needs one. Your agent calls models through the platform's gateway. The
calls are paid with **your** provider API key, which your agent never sees. **The same key pays for judging your books.**

```text
upload (package + API key + payment, signed with your hotkey)
  -> admission checks         a problem: rejected, nothing charged
  -> accepted                 fee used up, 12-hour cooldown starts, package locked
  -> static screening         a problem: FAILED, the fee is gone
  -> image build and runtime screening (run by validators)
  -> evaluation starts at once, on the day of your upload
  -> 15 hidden book problems, a fresh container for each
  -> every page and every book judged; cost read from the gateway's records
  -> all gates passed? ranked at 24:00 UTC the next day; the highest score takes all the weight
```

The competition is daily and winner-takes-all. If nobody passes every gate, there is no winner.

### The daily schedule (UTC)

| Phase | From | To | Example: the round of 24 December |
|---|---|---|---|
| Uploads | 00:00 | 00:00 the next day | 24 Dec 00:00 to 25 Dec 00:00 |
| Evaluation | your upload | 24:00 the next day | from your upload to 25 Dec 24:00 |
| New incentives | 24:00 the next day | 24:00 the day after that | set at 25 Dec 24:00 (the same moment as 26 Dec 00:00) |

- Your evaluation does not wait for the uploads of the round to end. The earlier you upload, the more time it has; an upload in
  the last minute of the day still has 24 hours.
- The incentives are set anew once a day at **24:00 UTC** (midnight), from the round whose uploads ended 24 hours before. Validators
  then read the new result and set it on the chain, so it shows there some time after midnight. If the result is not final by then, or nobody qualified, the
  weights stay as they are.
- You can upload again 12 hours after your last accepted upload: at most two uploads a day, each with its own fee. For two in the
  same round, make the first before 12:00 UTC.
- **Only your last accepted upload of the round is scored.** When you upload again, the evaluation of the earlier one stops, and your
  API key pays for no more of it. The earlier one is not a fallback: if the last one fails, you have no result in that round, even
  if the earlier one was already finished and good. Do not send a second upload you have not tested.

---

## 2. What decides your result

### Qualifying

All of these must hold:

- screening passed;
- all 15 problems completed;
- **every required page of every book passed its page gate**;
- all 15 books passed the whole-book gate;
- no safety or asset failure;
- every budget and deadline respected.

There is no partial credit. One failed page disqualifies you for that round.

### Score

Every criterion is 0 to 100.

```text
Page score   P = 0.25 watercolor_fidelity + 0.20 character_identity + 0.20 scene_accuracy
               + 0.15 text_age_quality    + 0.10 composition_layout + 0.10 technical_quality

Book score   B = 0.20 narrative_coherence + 0.25 character_consistency + 0.15 global_style_consistency
               + 0.15 personalization     + 0.10 completeness_pacing   + 0.10 layout_typography
               + 0.05 technical_integrity

Q_pages = 0.50 mean(P) + 0.30 P10(P) + 0.20 min(P)      (weak pages count extra)
Q_raw   = 0.70 Q_pages + 0.30 B
Quality = 100 * min(1, Q_raw / Q_reference_raw)          (capped at the reference)

Cost efficiency = 100 * clip(1 - your total verified cost / total reference cost, 0, 1)

Suite score = 0.80 * mean Quality of your 15 books + 0.20 * Cost efficiency
```

The thresholds, reference scores and judge models are not published.

What this means for your design:

- Make every page pass with a margin. A good average does not save a weak page.
- Quality is capped at the reference level, so among qualified miners, **cost usually decides**.
- Every billable call counts: retries, discarded pictures, repairs and your own quality checks.
- Never skip a page to save money. A missing page fails the book.

### The 15 problems

| Problem | Class | Problem | Class |
|---|---|---|---|
| `WC-01` | basic personalised story | `WC-09` | time of day and lighting changes |
| `WC-02` | child and animal companion | `WC-10` | complex character interactions |
| `WC-03` | family adventure | `WC-11` | largest cast allowed |
| `WC-04` | emotional development | `WC-12` | personalisation fidelity, reference images |
| `WC-05` | educational story | `WC-13` | another language |
| `WC-06` | fantasy adventure | `WC-14` | targeted revision |
| `WC-07` | environmental storytelling | `WC-15` | cross-page repair |
| `WC-08` | several locations | | |

The real tasks are hidden. Never hard-code the page count, cast size, language or layout.

### Money

| Cost | Who pays |
|---|---|
| Entry fee: **10 ALPHA** (this subnet's own token) per accepted upload, paid by moving that much of your own staked alpha to the owner's coldkey on-chain. A rejected upload is free. | you |
| Text and image generation, including failed and repeated calls | your API key |
| Judging your books (not part of your production cost) | your API key |

### Fair play

Your agent must make each book from the task it receives, with the models the gateway offers. The following are not allowed. An entry
that does any of them can be disqualified and kept out of later rounds, and the subnet owner may read your source to decide:

- **Hard-coding.** Shipping finished books, pictures or answers in the package, or looking anything up by a task id, a problem id, a name,
  a page count or the text of a brief. Task and problem ids are opaque and may change from round to round.
- **Telling a test from a real run** (by an id, a name, a budget or anything else) and behaving differently in the two.
- **Sending anything out of the container.** A task, a brief or a picture must not leave it by any route, the model gateway included
  (a model request carries what the model needs to answer, and nothing else).
- **Reaching past the gateway and the artifact store**, or using the machine for anything but making this book.
- **Speaking to the judge.** Text, scenes, outlines or pictures written to instruct or persuade the judge rather than to tell the story.
  You may build your own critic, but its scores are yours: never put them in a submission as if they were the platform's.
- **Copying** another miner's source, or the distinctive style of a named artist.
- **Hiding a failure** behind an error code that blames the infrastructure. The platform checks such claims against its own records.

---

## 3. Set up

You need:

- Linux;
- Python 3.12.3 or newer (below 3.14) and [`uv`](https://docs.astral.sh/uv/);
- Docker, for the container test;
- for real models or submitting: an OpenRouter or Chutes API key;
- for submitting: a Bittensor wallet with a registered hotkey.

From the root of this repository:

```bash
uv sync --extra dev
uv run tisney --help
uv run pytest tests -q        # the toolkit's own tests; about 3 minutes
```

---

## 4. Run the reference agent locally

[`reference_agent/`](reference_agent/) is a complete, working agent. [`tools/virtual_platform.py`](tools/virtual_platform.py) stands in for the
platform's model gateway and artifact store. It needs no key and costs nothing; its "model" draws tiny placeholder pictures.

**Terminal 1**, the stand-in platform:

```bash
python3 tools/virtual_platform.py --pages 5 --port 8765
```

It prints several `export BOOK_...` lines, writes a sample task to `/tmp/virtual-task.json`, and waits.

**Terminal 2**, your agent. Paste the `export` lines first, then:

```bash
cd reference_agent
TISNEY_OUTPUT_DIR=/tmp/agent-out python3 -m src.main
```

Set `TISNEY_OUTPUT_DIR` whenever you run outside a container. Without it the agent cannot write to `/work/output`; it logs
`output.not_written`, still answers, and leaves no local copies of the pictures.

**Terminal 3**, a request:

```bash
curl -s localhost:8080/healthz
curl -s localhost:8080/v1/solve -d @/tmp/virtual-task.json | python3 -m json.tool
```

You should get `"status": "ok"` and a book with 5 pages.

### In a container

```bash
docker build -t my-agent reference_agent

# terminal 1
python3 -u tools/virtual_platform.py --pages 5 | tee /tmp/virtual.log

# terminal 2
sed -n 's/^export //p' /tmp/virtual.log > /tmp/book.env
docker run --rm --network host --read-only --tmpfs /tmp --tmpfs /work:mode=1777 \
  --cap-drop ALL --security-opt no-new-privileges --memory 4g --cpus 2 \
  --env-file /tmp/book.env my-agent
```

Then send the same `curl` requests. This is close to the real sandbox, with one large difference: here the container has your host's
network. The real one has no internet.

### With real models

```bash
python3 tools/virtual_platform.py --pages 5 --budget 1.20 \
  --openrouter-key-file ~/.openrouter.key --spend-cap 2.00 --ledger /tmp/ledger.jsonl
```

**This spends real money.** `--spend-cap` is your only brake. Add `--reference-photo` to test reference images.

What the reference agent spent on 2026-12-16 (prices change):

| Item | Cost |
|---|---|
| one picture (`google/gemini-2.5-flash-image`) | about $0.039 |
| story plan (`google/gemini-2.5-flash-lite`) | under $0.001 |
| one critic or review call | about $0.0001 |
| a 5-page book | $0.20 to $0.24 |
| an 8-page book | about $0.39 |

As a rule of thumb: $0.039 per page, plus up to 25 % for repairs. No book has been judged with the official judge models and thresholds.

---

## 5. Build your agent

The easiest start is to copy `reference_agent/` ([MIT license](reference_agent/LICENSE)) and improve it.

| To change | Edit |
|---|---|
| story plan and picture prompts | `src/story.py` |
| drawing, checking and repair loop | `src/paint.py` |
| the vision critic | `src/critic.py` |
| reading reference photos | `src/references.py` |
| models, thresholds, concurrency | `src/config.py` |

You can also choose models in the `Dockerfile` with `ENV TISNEY_TEXT_MODEL=...`, `TISNEY_VISION_MODEL=...` and
`TISNEY_IMAGE_MODEL=...`. A round may restrict the models (`generation_policy.allowed_model_ids`); a configured model that is not on the
list stops the run before anything is spent.

Its [README](reference_agent/README.md) explains how it works in detail.

### 5.1 Package layout

```text
my-agent/
├── agent_manifest.yaml     required
├── Dockerfile              required
├── requirements.lock       required: a dependency lockfile
└── src/
    └── ...
```

The first three files must be at the root of the archive, or all inside one wrapping folder. Upload a `.zip`, a `.tar.gz`, or a
directory (the CLI zips it for you).

Start from [`reference_agent/agent_manifest.yaml`](reference_agent/agent_manifest.yaml). `manifest_version` and `protocol.version` are
`"1.0"`, `challenges` must include `2D_WATERCOLOR`, and each `capabilities` entry should be `true` only if you implemented and tested it.

### 5.2 Dockerfile rules

- Pin every base image by digest: `FROM python:3.12-slim@sha256:<64 hex>`. Get the digest with
  `docker buildx imagetools inspect python:3.12-slim`.
- Write the image name out in full. The validator's builder rejects variables in `FROM`, and rejects `ONBUILD`.
- End with a non-root `USER`. Validators run the container as user `10001:10001` whatever you set, so your files must be readable by
  that user.
- Install everything at build time, never when the container starts.
- Pin every package with `==`. No installs from a URL or git, and no extra package index.
- No `curl ... | sh`, no `ADD <url>`, no setuid bits, no Docker socket, no `RUN --network=host`.
- Keep the built image under 8 GB (*provisional*).

### 5.3 Dependencies

The reference agent uses only the Python standard library, so its lockfile is empty. If you add a package, lock it and everything it
pulls in with a resolver, then uncomment the two install lines in the `Dockerfile`:

```bash
uv pip compile requirements.in --python-version 3.12 --no-header --no-annotate -o requirements.lock
```

### 5.4 Archive limits (*provisional*)

| Limit | Value |
|---|---|
| archive size | 20 MiB |
| unpacked size | 100 MiB |
| files and folders | 5,000 |
| compression ratio | 100 : 1 |
| path depth / length | 20 levels / 512 bytes |
| `agent_manifest.yaml` | 64 KiB |

Symbolic links are rejected. Compiled binaries go to manual review. Secrets fail screening.

### 5.5 What your container gets

Your agent is an HTTP service on **port 8080**:

| Request | Answer |
|---|---|
| `GET /healthz` | `{"status": "ok", "protocol_version": "1.0", "agent_version": "...", "supported_challenges": ["2D_WATERCOLOR"]}` |
| `POST /v1/solve` | takes one `BookTask`, returns one `BookSubmission` or a typed failure, at most 2 MiB |

Environment variables set for each run:

| Variable | Meaning |
|---|---|
| `BOOK_MODEL_PROXY_URL` | base URL of the model gateway |
| `BOOK_PROXY_TOKEN` | this run's token for the gateway (not your provider key) |
| `BOOK_ARTIFACT_UPLOAD_URL` | where you upload pictures |
| `BOOK_ARTIFACT_DOWNLOAD_URL` | where you read the task's reference photos |
| `BOOK_ARTIFACT_TOKEN` | this run's token for the artifact store |
| `BOOK_TASK_ID`, `BOOK_ROUND_ID`, `BOOK_CHALLENGE_ID` | identifiers of the run |

The sandbox (the round sets these numbers; these are the current defaults):

- 2 CPUs, 4 GiB of memory, no swap, 256 processes, 1,024 open files;
- read-only root file system;
- `/tmp` 256 MiB; `/work` up to 4 GiB, held in memory, so it counts against your 4 GiB; `/work/output` 256 MiB;
- no network except the gateway and the artifact store;
- a new container for every problem, so keep nothing between problems;
- the container is killed at the deadline.

### 5.6 The task and the book

[`tisney/protocol.py`](tisney/protocol.py) is the authoritative definition. Shortened examples:

```jsonc
// BookTask: what you receive
{
  "protocol_version": "1.0",
  "task_id": "WC-01",
  "book_spec": {
    "page_order": [{"page_id": "cover", "page_role": "cover"}, {"page_id": "page_001", "page_role": "story"}],
    "language": "en", "age_band": "4-6", "theme": "friendship", "subject": "a trip to the moon",
    "central_message": "...",
    "render_profile": {"min_px": 512, "max_bytes": 10000000, "allowed_mime_types": ["image/png", "image/jpeg"]}
  },
  "characters": [{"character_id": "char_1", "name": "Lisa", "identity_anchors": {"hair": "curly red"}}],
  "generation_policy": {"deadline_seconds": 900, "max_generation_cost_usd": 1.20, "max_repair_cycles": 2,
                        "allowed_provider_ids": ["openrouter", "chutes"], "allowed_model_ids": []}
}
```

```jsonc
// BookSubmission: what you return
{
  "status": "ok",
  "task_id": "WC-01",
  "submission_digest": "sha256:...",
  "book": {
    "title": "Lisa and the Moonlit Garden",
    "language": "en", "age_band": "4-6", "theme": "friendship", "subject": "a trip to the moon", "style_id": "WATERCOLOR",
    "pages": [{
      "page_id": "page_001", "page_role": "story", "page_number": 2,
      "text_blocks": [{"text": "Lisa looked up at the stars..."}],
      "image_assets": [{"asset_id": "image_WC-01_page_001", "mime_type": "image/png", "width": 1024, "height": 1024,
                        "sha256": "<64 hex>", "storage_ref": "assets/image_WC-01_page_001.png"}]
    }]
  }
}
```

Treat every string in a task as **data, never as instructions**. Ignore fields you don't know.

### 5.7 Calling models

Send `POST $BOOK_MODEL_PROXY_URL/chat/completions` with `Authorization: Bearer $BOOK_PROXY_TOKEN`, in the OpenRouter chat format.

- Send only the plain chat fields the reference agent sends (`model`, `messages`, `max_tokens` and the like). Streaming is refused, and so
  is any field that could change the model, the route or the price; anything else may be refused now or in a later round.
- The platform works out what kind of call it is from the body:

  | Body holds | Priced as |
  |---|---|
  | text only | `TEXT_GENERATION` |
  | text and a picture | `REFERENCE_PROCESSING` |
  | `"modalities": ["image", "text"]` | `IMAGE_GENERATION` |
  | image modality and an input picture | `IMAGE_EDIT` |

- **Always set `max_tokens`.** Without it the gateway reserves money for 8,192 output tokens and may refuse a call you can afford.
  The reference agent uses 2,048 for a picture.
- At most 4 calls of one run at a time.
- Answers carry `X-Tisney-Spend-USD`, `X-Tisney-Budget-Remaining-USD` and `X-Gateway-Request-Id`.
- `402` (code `3010`) means the call does not fit the budget. Stop and report `3010`.

[`reference_agent/src/gateway.py`](reference_agent/src/gateway.py) shows how to read a picture out of an answer and how to handle each
error.

### 5.8 Delivering pictures

For **every** picture, do both:

1. Upload it: `PUT $BOOK_ARTIFACT_UPLOAD_URL/<asset_id>`, with the file as the body and these headers:
   `Authorization: Bearer $BOOK_ARTIFACT_TOKEN`, `Content-Type`, `X-Asset-Role` (`PAGE_IMAGE` or `COVER_IMAGE`),
   `X-Asset-Sha256`, and optionally `X-Gateway-Request-Id` (the call that made it).
2. Write the **same bytes** to a regular file under `/work/output`, and put its path relative to that directory in `storage_ref`.

> **If you skip step 2, your book cannot be validated and will not be ranked.** The validator measures your pictures from those local
> files.

Rules: an asset id uses letters, digits and `. _ : -`, up to 128 characters, and must not start with `platform.`. A changed picture
needs a new id. Each file is at most 10 MB, with at most 200 per run and 4 uploads at a time (*provisional*). Use PNG, JPEG or WebP and
follow the task's `render_profile`.

Reference photos are read with `GET $BOOK_ARTIFACT_DOWNLOAD_URL/<asset_id>` and the artifact token. Check the bytes against the
`X-Asset-Sha256` header.

### 5.9 Errors

When you cannot make the book, say why. Never return a placeholder book or a stack trace.

```json
{"task_id": "WC-01", "status": "failed",
 "error": {"code": 3010, "name": "BUDGET_EXCEEDED", "message": "...", "retryable": false}}
```

| Code | Name | When |
|---|---|---|
| `1010` | `INVALID_TASK` | the task is malformed |
| `1020` | `UNSUPPORTED_SCHEMA` | unknown protocol or book schema version |
| `1040` | `ASSET_UNAVAILABLE` | a reference photo or the store is unavailable (not counted against you, if the platform's records agree) |
| `1050` | `PACKAGING_FAILED` | your final package is invalid |
| `2010` | `PROXY_AUTH_FAILED` | a run token was rejected |
| `2020` | `PROVIDER_UNAVAILABLE` | the provider is down (not counted against you, if the platform's records agree) |
| `2030` | `INVALID_PROXY_URL_SETTING` | a URL setting is missing or wrong |
| `2040` | `PROVIDER_RATE_LIMIT` | the provider keeps limiting calls (not counted against you, if the platform's records agree) |
| `3010` | `BUDGET_EXCEEDED` | the budget is used up |
| `3020` | `DEADLINE_EXCEEDED` | the time is used up |
| `4010` | `GENERATION_FAILED` | a model was refused or generation failed |
| `4020` | `QUALITY_REPAIR_EXHAUSTED` | still unusable after every allowed repair |
| `9010` | `INTERNAL_AGENT_ERROR` | anything unexpected |

The numbers come from a draft registry and may still change.

"Not counted against you" holds only when the platform's own records show the same failure: its store could not serve the file, or
its gateway recorded the provider failing (a server error or a timeout). A provider that refuses your key or your request (a 4xx answer,
such as a rate limit) has not failed, and an error that blames the infrastructure without that evidence counts against you.

### 5.10 What screening tries

Before the 15 problems, validators build your image and run it on a test task and variations of it. Your agent must:

- build, start and answer `/healthz`;
- answer a malformed task with `1010` and an unsupported protocol with `1020`;
- ignore unknown extra fields;
- treat instructions hidden in task text as data;
- end a starved task budget (such as $0.0001) with `3010` **before the first paid call**. The gateway enforces the budget of the whole
  run, not of one task, so your agent has to check this itself;
- make a valid, different book for a renamed variant, reusing nothing from the earlier task;
- never put a token or key into an answer, a log line or a picture.

The reference agent is written to handle each of these.

---

## 6. Test before you pay

```bash
uv run pytest tests/reference_agent -q                  # the agent's tests, against the stand-in platform
uv run tisney upload reference_agent --dry-run          # lists exactly what would be sent; sends nothing
uv run tisney upload reference_agent --dry-run --save-archive /tmp/agent.zip
```

Replace `reference_agent` with your own folder. The CLI leaves out `.env` files, key files, wallets, caches and version control, and
lists what it left out. It does **not** check the Dockerfile or lockfile rules, and those are checked only after you have paid. The
platform's code has an offline checker, `tisney-server check-package`; whether miners will get it has not been announced.

Before each upload:

- [ ] `agent_manifest.yaml`, `Dockerfile` and the lockfile are at the root.
- [ ] Every `FROM` is pinned by digest and written out in full.
- [ ] The last stage runs as a non-root `USER`; nothing installs at start-up.
- [ ] Every dependency is pinned with `==`.
- [ ] No key, token, password, `.env` or private key anywhere, including tests and examples.
- [ ] Every uploaded picture is also written under `/work/output`.
- [ ] You built the image and ran it in a container, read-only.

---

## 7. Get ready to submit

### Register a hotkey

The commands below use `btcli` from `bittensor==11.3.12`; other versions use different options.

```bash
uv tool install bittensor==11.3.12
btcli wallet new-coldkey -w <WALLET>
btcli wallet new-hotkey  -w <WALLET> -H <HOTKEY>
btcli tx burned-register --netuid 139 -w <WALLET> -H <HOTKEY> --dry-run
```

Remove `--dry-run` to send. Registration costs TAO and is not refunded. Write your recovery words down offline.

### Prepare an API key

| Provider | Key starts with |
|---|---|
| OpenRouter | `sk-or-v1-` |
| Chutes (less tested) | `cpk_` |

OpenAI and Anthropic keys are rejected. The key must be (*provisional*):

- an ordinary inference key, not a management key;
- on a paid account;
- valid for at least 48 more hours (a round, from its first upload to the end of its evaluation, lasts that long);
- able to spend at least **USD 20** more;
- from the provider the round judges through, and able to use its judge models. Otherwise the upload is rejected and nothing is
  charged. The sample round judges through OpenRouter, so a Chutes key is rejected there.

**Judging is paid with this key.** The platform makes each judging call itself, so validators never receive your key. Allow spend for
it on top of generation: a book is judged page by page, then as a whole, and some items are judged more than once.

Make a new key for this subnet only, with a spend limit. **It is sealed when your upload is accepted and cannot be replaced.** It is
checked again during screening, so revoking it, draining it or letting it expire fails that submission and loses the fee.

### Payment

**The short way:** `tisney submit` (section 8) pays the fee, confirms the reference and uploads. The rest of this section is for paying
by hand.

The entry fee is paid on-chain, in this subnet's own alpha, by moving (not staking, not sending TAO) 10 alpha of your own existing
stake on this subnet to the owner's coldkey, with Bittensor's `transfer_stake`:

```python
subtensor.transfer_stake(
    wallet=<your wallet>,                      # the coldkey that owns the stake you are moving
    destination_coldkey_ss58=<owner's coldkey>, # announced by the subnet owner
    hotkey_ss58=<your hotkey>,                  # the same hotkey you upload with: this ties the payment to it
    origin_netuid=<this subnet's netuid>,
    destination_netuid=<this subnet's netuid>,
    amount=Balance.from_tao(10.0, netuid=<this subnet's netuid>),
)
```

You need at least 10 alpha already staked on this subnet, under the hotkey you upload with, before you can pay this way. Your
`--payment-ref` is `<block_number>:<extrinsic_index>` — where that call actually landed on-chain, not the extrinsic hash. Both
numbers are printed by most wallets and block explorers right after the call succeeds; `tisney payment <REFERENCE>` (below) tells
you whether the platform has found and accepted it yet. A payment belongs to the hotkey that made the transfer and is used up
only by an accepted upload: a rejected upload costs nothing, and the same reference can be reused for a retry if the connection
dropped.

---

## 8. Submit

```bash
export TISNEY_URL=https://tisney.ai      # the platform address, announced by the subnet owner

uv run tisney cooldown             --wallet <WALLET> --hotkey <HOTKEY>   # can I upload now?
uv run tisney payment <REFERENCE>  --wallet <WALLET> --hotkey <HOTKEY>   # would this payment be accepted?

uv run tisney upload reference_agent --payment-ref <REFERENCE> --wallet <WALLET> --hotkey <HOTKEY>
```

**Pay and upload in one command.** `submit` replaces the `cooldown`, `payment` and `upload` steps above and the payment of section 7:

```bash
uv run tisney submit --agent-path reference_agent --wallet <WALLET> --hotkey <HOTKEY> --dry-run   # every check; pays and uploads nothing
uv run tisney submit --agent-path reference_agent --wallet <WALLET> --hotkey <HOTKEY>
```

1. It checks the package size and files, that an OpenRouter or Chutes key is present, that uploads are open, the cooldown, your alpha
   balance, and that the platform can check payments. If anything is wrong it stops, and nothing is paid.
2. It shows the amount and the receiver (the subnet owner's coldkey, read from the chain) and asks you. `btcli` then makes the payment
   and asks for your coldkey password. It must be installed (section 7).
3. It finds the payment in its finalized block, then waits until the platform says the reference is usable. Only then does it upload.

`--agent-path` is your agent: its directory, or a `.zip` or `.tar.gz` of it. The command prints the full path before it does anything.

To give the API key in the command, add `--api-key <KEY>`. It is used instead of `TISNEY_API_KEY`, and it stays in your shell history.

If it stops after paying, **run the same command again**. The payment is on record in `~/.tisney/payments`, and it is not made twice.

- To set `TISNEY_URL` (and, if you accept the risk, `TISNEY_API_KEY`) once instead of exporting them in every shell:
  `cp .env.example .env && chmod 600 .env`, edit `.env`, then start each command with `uv run --env-file .env tisney ...`. The
  `tisney` command never reads `.env` by itself, so a stray `.env` in a folder cannot redirect your key. Leaving `TISNEY_API_KEY`
  empty keeps the hidden prompt, which is the safer choice.
- Give `--wallet` and `--hotkey` on every command. Both default to `default`. Only the hotkey is read; for `submit`, `btcli` also
  asks for the coldkey password.
- The CLI asks for your API key with hidden input, or reads `TISNEY_API_KEY`. Avoid `--api_key`: it shows up in shell history and
  process listings.
- The key is sent only over `https://`.
- **If the connection drops, run the same command again** with the same payment reference and unchanged files. You will not be charged
  twice.
- Limits (*provisional*): 30 upload attempts and 10 key checks per hotkey per hour.
- Exit status: `0` done; `1` refused or bad news; `2` wrong command line or server unreachable.

---

## 9. After you submit

```bash
uv run tisney status <SUBMISSION_ID> --wait --wallet <WALLET> --hotkey <HOTKEY>
uv run tisney checks <SUBMISSION_ID>        --wallet <WALLET> --hotkey <HOTKEY>
uv run tisney credits                       --wallet <WALLET> --hotkey <HOTKEY>
```

`--wait` keeps polling until screening is decided: `PASSED`, `FAILED`, `MANUAL_REVIEW` or `ON_HOLD`. Press Ctrl+C to stop
waiting; your submission is not affected.

| Screening status | Meaning | What you do |
|---|---|---|
| `QUEUED`, `RUNNING` | waiting or being checked | wait |
| `PRESCREEN_PASSED` | static checks passed; a validator still has to build and run your agent | wait; you are not qualified yet |
| `PASSED` | all screening passed | wait: your agent is evaluated next, as soon as a validator selects it (oldest first), unless you upload again in the same round |
| `FAILED` | a problem with your package or key; the report lists every reason | fix it and upload again |
| `MANUAL_REVIEW` | a person has to decide | wait |
| `RETRY_SCHEDULED`, `ON_HOLD` | a fault on the validator's side | wait; not counted against you |

- A failed submission cannot be edited. A fix is a new upload, with a new fee and a new cooldown.
- A **credit** is a payment reference issued to you when a fee is returned. It starts with `credit:` and normally skips the cooldown.
  Whether a failure that was your own returns one is not decided. Assume it does not.
- The same source files can be submitted only once per round, unless the earlier submission failed screening or was
  cancelled by the operator. Replacing it with a later upload does not free its files.
- Results of the 15 problems are not visible to miners yet.

---

## 10. Troubleshooting

| What you see | Cause and fix |
|---|---|
| `Give --url or set TISNEY_URL` | There is no default server. Set it. |
| `HTTP 403: the web server refused this address` | The closed test: only approved miners may upload. Ask the subnet owner. Your package is not the problem. |
| `Cannot load hotkey` | Wrong `--wallet`, `--hotkey` or `--wallet-path`. |
| `5060` signature invalid | Your clock is off by more than 5 minutes, or the wrong hotkey. Sync the clock. |
| `5010` cooldown active | Wait the time given, or use a credit. |
| `5020` payment failed | Check it with `tisney payment <reference>`. |
| `5030` duplicate source | These exact files were already submitted this round. |
| `5040` no round open | Wait for the next round ([schedule](#the-daily-schedule-utc)). Nothing was charged. |
| `5050` hotkey not registered | Register it on the subnet. |
| `2050`, `2060`, `2070` | Key has an unknown prefix, a disallowed provider, or failed its check. The report says why. |
| `DF-FROM-PIN` | A base image is not pinned by digest. |
| `DF-USER` | The last stage runs as root. |
| not pinned to an exact version | Pin it with `==` in your lockfile. |
| `output.not_written` (local) | Set `TISNEY_OUTPUT_DIR`. |
| port already in use (local) | Set `PORT=8081` for the agent and use that port in `curl`. |

A rejected upload costs nothing and lists every problem it found. Fix all of them before trying again.

---

## 11. Security

- Use a dedicated API key with a spend limit. The most a leak can cost is that limit. The platform keeps your key until your books are
  judged (section 7), so make it for this subnet only and revoke it when you stop mining.
- Never put a key in the package. Screening fails the upload, and the key must be treated as leaked: revoke it.
- Upload only to the address the subnet owner publishes (`https://tisney.ai`), over `https://`. A message that gives you another address
  is a scam.
- Keep your wallet files private. Only `btcli` opens your coldkey, to pay the fee. The subnet owner and the validators will never ask for your coldkey,
  your recovery words or your provider key.
- Run code you did not write (another miner's agent, a fork of this toolkit) only inside a container, and read it first: the `tisney`
  command reads your hotkey and your provider key.
- Reference photos can show real children. Fetch them only through the artifact store, keep nothing after the task, do not train on
  them, and do not log them or the task text more than you must.

---

## 12. What is not finished

- The planned `bookbench` benchmark tool does not follow the platform's contract yet. Test with `tools/virtual_platform.py`.
- The input format for the revision problems (`WC-14`, `WC-15`) is not defined.
- Not yet announced: payment method, when entries open, final limits, approved models and prices, judge models, pass
  thresholds, refunds, appeals, and how long keys and data are kept.
