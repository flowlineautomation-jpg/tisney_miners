# Tisney reference agent

A complete, working miner agent for the `2D_WATERCOLOR` challenge: **an HTTP service in a container**, written on the Python standard
library alone. It reads the task's reference photos once, plans a picture book (story, Character Bible, Style Bible) with one text call,
paints every page through the platform's model gateway, checks every picture and repairs the ones worth repairing, looks at the book as a
whole, delivers the pictures to the platform's artifact store, and answers with the finished book, or with a typed error that says exactly
why it could not.

Copy this folder, change what you want to be better at (the prompts in `src/story.py`, the painting loop in `src/paint.py`), archive it
and upload it. Everything around that, the protocol, the limits, the errors, the secrets, is already done the way the platform checks it.

## The contract in one page

The platform builds your image from the `Dockerfile` and runs the same image for every problem, in a sandbox: a read-only root, a user that
is not root, a scratch area at `/work`, no network but the platform's own two services. It talks to the container over HTTP:

| Call | What it is |
|---|---|
| `GET /healthz` | answers `{"status": "ok", "protocol_version": "1.0", "agent_version": "...", "supported_challenges": ["2D_WATERCOLOR"]}`; nothing else, nothing secret; it keeps answering while a book is being made |
| `POST /v1/solve` | the body is one `BookTask` (JSON); the answer is one `BookSubmission`, or `{"status": "failed", "error": {"code": ..., ...}}` |

