"""The values a miner is most likely to tune, in one place. None of them is a secret: this file is part of the archive that is scanned.

The platform's own limits (budget, deadline) arrive in the task; the credentials arrive in the environment. What is here is only how
THIS agent behaves inside them.
"""

AGENT_VERSION = "2.1.2"
PROTOCOL_VERSION = "1.0"
CHALLENGE_ID = "2D_WATERCOLOR"
#: ``book_spec.schema_version`` values this agent understands (a task that names another one gets 1020)
SUPPORTED_BOOK_SCHEMAS = ("1.0",)

DEFAULT_PORT = 8080
#: the biggest task this agent reads (the platform's own manifest limit is 2 MiB; a task is far smaller)
MAX_TASK_BYTES = 2 * 1024 * 1024
#: where local copies of the pictures are kept (the manifest's ``runtime.output_directory``); the platform's copy is the uploaded one
OUTPUT_DIR = "/work/output"

# Models. These are starting points: the round decides which models are approved and priced (``generation_policy.allowed_model_ids``;
# empty means "everything the rate card prices"). Set TISNEY_TEXT_MODEL / TISNEY_VISION_MODEL / TISNEY_IMAGE_MODEL with ``ENV`` in the
# Dockerfile to change them for your image. A model that is not approved is refused by the gateway (2060), so a configured model that is
# not in a non-empty approved list stops the run before it spends anything.
#
# One cheap model reads and writes: it plans the story (``TEXT_GENERATION``), describes a reference photo and looks at a finished picture
# (``REFERENCE_PROCESSING``, because the request holds an image). A stronger vision model from the approved list is the upgrade for the
# looking, at a higher price per token (still a small fraction of one picture).
DEFAULT_TEXT_MODEL = "google/gemini-2.5-flash-lite"
DEFAULT_VISION_MODEL = "google/gemini-2.5-flash-lite"
DEFAULT_IMAGE_MODEL = "google/gemini-2.5-flash-image"
#: a model id that contains one of these is taken to draw pictures (used only to choose among an approved list)
IMAGE_MODEL_HINTS = ("image", "imagen", "flux", "dall-e", "sdxl", "stable-diffusion", "seedream", "recraft")
#: ... and one that contains one of these is taken to accept a picture as input (a vision model, or a picture model that edits)
VISION_MODEL_HINTS = (
    "gemini",
    "gpt-4o",
    "gpt-4.1",
    "gpt-5",
    "claude",
    "-vl",
    "vision",
    "pixtral",
    "llama-4",
    "grok-4",
    "mistral-small-3",
    "mistral-medium",
    "glm-4.5v",
    "glm-4.6v",
)
#: picture models that accept an earlier picture as a reference (the book's cover, to keep the characters the same on every page)
EDIT_MODEL_HINTS = ("gemini", "gpt-image", "kontext", "seedream", "qwen-image-edit")

# Time. The platform's clock starts at ``start``; this agent's starts when the task arrives, so it assumes the container took this
# long to come up and stops that much earlier than the task's ``deadline_seconds``.
STARTUP_ALLOWANCE_SECONDS = 10.0
#: a model call is not started with less time than this left (it could not finish)
MIN_CALL_SECONDS = 5.0
#: the longest one gateway call may take (the gateway gives up on a provider after 120 s by default; this must be longer to hear it)
CALL_TIMEOUT_SECONDS = 150.0
UPLOAD_TIMEOUT_SECONDS = 60.0

# Calls
#: how many times a failed call is repeated when the failure is the provider's or the network's (429, 502, 503, 504, no answer)
TRANSIENT_ATTEMPTS = 3
BACKOFF_SECONDS = 1.0
MAX_RETRY_WAIT_SECONDS = 30.0
#: pictures drawn at the same time (the gateway allows 4 calls of one run at once; one is left free)
IMAGE_WORKERS = 3
#: the largest answer read from the gateway (a picture comes back as a base64 text inside JSON)
MAX_GATEWAY_RESPONSE_BYTES = 48 * 1024 * 1024
MAX_UPLOAD_ANSWER_BYTES = 64 * 1024
#: ``max_tokens`` of the planning call: ``BASE + PER_PAGE * pages``, never more than ``CAP`` (the gateway refuses more than its own cap)
#: ``max_tokens`` of a picture call. A picture is about 1300 tokens of output, and the gateway holds back money for the most a call could
#: cost, assuming 8192 output tokens when the request names no limit: naming one keeps the hold near the real price (tried live: 1500 works).
#: If an answer is cut off for length without a picture, the limit is doubled for the rest of the book (to ``IMAGE_TOKENS_CAP``).
IMAGE_MAX_TOKENS = 2048
IMAGE_TOKENS_CAP = 8192
PLAN_TOKENS_BASE = 1800
PLAN_TOKENS_PER_PAGE = 330
PLAN_TOKENS_CAP = 16000
#: a repair allowance above this is not used even if the task offers it (every repair is a paid call)
MAX_REPAIR_CYCLES = 5

# Pictures, when the task's ``book_spec.render_profile`` does not say
DEFAULT_MIN_PX = 512
DEFAULT_MAX_IMAGE_BYTES = 10_000_000
DEFAULT_IMAGE_MIME_TYPES = ("image/png", "image/jpeg", "image/webp")
#: no picture bigger than this is ever uploaded, whatever the profile says (the artifact store has its own, smaller, limit)
HARD_MAX_IMAGE_BYTES = 25_000_000

