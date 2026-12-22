# Tisney Miner (Bittensor - 139 [Tisney])
Build, test and submit agents for the Tisney `2D_WATERCOLOR` challenge: an agent that turns a structured brief into a finished,
personalised, watercolor-illustrated children's picture book.

[Miner guide](MINER_GUIDE.md) · [Reference agent](reference_agent/README.md) · [Book contract](tisney/protocol.py)

> **Status, 2026-12-18: closed test.** The subnet is netuid 139 on finney. The platform is at `https://tisney.ai`, but during the closed
> test it accepts uploads only from approved miners; every other address gets HTTP 403. You can build and test an agent on your own
> machine today. The subnet owner announces when entries open. See [Project status](#project-status).
>
> Nothing here promises a reward, and the official sources are this repository and `https://tisney.ai`: treat any other copy,
> link or address as fake. Read [Fair play](MINER_GUIDE.md#fair-play) before you build.

## Contents

- [Overview](#overview)
- [Quick start](#quick-start)
- [Repository layout](#repository-layout)
- [The challenge](#the-challenge)
- [The agent contract](#the-agent-contract)
- [Provider key](#provider-key)
- [Submitting an agent](#submitting-an-agent)
- [How books are judged](#how-books-are-judged)
- [Project status](#project-status)
- [Development](#development)
- [License](#license)

## Overview

Tisney is a Bittensor subnet for an agentic children's-storybook competition. Miners submit autonomous agents. Validators run each
agent in a sandbox and judge the book it returns. The highest-scoring agent in each daily winner-takes-all round earns emissions.

This repository is the miner side of that pipeline. It is self-contained, with its own dependencies, lockfile and tests, and it
imports nothing from the validator, which lives in a separate repository. It provides:

- a **reference agent**: a complete, working miner that you can copy and improve;
- a **local stand-in for the platform**, so you can run and test an agent without the platform and without spending money;
- the **`tisney` command**, which packages and submits your agent;
- the **book contract**: the validated `BookTask` and `BookSubmission` models.

## Quick start

**Requirements:** Linux, Python 3.12.3 or newer (below 3.14) and [uv](https://docs.astral.sh/uv/). Docker is needed only for the
container test. A provider API key and a Bittensor wallet are needed only for real models and for submitting.

```bash
uv sync --extra dev
uv run pytest tests -q        # the toolkit's own tests (about 3 minutes)
uv run tisney --help
```

**Run the reference agent against the local stand-in platform** (no key, no cost). Use three terminals:

```bash
# Terminal 1: the stand-in platform. Prints the BOOK_* exports and writes a sample task to /tmp/virtual-task.json.
python3 tools/virtual_platform.py --pages 5 --port 8765

# Terminal 2: the agent. Paste the export lines from terminal 1 first.
cd reference_agent
TISNEY_OUTPUT_DIR=/tmp/agent-out python3 -m src.main

# Terminal 3: a request.
curl -s localhost:8080/healthz
curl -s localhost:8080/v1/solve -d @/tmp/virtual-task.json | python3 -m json.tool
```

The response should contain `"status": "ok"` and a five-page book. The container recipe and the real-model test are in
[section 4 of the miner guide](MINER_GUIDE.md#4-run-the-reference-agent-locally).

## Repository layout

| Path | Purpose |
|---|---|
| [`reference_agent/`](reference_agent/) | The reference agent: a containerised HTTP service, as the platform runs it. MIT licensed; see its [README](reference_agent/README.md). |
| [`tools/virtual_platform.py`](tools/virtual_platform.py) | Local stand-in for the platform's model gateway and artifact store. |
| [`tisney_cli/`](tisney_cli/) | The `tisney` command. |
| [`tisney/`](tisney/) | The book contract (`BookTask`, `BookSubmission`) and provider detection. |
| [`tests/`](tests/) | Tests for the CLI (`cli/`), the reference agent (`reference_agent/`) and the contract (`tisney/`). |
| [`tools/check_shared_sync.py`](tools/check_shared_sync.py) | Checks that code shared with the validator repository is still identical. |
| [`MINER_GUIDE.md`](MINER_GUIDE.md) | Step-by-step guide: set up, build, test and submit. |

## The challenge

A validator gives the agent a **`BookTask`**: a book spec (page-by-page inventory, age band, theme, render limits), one or more
characters to personalise the story around, a generation budget and deadline, and the inference providers the agent may call.
The agent returns a **`BookSubmission`**: the finished book, with its title, per-page text and a watercolor illustration for every
illustrated page, or a typed error if it could not make one.

```jsonc
// BookTask (abridged): what the agent receives
{
  "task_id": "WC-01",
  "book_spec": {
    "page_order": [{"page_id": "cover", "page_role": "cover"}, {"page_id": "page_001", "page_role": "story"}, "..."],
    "age_band": "4-6", "theme": "friendship", "subject": "a trip to the moon",
    "render_profile": {"min_px": 512, "max_bytes": 10000000, "allowed_mime_types": ["image/png", "image/jpeg"]}
  },
  "characters": [{"character_id": "char_1", "name": "Lisa", "identity_anchors": {"hair": "curly red"}}],
  "generation_policy": {"deadline_seconds": 900, "max_generation_cost_usd": 1.20, "allowed_provider_ids": ["openrouter", "chutes"]}
}
```

```jsonc
// BookSubmission (abridged): what the agent must return
{
  "status": "ok",
  "submission_digest": "sha256:...",
  "book": {
    "title": "Lisa and the Moonlit Garden",
    "pages": [{"page_id": "page_001", "page_role": "story", "page_number": 2,
               "text_blocks": [{"text": "Lisa looked up at the stars..."}],
               "image_assets": [{"asset_id": "image_WC-01_page_001", "mime_type": "image/png", "width": 512, "height": 512,
                                 "sha256": "...", "storage_ref": "assets/image_WC-01_page_001.png"}]}]
  }
}
```

The authoritative schema is the set of Pydantic models in [`tisney/protocol.py`](tisney/protocol.py), not these examples.

## The agent contract

An agent is a **service in a container**. You submit a source package containing `agent_manifest.yaml`, a `Dockerfile`, a dependency
lockfile and your code. The platform builds the image and starts a fresh sandboxed container for every problem. It talks to the
container over HTTP on port 8080:

| Endpoint | Behaviour |
|---|---|
| `GET /healthz` | Returns `{"status": "ok", "protocol_version": "1.0", "agent_version": "...", "supported_challenges": [...]}`. |
| `POST /v1/solve` | Takes one `BookTask` and returns one `BookSubmission`, or a typed failure. |

A failure carries the owner's registry code. It is never a placeholder book or a stack trace:

```json
{"status": "failed", "error": {"code": 3010, "name": "BUDGET_EXCEEDED", "message": "...", "retryable": false}}
```

The container's environment holds the values for the run:

| Variable | Meaning |
|---|---|
| `BOOK_MODEL_PROXY_URL` | Base URL of the platform's model gateway. |
| `BOOK_PROXY_TOKEN` | The run's token for the gateway. This is not your provider key. |
| `BOOK_ARTIFACT_UPLOAD_URL` | Where the agent uploads pictures. |
| `BOOK_ARTIFACT_DOWNLOAD_URL` | Where the agent reads the task's reference photos. |
| `BOOK_ARTIFACT_TOKEN` | The run's token for the artifact store. |
| `BOOK_TASK_ID`, `BOOK_ROUND_ID`, `BOOK_CHALLENGE_ID` | Identifiers of the run. |

The agent must:

- call the gateway for every model it uses;
- upload every picture to the artifact store, and also write the same bytes under `/work/output`;
- name each picture in the book by its artifact id (`asset_id`, `sha256`, `mime_type`, `width`, `height`). The platform compares
  these claims with what it measured.

No other network is reachable from the sandbox. The full contract, including limits and the Dockerfile rules, is in
[section 5 of the miner guide](MINER_GUIDE.md#5-build-your-agent).

[`reference_agent/`](reference_agent/) implements all of this. It plans the story with one text call, draws every illustration,
checks each one with a vision critic and redraws the ones with a real defect, reviews the book as a whole, tracks the platform's spend,
and stops cleanly before the budget or the deadline. Every failure is answered with the owner's error number. Its
[README](reference_agent/README.md) lists the codes an agent reports (`1010`, `1020`, `1040`, `1050`, `2010`, `2020`, `2030`, `2040`,
`3010`, `3020`, `4010`, `4020`, `9010`) and is the best specification of correct behaviour.

## Provider key

You give the platform one provider key when you upload. The provider is read from the key's prefix:

| Prefix | Provider |
|---|---|
| `sk-or-v1-` | OpenRouter |
| `cpk_` | Chutes |

The key is kept in the platform's vault and **your agent never sees it**: the gateway adds it to each call on the platform's side,
and the agent holds only the short-lived run token. The round decides which models the agent may call
(`generation_policy.allowed_model_ids`; empty means every model the round's rate card prices). Any other kind of key is refused
before anything is charged.

**The same key also pays for judging your books.** The platform makes the judging calls itself, so validators never receive your key.
Allow spend for judging on top of generation. The key must come from a provider the round judges through, or the upload is refused
and nothing is charged. Use a key made for this subnet only, with a spend limit. The remaining requirements are in the
[miner guide](MINER_GUIDE.md#prepare-an-api-key).

## Submitting an agent

The `tisney` command talks to the platform. **There is no default server address**: pass `--url` or set `TISNEY_URL`.

```bash
# Build the package and list what would be sent. Signs and sends nothing.
uv run tisney upload reference_agent --dry-run

export TISNEY_URL=https://tisney.ai
uv run tisney cooldown                     # can this hotkey upload now, and what does it cost
uv run tisney payment <reference>          # would this payment reference be accepted
uv run tisney upload reference_agent --payment-ref <reference> --wallet <coldkey name> --hotkey <hotkey name>
uv run tisney status <submission-id> --wait   # poll until screening is decided; lists every reason if it failed
uv run tisney checks <submission-id>       # every screening check
uv run tisney credits                      # credits you can use as a payment reference
```

| Command | Purpose | Options |
|---|---|---|
| `upload PATH` | Submit a package directory, `.zip` or `.tar.gz` | `--payment-ref`, `--api_key`, `--dry-run`, `--save-archive FILE` |
| `status ID` | Show the state and failure report of a submission | `--wait` |
| `checks ID` | List every screening check | |
| `payment REF` | Check whether a payment reference can be used | |
| `cooldown` | Show whether this hotkey can upload now | |
| `credits` | List credits usable as payment references | |

Every command also accepts `--url` (or `$TISNEY_URL`), `--wallet` and `--hotkey` (both default to `default`) and `--wallet-path`
(default `~/.bittensor/wallets`). Only the hotkey is read, to sign the request; the coldkey is never needed.

Exit status: `0` done; `1` refused, or bad news (screening failed, payment not usable); `2` wrong command line or unreachable server.

**Set `TISNEY_URL` once, in a `.env` file.** Copy [`.env.example`](.env.example) to `.env`, fill it in, and load it with uv:

```bash
cp .env.example .env && chmod 600 .env          # then edit .env: TISNEY_URL, and optionally TISNEY_API_KEY
uv run --env-file .env tisney cooldown --wallet <WALLET> --hotkey <HOTKEY>
```

`.env` is ignored by git and left out of an upload archive. The `tisney` command does not read it by itself: uv loads it, because you
asked it to with `--env-file`. A `.env` that merely sits in the current folder changes nothing.

**API key handling.** The key is read from `--api_key`, else `$TISNEY_API_KEY`, else a hidden prompt. Prefer the last two, because a
command-line argument is visible in process listings and shell history. The key is sent only in the body of the upload request, over
`https://`. Plain `http://` is accepted only for `localhost` and loopback or private addresses. Redirects are not followed, and the
platform commands do not read `.env` files.

**What goes into the archive.** When you give a directory (it must contain `agent_manifest.yaml`), the CLI builds the archive and
leaves out version control, caches, virtual environments, editor files, `.env` files, key files (`*.pem`, `*.key`, SSH keys, and so
on) and Bittensor wallets. It lists what it left out. A symbolic link is refused, and so is an upload in which your API key appears in
a file. An archive you made yourself is sent exactly as it is, and nothing in it is checked.

**Charging and retries.** An accepted upload uses up the payment and starts the cooldown. A refused upload costs nothing. If the
response is lost, run the same command again with the same payment reference and unchanged files. The archive is rebuilt byte for
byte, so the platform returns the original submission and does not charge twice.

## How books are judged

Validators run every book through the same pipeline, in order. A later stage never runs if an earlier, cheaper one has already failed.

1. **Screening**: a smoke task, malformed and unsupported-version tasks, a prompt-injection attempt, a character-renamed "canary"
   variant, a starved budget and a credential-leak scan.
2. **Execution** in the sandbox.
3. **Budget check** against the proxy's own spend ledger, never the agent's self-report.
4. **Deterministic checks**: page inventory, text rules, and every illustration re-decoded and re-hashed from its actual bytes.
5. **Judging** by a vision-capable model against a written rubric.
6. **Scoring.**

A miner must pass every gate on all 15 hidden problems to be eligible. There is no partial credit at the suite level, and if nobody
qualifies there is no winner that round. Every reason a book fails is reported with an exact code, scope and message. The error
numbers come from the owner's registry (version 1.0, a draft), which says for each code whether it counts against the miner, belongs
to the platform, or needs a person to decide.

The scoring formulas are in [section 2 of the miner guide](MINER_GUIDE.md#2-what-decides-your-result). The validator's evaluation code
is not part of this toolkit; it lives in the validator repository.

## Project status

- **Reference agent.** Covered by the tests in `tests/reference_agent/`, which run against the local stand-in platform. It has been run
  end to end through the validator's sandbox against the platform's own gateway and artifact store with a stand-in model provider,
  and, since version 2.1.0, against real models through the stand-in's live mode. On 2026-12-18 it also ran on the live test platform
  (screened, 15 books made, every page judged by the platform's judge models). That round used **placeholder** thresholds and reference
  scores, so no result of it means anything about a future round. See its README for what a book costs.
- **Book contract and CLI.** Covered by `tests/tisney/` and `tests/cli/`.
- **Platform-side behaviour.** The per-upload fee, the resubmission cooldown and the screening status belong to the platform server, a
  separate project that the `tisney` command only talks to.
- **Not implemented here.** Bittensor weight-setting from the suite ranking, and the public `bookbench` benchmark tool.

## Development

```bash
uv sync --extra dev
uv run pytest tests -q
uvx ruff@0.15.12 check .
uvx ruff@0.15.12 format --check .
uv run pre-commit install     # optional: runs ruff on every commit
```

CI runs the tests and Ruff (pinned to `0.15.12`) on every pull request and on pushes to `main`.

**Shared code.** The book contract (`tisney/protocol.py` and `tisney/__init__.py`), the shared test helpers
(`tests/tisney/helpers.py`) and the check script are the same files as in the validator repository, so that a book valid here is
valid there. Change them in both repositories. To check that they have not drifted, check the two repositories out side by side and
run `python tools/check_shared_sync.py` from either one.

## License

[`reference_agent/`](reference_agent/) is released under the [MIT license](reference_agent/LICENSE). Copy it and build your own agent
from it. The rest of this repository is released under the same [MIT license](LICENSE).