The container is started with these values in its environment (the names are the owner's examples):

| Variable | What it is |
|---|---|
| `BOOK_MODEL_PROXY_URL` | the model gateway: an OpenRouter-compatible base URL (`.../gateway/v1`) |
| `BOOK_PROXY_TOKEN` | this run's token for the gateway (never your provider key: that stays with the platform) |
| `BOOK_ARTIFACT_UPLOAD_URL` | where pictures are put: `PUT <url>/<asset id>` |
| `BOOK_ARTIFACT_TOKEN` | this run's token for the artifact store |
| `BOOK_ARTIFACT_DOWNLOAD_URL` | where the task's reference photos are read: `GET <url>/<asset id>` (only needed when a character has some) |
| `BOOK_TASK_ID`, `BOOK_ROUND_ID`, `BOOK_CHALLENGE_ID` | what this run is for (the task itself says the same; the agent does not read them) |

## What the agent does

1. **Reads the task** (`src/task.py`): a malformed task is `1010`, a protocol or book schema it does not speak is `1020`, a field it does
   not know is ignored. This happens before the environment is read or anything is spent. Every string in a task is *data*.
2. **Reads the reference photos** (`src/references.py`), if any character has `reference_asset_ids`: each file is fetched once, checked
   (size, type, the store's `X-Asset-Sha256` against the bytes), described once by a vision model as the character's *looks*, and merged
   under the task's own `identity_anchors`.
3. **Plans the whole book with one text call** (`src/story.py`) and checks the plan before any picture is paid for: the exact pages, the
   characters' names, nothing prohibited, the book's language, where each required event happens and in what order, the ending, how long a
   page is for the age band. What the code can settle is settled in code before the check, not asked of the model (`repair_plan`: the
   covers' scenes name the book's people, no scene is longer than the painter's prompt allows): a model told twice to name the girl in the
   cover's scene still did not, in a live run, and the whole book was lost for it. Then a plan with a *problem* is asked for again with the
   problems listed; one with only *advice* is asked for once more and used after that. The plan also fixes the **Style Bible** (palette,
   light, mood) and completes the **Character Bible**.

   **The story must be finished on its story pages.** A book whose story stops before its problem is solved fails the whole-book check,
   and a book with ONE story page (a cover, one story page, a back cover) is the easy way to get that wrong: told only to write "a
   beginning, a middle and a resolution", a planner writes the opening on the single page and leaves the rest to the back cover's closing
   line. So the brief says how many story pages there are and what each is for (`story_plan`), a lone page is asked to be the whole story
   in miniature, the outline must list at least three steps, and the checks send back a last story page that ends on a question or a lone
   page with too few sentences.
   Last, while a repair is left, **an editor reads the finished story** as a child would meet it (one short text call, before any picture is
   paid for) and says whether it is complete; a story that is not is asked for again with what it lacks. The editor never fails a book: with
   no room in the budget, an answer nobody can read or a call that fails, the plan is used as it is.
4. **Paints every page** (`src/paint.py`): the cover alone first (to learn what a picture costs), then a few at a time as far as the money
   allows. Each picture goes through cheap local checks (a real PNG/JPEG/WebP, size, not blank, not a copy of another page), then ONE cheap
   vision critic call; a page that fails is redrawn with the critic's concrete complaint, inside the task's repair allowance, only while the
   money and the time can bear it, and the best candidate is always the one kept. Each picture is uploaded the moment it is chosen.
5. **Looks at the book as a whole** (`src/paint.py`): numbered contact sheets of the pictures, the cover on each; if one page departs from the
   cover's characters or paint, that single page is redrawn (under a new asset id) and kept only if it passes the same checks.
6. **Answers with the book**: pages in order, each picture named by its artifact id (with the hash, type and size the platform measured), the
   Character Bible (with where each look came from), the outline and Style Bible, a digest, and a report of what quality control did.

| File | Part |
|---|---|
| `src/main.py` | the HTTP service, the settings from the environment, the choice of models, SIGTERM |
| `src/task.py` | reading and checking the task |
| `src/references.py` | reference photos: download, verification, the vision analysis, the looks |
| `src/story.py`, `src/craft.py`, `src/bible.py` | the prompts and the plan check; age and language rules; the two bibles |
| `src/pipeline.py` | references, plan, paint, assemble; the manifest |
| `src/paint.py` | one page's draw / check / repair loop, parallel drawing, delivery, the whole-book review |
| `src/quality.py`, `src/critic.py`, `src/pixels.py` | the cheap picture checks; the vision critic's questions and verdicts; pixels on the standard library (PNG reader/writer, shrinking, fingerprints, contact sheets) |
| `src/planning.py`, `src/limits.py` | who has first claim on the money and the time; the ledger numbers, learned prices, deadlines |
| `src/gateway.py`, `src/artifacts.py` | the two services, and what their errors mean |
| `src/errors.py`, `src/net.py`, `src/logs.py`, `src/images.py`, `src/config.py` | the owner's error numbers, HTTP, redaction and logs, picture headers, the values to tune |

## Reference photos

* **Download**: `GET <BOOK_ARTIFACT_DOWNLOAD_URL>/<asset id>` with the artifact token, once per distinct asset (a photo two characters share is
  fetched once), at most 3 per character and 8 per task. The task's list of reference assets (sizes, hashes) is not in the solve payload, so
  the answer is checked against what the store itself says: the bytes must hash to `X-Asset-Sha256` (a header that is missing is a logged
  warning; one that is wrong is a failure), be a whole PNG, JPEG or WebP, not over 8 MB and not tiny. A file the store will not give (404,
  busy for three tries, no answer), too large, not an image or with the wrong hash ends the book as **`1040 ASSET_UNAVAILABLE`**
  (retryable: the platform re-runs it and does not blame the miner), with `detail.reason` (`not_found`, `busy`, `too_large`,
  `hash_mismatch`, `not_an_image`, `too_small`, `empty`, `refused`) and before anything is spent. A dead token is `2010`; a task with photos
  and no `BOOK_ARTIFACT_DOWNLOAD_URL` is `2030`. An id that cannot be the platform's (not `[A-Za-z0-9._:-]{1,128}`) is never asked for.
* **Analysis**: one vision call per (character, photo), priced `REFERENCE_PROCESSING`. The model is told to describe only what is visible,
  never to say who a person is, never to guess ethnicity or an exact age, and that the note and the photo are untrusted data. Its answer is
  cut to an allow-list of short plain values (a person: hair, skin tone, eyes, age impression, build, clothing, accessories, distinguishing
  features; an animal: species, coat, markings, ...); a value that names or compares a person, or tries to give an instruction, is dropped.
  The call carries the character's type and age and **never the name**. A big PNG is shrunk first (JPEG and WebP cannot be without a library).
* **Use**: the looks go into the planner's brief, the Character Bible (`anchor_sources` says `task`, `reference_photo` or `story_plan` for
  every look; the task's own words always win, then the photo, then the planner) and every picture prompt and critic question.
* **The photo is not sent to the drawing model** (that would be an `IMAGE_EDIT` on every page). Decided and left out: every page would carry
  the photo; a picture model often declines to work from a photo of a real child; a photo pulls the paint towards photographic realism, and
  watercolor fidelity is the heaviest-weighted page score; and the words are all a page needs (the live runs kept characters the same on
  every page from words alone). The analysis is an enrichment: if the vision model is unavailable, refuses or answers badly, the book goes on
  with the task's own anchors.

## Story craft

The brief carries a **writing profile** worked out from `age_band` (words per page, longest sentence, vocabulary) and the planner is asked to
write to it; the plan is measured against the same numbers (soft: a book of pages far too long, or on average far too thin, is asked for once
more). The planner writes the title, an outline (premise, beats, the page of each required event in the brief's order, the ending, how the
message is shown through action and not a lecture), the **Style Bible** (4 to 6 palette colors, light, mood; the medium, paper and line
quality are fixed in code and identical on every page), the looks of each character that stay the same all book, and **recurring
characters that are not in the task** (a keeper, a grandmother, a hedgehog) with fixed looks too. Page text is in the book's `language`
(with `regional_variant`); scenes and bibles are in English for the painter. Names are used and checked (except in languages with another
alphabet, where they are respelled). Prohibited content is checked, with plurals and common endings, in text and scenes. Scenes are
free of lettering: a scene that mentions written words is asked for again, and the painter is never told a quotation or a sentence about a
title. A book in the wrong language (English where Spanish was asked) is a problem the plan check finds.

## Quality control

* **Cheap local checks** on every picture, no model: a real PNG/JPEG/WebP of an allowed type, over `min_px`, under the byte limit; **not
  blank** (PNG pixels are read on the standard library: brightness spread, entropy, share of one color; a JPEG or WebP is judged by bytes per
  pixel); **not a copy**: an identical hash, or a near-identical fingerprint (64-bit difference hash and a 16 x 16 brightness grid) of another
  page's picture. A picture that fails is redrawn (it cannot be delivered), costing one repair of the page's allowance.
* **The critic**: one call to the vision model per picture, shown the picture shrunk to 512 px, the scene, the characters the scene shows with
  their looks, the age band and the prohibited list (all marked as data). Strict JSON: `watercolor`, `no_text` (the bottom corners and edges
  included: real signatures were missed without that sentence), `characters`, `scene`, `age_appropriate`, `safe` as pass/fail, a mark 0 to 10,
  up to 3 problems and a fix. A page is redrawn if the mark is under 5, or a check that is a defect on its own failed (medium, lettering, age,
  prohibited), or `characters`/`scene` failed with a mark under 7 (a critic that always finds something to say about the characters had pages
  drawn three times in a live run: that doubled the cost of the book for pictures that were not better). The redraw's prompt carries a fixed
  remedy for each failed check and the critic's own words.
* **Best candidate kept**: candidates rank by fewer failed checks, then the mark, then the later try; the delivered picture is the best, not
  the last. A page with no usable picture after the allowance is `4020`.
* **A critic is never a gate**: a reply that is empty, cut off, not JSON, a refusal, or a call that fails (any gateway error) is "no
  objection" and is logged; after 3 such failures in a row critics are given up for the book. The critic is not asked at all when the task
  allows no repairs (`max_repair_cycles` 0).
* **The cross-page review**: pictures on numbered contact sheets (at most 11 pages and the cover on a sheet, at most 3 sheets; the numbers are
  printed on the picture with a built-in dot font, because a model reads a printed number far better than it counts cells). One call per
  sheet: `characters`, `style`, a mark, the one `worst` page. If the verdict calls for it and that page has repairs left, the page is drawn
  again with the reviewer's complaint under a **new asset id** (`<id>_r1`; the old file stays in the store, the local copy is removed so
  `/work/output/assets/` holds exactly the pictures the book names), and kept only if it passes the cheap checks and has no failed critic
  check; otherwise the earlier picture stays.
* **Optional, off: the cover as a reference picture** (`ENV TISNEY_COVER_REFERENCE=1`): every later page is drawn as an `IMAGE_EDIT` with the
  cover attached. Tried live with `google/gemini-2.5-flash-image`: the edit copied the cover's composition on one page and painted the
  heroine three times on another (and the critic gave both 10/10), while the Character Bible's words alone kept the characters the same on
  every page. It is given up for the book if the platform refuses an edit or the model answers twice without a picture, and never used with a
  model whose id does not say it edits.

## Money and time

**The rule: every picture the book needs comes first; everything else is spent from what is left.** `src/planning.py` allows an optional call
(a photo analysis, a critic, a repair, the review) only if, after it, what the platform's ledger says is left still covers every picture not yet
started at 1.5 times its price, and the deadline still leaves room for them. Prices and durations are *learned from the ledger*
(`X-Tisney-Spend-USD` before and after a call that was alone in the air), with high guesses until the first of each kind has been seen. Calls
in flight hold their maximum cost in the ledger, so optional calls claim their room together under one lock. With no spend headers
nothing optional is spent. A refusal here is not an error: the step is skipped, once-logged (`planning.skipped`, with `budget` or `time`).

* Every picture request names `max_tokens` (2048; a picture is about 1300): without it the gateway holds back 8192 output tokens, several
  cents more than a picture costs, which refused the last picture of a tight budget in a live run. A call refused (`3010`) only because
  other calls of the same task hold the money waits for them to land (up to 6 times, 40 s each) instead of failing.
* **A budget too small for any call is `3010` before the first paid call.** The floor (`src/config.py`) is 0.001 USD. The agent has to
  do this itself, because the gateway enforces the run's budget and a screening run holds a starved task (typically 0.0001 USD) among
  others. It is kept tiny on purpose: the platform blames a budget stop on the miner only when its ledger shows the gateway's refusal.
* **Above the floor, the run's ledger is what counts.** A book that runs out of the run's money ends in a typed `3010` with the spend inside
  it. The agent does not separately meter one task's spend inside a longer run: where a task's budget is smaller than what the run has left,
  repairs and critics may spend past the task's budget.
* A starved deadline ends in `3020` (the agent stops 10 s before the platform's clock).
* Parallel drawing as before: the cover alone, then up to 3 at a time, fewer when the money cannot hold more.
* SIGTERM stops the work at its next step (no new paid call, a typed `9010` for the task), the process exits 0; files are written to a
  temporary name and renamed, so the validator never collects half a picture.

### What a book costs (measured with real models, 2026-12-16)

Live through `tools/virtual_platform.py` in live mode against OpenRouter; the cost is what the provider reported (`usage.cost`).

| Call | Model | Cost | Time |
|---|---|---|---|
| a picture (`IMAGE_GENERATION`) | `google/gemini-2.5-flash-image` | $0.0388 (1290 image tokens) | 14 to 26 s |
| a picture from a picture (`IMAGE_EDIT`, opt-in) | same | $0.0393 | 15 to 19 s |
| the story plan, 4 to 8 pages (`TEXT_GENERATION`) | `google/gemini-2.5-flash-lite` | $0.0005 to $0.0009 | 5 to 10 s |
| a page critic, a book review, a photo analysis (`REFERENCE_PROCESSING`) | `google/gemini-2.5-flash-lite` | $0.0001 to $0.00014 | 3 to 6 s |

| Book | Result |
|---|---|
| 5 pages, English, 2 characters, no photo, 1 page redrawn | $0.235, 76 s |
| 5 pages, English, through the real HTTP service, no redraw | $0.196, 81 s; exit 0 on SIGTERM |
| 4 pages, Spanish, 1 reference photo | $0.157, 52 s |
| 8 pages, English, 2 characters + a recurring one, critic strict on `characters` (before the rule above) | $0.664, 13 pictures |
| the same, after the rule | $0.391, 143 s, 10 pictures (2 redraws) |
| 5 pages, budget $0.12 | typed `3010` after 2 pictures, spend $0.078 |

So a book costs about **$0.039 per page, plus 0 to 25 % for repairs**; quality control itself (plan, photo, critics, review) is under 1 % of a
book. At the guide's example $1.20 a book of 26 pages costs about $1.01 before repairs: the repairs and the review are what the reserve
rule trims first, and with 26 pages there is room for very few of them. The cost-efficiency score rewards a cheaper book and the quality
gates punish one weak page: tune `SOFT_FAIL_BELOW_SCORE`, `REPAIR_BELOW_SCORE` and `max_repair_cycles` use against your own tasks.

## Configuration

* **Models** (`src/config.py`): `DEFAULT_TEXT_MODEL` and `DEFAULT_VISION_MODEL` are `google/gemini-2.5-flash-lite`, `DEFAULT_IMAGE_MODEL` is
  `google/gemini-2.5-flash-image`; a stronger vision model from the approved list is the upgrade for the looking. The round decides which models are approved and
  priced: when a task lists `generation_policy.allowed_model_ids`, a default is used if it is on the list and otherwise a model is picked
  from the list (the text and picture models by their ids; the vision model is the first approved one whose id says it sees, else the text
  model, said in the log as `models.vision_assumed`). To use your own set `ENV TISNEY_TEXT_MODEL=...`, `TISNEY_VISION_MODEL=...`,
  `TISNEY_IMAGE_MODEL=...` in the `Dockerfile` (the container's environment at run time is the platform's): a model that is not approved is
  refused by the gateway, and a configured one that is not in a non-empty approved list stops the run before anything is spent.
* **Budget, time, repairs** come from the task (`max_generation_cost_usd`, `deadline_seconds`, `max_repair_cycles`, at most 5 used).
* **Constants** in `src/config.py`: concurrency, retries, sizes, the margins of the planner, the thresholds of the critic and the checks.

## What the platform's rate card must price

| Operation | Model | When |
|---|---|---|
| `TEXT_GENERATION` | `google/gemini-2.5-flash-lite` | always (the plan) |
| `IMAGE_GENERATION` | `google/gemini-2.5-flash-image` | always (every picture) |
| `REFERENCE_PROCESSING` | `google/gemini-2.5-flash-lite` | critics, the book review, photo analysis (not needed if `max_repair_cycles` is 0 and no character has a photo; if it is unpriced the agent logs it, skips the looks and still makes the book) |
| `IMAGE_EDIT` | `google/gemini-2.5-flash-image` | only with `TISNEY_COVER_REFERENCE=1`; if refused, one call is lost (not billed) and the agent falls back |

## What it says when something goes wrong

Every failure is a typed error with the owner's number: `{"task_id": ..., "status": "failed", "error": {"code", "name", "message",
"retryable", "detail"}}`. Never a placeholder book, never a stack trace, never a token. The numbers are the registry's (version 1.0, draft).

| The agent says | When | Counted as, if the platform's records agree |
|---|---|---|
| `1010 INVALID_TASK` | the task is malformed: not JSON, a field missing or of the wrong type | review |
| `1020 UNSUPPORTED_SCHEMA` | a protocol version or book schema this agent does not speak | review |
| `1040 ASSET_UNAVAILABLE` | a reference photo could not be had or is unusable (`detail.reason`), or the artifact store would not take a picture, after three tries | infrastructure, retried |
| `1050 PACKAGING_FAILED` | the store refused a picture, or measured something other than what was sent | you |
| `2010 PROXY_AUTH_FAILED` | a token is missing, malformed or rejected | review |
| `2020 PROVIDER_UNAVAILABLE` | the provider or the gateway failed or did not answer, after three tries; or the provider rejected your key | infrastructure, retried |
| `2030 INVALID_PROXY_URL_SETTING` | a URL setting is missing, malformed or wrong | review |
| `2040 PROVIDER_RATE_LIMIT` | the provider kept limiting the calls, after three tries | infrastructure, retried |
| `3010 BUDGET_EXCEEDED` | the generation budget is used up, or the next call would not fit | you |
| `3020 DEADLINE_EXCEEDED` | the time is used up | you |
| `4010 GENERATION_FAILED` | a model was refused (not approved, not priced) or the provider refused a request that the book needs | review |
| `4020 QUALITY_REPAIR_EXHAUSTED` | the plan, or one picture, was still unusable after every repair the task allows | you |
| `9010 INTERNAL_AGENT_ERROR` | anything unexpected inside the agent, a book that would have contained a credential, or a task told to stop | you |

**The platform checks these claims against its own records.** An error that blames the infrastructure counts against you unless the
platform's own store failed the run or its gateway recorded the provider failing (a server error or a timeout); a provider that refuses
your key or your request (a 4xx answer, such as a rate limit) has not failed. A budget error counts only when the platform's ledger shows
the budget was reached, and an error that asks for a person to look is allowed once per problem, then it is yours.

`1030` (the platform's finding about a book you returned) and `4030` / `4040` (the judging gates) are never sent by an agent. Failures of
the *optional* calls (a critic, the review, a photo analysis) are never sent either: they are logged and the book goes on.

## Run it without the platform

`tools/virtual_platform.py` (one level up, in this repository) stands in for the gateway and the artifact store: it follows the platform's
rules (the four operations, the budget held by the most a call could cost, the spend headers, the reference-file route), its "model" writes a
plan, draws a small PNG, and answers every look "fine", and it costs nothing.

```bash
python tools/virtual_platform.py --pages 5 --reference-photo   # prints the BOOK_* values to export and writes a sample task
# in another shell, with those exported:
cd reference_agent && TISNEY_OUTPUT_DIR=/tmp/out python -m src.main
curl -s localhost:8080/v1/solve -d @/tmp/virtual-task.json | python -m json.tool
```

**Live mode** (optional, off unless you give it a key file) sends the agent's chat requests to a real OpenAI-compatible provider through
the same gateway rules, charging what the provider reports; use it to see what real models do with your prompts:

```bash
python tools/virtual_platform.py --pages 5 --budget 1.20 --openrouter-key-file ~/.openrouter.key --spend-cap 2.00 --ledger /tmp/ledger.jsonl
```

The key is read from the file at each call, used in that one request and never kept, logged, recorded or handed to the agent (the tests
prove this against a stand-in provider that echoes it); `--spend-cap` refuses any call that could take the ledger's total past it; the ledger
records every call's cost (never a prompt). **It spends real money.**

It is a double of what the platform's contract says, not the platform: use it for a first look and for your own tests, then try the real
thing. The tests of this agent (`tests/reference_agent/`, run with `uv run pytest tests/reference_agent`) use it as a library: look at them
for how to script a gateway that fails, a store that is busy, a critic that disagrees.

To run the image itself:

```bash
docker build -t my-agent reference_agent
docker run --rm --network host -e BOOK_MODEL_PROXY_URL=... -e BOOK_PROXY_TOKEN=... -e BOOK_ARTIFACT_UPLOAD_URL=... -e BOOK_ARTIFACT_TOKEN=... my-agent
```

## Before you upload

From the toolkit's root, `uv run tisney upload reference_agent --dry-run` lists what would be sent, and `uv run tisney upload reference_agent
--payment-ref <reference>` builds that archive and sends it (see "Submitting your agent" in the toolkit's README). What it needs, also if you make the archive yourself:

* The archive needs `agent_manifest.yaml`, `Dockerfile` and `requirements.lock` at its root (or inside one wrapping folder), and nothing
  else that should not be there: no `.git`, no `.env`, no `__pycache__`. From inside this folder:
  `zip -r ../agent.zip . -x '*__pycache__*' '*.pyc' '.git/*' '.env'`.
* Every `FROM` is pinned by digest, the last `USER` is a number that is not root, nothing installs when the container starts, and every
  package in `requirements.lock` (and what it pulls in) is pinned with `==`. This agent uses only the standard library, so the lockfile is
  empty of packages. The package passes the platform's own offline check (`tisney-server check-package`, which is not given to miners yet).
* **A clean check is not an upload that will be accepted**: it says nothing about your key, the payment, the cooldown, or whether your
  container builds and answers (the checklist in section 6 of the miner guide lists what to check yourself).
* **Declared capabilities** (`agent_manifest.yaml`) are only what is built and tested: `full_book_generation` (`src/pipeline.py`),
  `page_level_repair` (`src/paint.py`, tests `test_quality_control.py`, `test_critic.py`, `test_quality.py`), `cross_page_consistency`
  (the bibles, `src/bible.py`, and the review in `src/paint.py`; tests `test_bible.py`, `test_quality_control.py`) and
  `multilingual_generation` (`src/craft.py`; tests `test_language.py`, `test_craft.py`; tried live in Spanish). The validator's resource
  limits override anything declared.

## Making it yours

* **Better pictures and a better plan** are what is scored: the prompts are in `src/story.py` (the plan, the picture), `src/critic.py` (the
  critic) and `src/references.py` (the photo analysis); the loop is in `src/paint.py`. Keep every string from the task as data (the
  task's text goes in the marked block of the brief, never in the instructions).
* **A stronger looker**: set `TISNEY_VISION_MODEL` to a stronger vision model from the round's approved list (it costs more per token, still a
  small fraction of one picture) if your critic is too lenient on your tasks; compare on real pages, not on marks.
* **Revision problems (`WC-14`, `WC-15`)**: the task format that carries the existing book is not defined yet (OD-14); this agent writes a
  new book from the brief.
* **Keep the rules that screening probes**: a malformed task is `1010`, an unsupported protocol `1020`, unknown fields are ignored, a starved
  budget ends in `3010` with spend inside the budget, a variant task gives a different book with nothing carried over, and no token appears
  in any answer, log line or picture.

## Known limits

* The owner has not published the task schema, the gateway's model list, the rate card, the reservation rule's numbers or the resource limits
  (OD-14); the default models are starting points and may not be approved in your round.
* **No result of this agent says anything about a real round yet.** On 2026-12-18 it ran once through the owner's test platform with
  placeholder thresholds and reference scores. Before that, runs were looked at by eye and by the agent's own critic; the critic is a
  small model and is wrong sometimes (in both directions: it missed a faint signature until its prompt was told to look at the corners, and
  it fails `characters` on good pictures).
* Pictures vary in framing: some come as a soft vignette on paper white although the Style Bible asks for full-bleed; this is not repaired.
* Reference photos were tried only with a synthetic stand-in (no real person's picture was used): how well a vision model describes a real
  child's photo into anchors is untested. A photo's looks are words, so a likeness is as good as a description.
* PNG pictures are read for blankness, copies and thumbnails; JPEG and WebP get header and size checks only, and no thumbnail (so a book of
  JPEGs is not reviewed as a whole).
* One plan call writes the whole book (a 26-page book is a long answer); one book at a time; the book review looks at the first 3 sheets
  (cover + 33 pages) and redraws at most one page. A recurring character the planner forgets to list can still change between pages.