# The floor under a task's own budget (``generation_policy.max_generation_cost_usd``). Under it no paid call is worth making, so the task is
# answered ``3010`` before the first one. Only the agent can do this: the gateway enforces the budget of the whole RUN, and screening runs
# several tasks in one run, one of them with a starved budget (typically 0.0001 USD).
#
# The floor is deliberately tiny. A budget above it, however small, is left to the gateway: the platform blames a budget stop on the miner
# only when its own ledger shows the refusal, and one the agent decides by itself is held for a person to look at.
MIN_BOOK_BUDGET_USD = 0.001

# Money and time. What a call costs is learned from the platform's own ledger; these are only the guesses used until a call of that kind
# has been seen alone, and they err high. An optional call (a critic, a repair) is allowed only if, after it, what is left still covers every
# picture that has not been started, times RESERVE_MARGIN.
ASSUMED_PRICES = {"text": 0.02, "vision": 0.005, "image": 0.06, "edit": 0.06}  # USD per call
ASSUMED_SECONDS = {"text": 40.0, "vision": 25.0, "image": 60.0, "edit": 60.0}
RESERVE_MARGIN = 1.5
#: an optional call is priced at this multiple of its last price when asking whether it fits
OPTIONAL_MARGIN = 1.5
#: seconds left over, after the pictures still to come, that an optional step must leave
OPTIONAL_TIME_MARGIN_SECONDS = 15.0
TIME_MARGIN = 1.3
UPLOAD_SECONDS_GUESS = 6.0

# Reference photos (a character's ``reference_asset_ids``)
MAX_REFERENCE_BYTES = 8_000_000
MAX_PHOTOS_PER_CHARACTER = 3
MAX_REFERENCE_PHOTOS = 8
#: a photo bigger than either is shrunk before it is shown to the vision model, when it is a PNG (a JPEG or WebP is sent as it is)
REFERENCE_SEND_BYTES = 1_500_000
REFERENCE_SEND_PIXELS = 1024
MIN_REFERENCE_PIXELS = 32
REFERENCE_MAX_TOKENS = 500

# Quality control: the cheap checks on a picture, then the critic, then the cross-page review
#: a flat picture compresses to almost nothing: a file with fewer bytes per pixel than this is called blank when its pixels cannot be read
MIN_BYTES_PER_PIXEL = {"image/png": 0.02, "image/jpeg": 0.012, "image/webp": 0.01}
LOOK_PIXELS = 128  # the size a picture is measured at
FLAT_LUMA_SPREAD = 3.0  # brightness standard deviation below which, with a low entropy, a picture is flat
FLAT_ENTROPY = 1.5
EMPTY_SHARE = 0.97  # a picture with more than this share in one colour bucket has nothing painted on it
DUPLICATE_DISTANCE = 3  # differing fingerprint bits (of 64) at which two pictures may be the same picture ...
DUPLICATE_MEAN_DIFFERENCE = (
    5.0  # ... if they also differ by less than this much brightness (0 to 255) on average on a 16 x 16 grid
)
CRITIC_PIXELS = 512  # the critic is shown the picture shrunk to this (the original if it is already small)
CRITIC_MAX_ORIGINAL_BYTES = 900_000
THUMBNAIL_PIXELS = 256  # what the contact sheet keeps of each page
CRITIC_MAX_TOKENS = 350
REVIEW_MAX_TOKENS = 300
#: the editor that reads the finished story before any picture is paid for answers one short JSON object (``src.story.CHECK_PROMPT``)
STORY_CHECK_MAX_TOKENS = 160
#: a page whose critic's mark is below this is drawn again, whatever it says; so is one that fails a check that is a defect on its own
#: (the medium, lettering, the age band, prohibited content). A doubt about the characters or the scene is worth another picture only if
#: the mark is also below SOFT_FAIL_BELOW_SCORE: tried live, a critic that always finds *something* to say about the characters had
#: pages drawn three times, which doubled the cost of a book for pictures that were not better.
REPAIR_BELOW_SCORE = 5
SOFT_FAIL_BELOW_SCORE = 7
REVIEW_BELOW_SCORE = 6
#: a contact sheet shows the cover and at most this many other pages; at most this many sheets are looked at
REVIEW_SHEET_PAGES = 11
REVIEW_MAX_SHEETS = 3
REVIEW_CELL_PIXELS = 256
#: critics are given up for the book after this many failed calls in a row (a model that is not priced for looking would fail on every page)
CRITIC_FAILURES_TO_GIVE_UP = 3
#: a call refused only because calls beside it hold the budget (``reserved_usd`` above zero) waits for them to land, up to this many times,
#: this long each (the hold of a landed call is released: the refused one may then fit)
HOLD_WAITS = 6
HOLD_WAIT_SECONDS = 40.0
#: pass the book's cover to the picture model with every later page (an image edit, priced ``IMAGE_EDIT``), hoping that the characters then
#: stay the same. OFF: tried live with google/gemini-2.5-flash-image, the edit copied the cover's composition on one page and painted the
#: heroine three times on another, while the words of the Character Bible alone kept the characters the same on every page. Set the
#: environment variable TISNEY_COVER_REFERENCE=1 (``ENV`` in the Dockerfile) to try it with your own model; it is dropped for the rest of the
#: book if the platform refuses an edit or the model twice answers without a picture.
USE_COVER_REFERENCE = False
