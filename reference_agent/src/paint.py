"""Painting the book: every page drawn, checked, repaired if it is worth it, delivered, and finally the book looked at as a whole.

One page, from the first request to the upload:

    draw  ->  cheap checks (real image, size, not blank, not a copy of another page)  ->  critic (one vision call)
          ->  good?  deliver.   Not good?  draw again with the concrete complaint, while repairs, money and time allow.

* **Repairs are the task's.** ``max_repair_cycles`` is the number of times ONE page may be drawn again. A picture that fails the cheap checks
  must be redrawn (nothing else can be delivered), so that costs a repair but no judgement; a picture the critic dislikes is redrawn only if the
  planner finds room (``src.planning``: the pictures still to come are paid for first). The best candidate so far is always kept: a redraw that
  turns out worse is dropped and the earlier picture is delivered. A page with no usable picture after the allowance is ``4020``.
* **The critic is advice.** An answer that is missing, cut off or not JSON, or a call that fails, is "no objection" and never fails the book;
  after a few such failures in a row the critics are given up for the book (a model that is not priced for looking fails on every page).
* **The cover keeps the characters the same.** Once the first page is delivered, every later page is drawn with it attached as a reference
  picture (an image edit): the words say what is new, the cover shows who is in it and how it is painted. If the platform refuses an edit
  (the model is not priced for it) or the model keeps answering without a picture, it is given up and pages are drawn from words alone.
* **Then the book as a whole**, once: the pictures on contact sheets, numbered, with the cover on each; if one page departs from the cover's
  characters or paint, that one page (the worst) is drawn again, under a new asset id (a replaced asset needs one), and kept only if it passes
  the same checks.

Pictures are drawn a few at a time (``Limits.workers_for``): the first one alone, so that the price of a picture is known before more are
started. A picture is uploaded the moment it is chosen, so a book that runs out of time has delivered every page it finished.
"""

from __future__ import annotations

import concurrent.futures
import threading
from dataclasses import dataclass, field, replace
from typing import Any

from src import config, critic, images, pixels, quality, story
from src.context import Context, Drawn
from src.errors import AgentFailure, Code
from src.gateway import Answer, UnusableAnswer
from src.limits import Stopped
from src.logs import log
from src.planning import Claim
from src.task import Slot


@dataclass
class Candidate:
    """One picture that passed the cheap checks, with what the critic said (``None``: nothing, which is no objection)."""

    data: bytes
    found: quality.Inspection
    review: critic.Review | None
    attempt: int
    request_id: str | None

    def slim(self) -> Candidate:
        """What is kept of a delivered picture: the verdict and the small copy for the review, not the megabytes."""
        return Candidate(b"", replace(self.found, seen=None), self.review, self.attempt, self.request_id)

    @property
    def rank(self) -> tuple[int, int, int]:
        """Larger is better: fewer failed checks, a higher mark, and (all else equal) the later try, which answered the complaint."""
        failed, score = self.review.rank if self.review else (0, 7)
        return failed, score, self.attempt


@dataclass(frozen=True)
class Rejected:
    """A try that gave no usable picture: what was wrong, what to tell the painter, and whether it was a copy of another page."""

    problem: str
    advice: tuple[str, ...]
    copy: bool = False


@dataclass
class PageState:
    slot: Slot
    asset_id: str
    drawn: Drawn
    candidate: Candidate
    attempts: int
    redraws: int  # how many repairs of the allowance this page has used


@dataclass
class Painter:
    ctx: Context
    scenes: dict[str, str]
    ids: dict[str, str]
    drawn: dict[str, Drawn] = field(default_factory=dict)
    pages: dict[str, PageState] = field(default_factory=dict)
    summary: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._duplicates = quality.Duplicates()
        self._lock = threading.Lock()
        self._cover: tuple[str, bytes] | None = None  # (mime type, bytes) of the book's cover, once it is delivered
        self._cover_page = ""
        self._edits = self.ctx.cover_reference and any(
            h in self.ctx.image_model.lower() for h in config.EDIT_MODEL_HINTS
        )
        self._edit_trouble = 0
        self._critic_trouble = 0
        self._critics_off = False
        self._image_tokens = config.IMAGE_MAX_TOKENS
        self._numbers = {s.page_id: n for n, s in enumerate(self.ctx.task.slots, start=1)}
        self.summary = {
            "critic_calls": 0,
            "redraws": 0,
            "cover_reference": "on" if self._edits else "off",
            "book_review": None,
        }

    # ------------------------------------------------------------------------------------ the book
    def run(self) -> dict[str, Drawn]:
        jobs = [s for s in self.ctx.task.slots if s.requires_image]
        if not jobs:
            return {}
        planner = self.ctx.planner
        assert planner is not None
        first = jobs[0]
        planner.picture_started()
        self._cover_page = first.page_id
        self.drawn[first.page_id] = self.paint_page(first)  # alone: its price is then known
        rest = jobs[1:]
        if rest:
            self._paint_rest(rest)
        self._review_book()
        return self.drawn

    def _paint_rest(self, rest: list[Slot]) -> None:
        ctx = self.ctx
        assert ctx.planner is not None
        workers = ctx.limits.workers_for(len(rest), ctx.planner.price("image"))
        ctx.planner.set_workers(workers)
        log("paint.start", pictures=len(rest), workers=workers, price_usd=str(ctx.planner.price("image")))

        def job(slot: Slot) -> Drawn:
            assert ctx.planner is not None
            try:
                ctx.planner.picture_started()
                return self.paint_page(slot)
            except Stopped:
                raise
            except BaseException:
                ctx.limits.stop()  # said by the worker itself, before it can take the next picture: the task is lost, nothing more is started
                raise

        failures: dict[int, AgentFailure] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="draw") as pool:
            futures = {pool.submit(job, slot): (index, slot) for index, slot in enumerate(rest)}
            for future in concurrent.futures.as_completed(futures):
                index, slot = futures[future]
                try:
                    self.drawn[slot.page_id] = future.result()
                except Stopped:
                    continue
                except AgentFailure as failure:
                    failures[index] = failure
        if failures:
            # the earliest page's failure, so that the same task fails the same way every time
            raise failures[min(failures)]
        if any(slot.page_id not in self.drawn for slot in rest):
            raise Stopped  # told to stop (SIGTERM) with pages undone: never a book with a page missing

    # ------------------------------------------------------------------------------------ one page
    def paint_page(self, slot: Slot) -> Drawn:
        ctx = self.ctx
        assert ctx.planner is not None
        scene = self.scenes[slot.page_id]
        allowance = ctx.task.repair_cycles
        best: Candidate | None = None
        latest: Candidate | None = None
        feedback: tuple[str, ...] = ()
        problem = ""
        attempts = 0
        referenced = True
        claim: Claim | None = None
        while True:
            attempts += 1
            outcome = self._attempt(slot, scene, attempts, feedback, referenced, claim)
            claim = (
                None  # the attempt gave it back as soon as the picture was drawn: the critic asks for room of its own
            )
            if isinstance(outcome, Rejected):
                problem = outcome.problem
                referenced = referenced and not outcome.copy  # a copy of the cover is cured by not showing it the cover
                if best is not None or allowance == 0:
                    break
                allowance -= 1  # nothing can be delivered yet, so this repair is not a choice
                feedback = outcome.advice
                with self._lock:
                    self.summary["redraws"] += 1
                continue
            latest = outcome
            if best is None or outcome.rank >= best.rank:
                best = outcome
            if outcome.review is None or not outcome.review.needs_repair or allowance == 0:
                break
            claim = ctx.planner.try_claim(("image", "vision"), "repair")
            if claim is None:
                break
            allowance -= 1
            feedback = outcome.review.feedback()
            with self._lock:
                self.summary["redraws"] += 1
        if best is None or latest is None:
            raise AgentFailure(
                Code.QUALITY_REPAIR_EXHAUSTED,
                f"The illustration for {slot.page_id} was still unusable after {attempts} attempts: {problem}.",
                page_id=slot.page_id,
                attempts=attempts,
                problem=problem,
            )
        if best is not latest and (taken := self._duplicates.claim(slot.page_id, best.found)):
            log("image.copy_at_delivery", level="warning", page_id=slot.page_id, problem=taken[:60])
            best = (
                latest  # the best earlier picture has meanwhile been drawn for another page: the latest one is unique
            )
        drawn = self._deliver(slot, self.ids[slot.page_id], best)
        if slot.page_id == self._cover_page:
            self._keep_cover(best)
        self.pages[slot.page_id] = PageState(
            slot, self.ids[slot.page_id], drawn, best.slim(), attempts, ctx.task.repair_cycles - allowance
        )
        log(
            "page.done",
            page_id=slot.page_id,
            attempts=attempts,
            score=None if best.review is None else best.review.score,
            failed=[] if best.review is None else list(best.review.failed),
        )
        return drawn

    def _attempt(
        self,
        slot: Slot,
        scene: str,
        attempt: int,
        feedback: tuple[str, ...],
        referenced: bool,
        claim: Claim | None = None,
    ) -> Candidate | Rejected:
        """One picture: drawn, checked, shown to the critic. A ``Rejected`` is a try that gave nothing that can be delivered.
        ``claim`` is the room the planner found for this try (a repair); it is given back as soon as the picture has been drawn."""
        ctx = self.ctx
        answer: Answer | None = None
        try:
            try:
                answer = self._draw(slot, scene, attempt, feedback, referenced)
            finally:
                if claim is not None:
                    claim.release()
            data = answer.image(config.HARD_MAX_IMAGE_BYTES)
        except UnusableAnswer as error:
            # the model's own words (a refusal may quote the task) stay out of the log: only what kind of non-answer it was
            kind = "declined" if str(error).startswith("the model declined") else "no_picture"
            log("image.unusable", level="warning", page_id=slot.page_id, attempt=attempt, kind=kind)
            if answer is not None and answer.finish_reason() == "length":
                with self._lock:  # cut off before the picture was finished: the limit was too tight for this model
                    self._image_tokens = min(config.IMAGE_TOKENS_CAP, self._image_tokens * 2)
            if self._reference_for(slot, referenced):
                self._reference_trouble("no picture came back")
            return Rejected(str(error), ("the previous attempt returned no picture: answer with a picture",))
        found = quality.inspect(data, ctx.task)
        problem = found.problem
        copy = False
        if not problem:
            problem = self._duplicates.claim(slot.page_id, found)
            copy = bool(problem)
        if problem:
            log("image.rejected", level="warning", page_id=slot.page_id, attempt=attempt, problem=problem[:120])
            return Rejected(problem, (problem,), copy)
        return Candidate(data, found, self._critique(slot, scene, found), attempt, answer.request_id)

    # ------------------------------------------------------------------------------------ drawing
    def _reference_for(self, slot: Slot, referenced: bool) -> tuple[tuple[str, bytes], ...]:
        if referenced and self._edits and self._cover is not None and slot.page_id != self._cover_page:
            return (self._cover,)
        return ()

    def _reference_trouble(self, why: str) -> None:
        with self._lock:
            self._edit_trouble += 1
            off = self._edits and self._edit_trouble >= 2
            if off:
                self._edits = False
                self.summary["cover_reference"] = f"given up: {why}"
        if off:
            log("paint.cover_reference_off", level="warning", why=why)

    def _draw(self, slot: Slot, scene: str, attempt: int, feedback: tuple[str, ...], referenced: bool) -> Answer:
        ctx = self.ctx
        references = self._reference_for(slot, referenced)
        facts = {"page_id": slot.page_id, "repair": attempt - 1}
        prompt = story.image_prompt(ctx.task, slot, scene, self._bible(), feedback=feedback, anchored=bool(references))
        try:
            return ctx.gateway.draw(
                ctx.image_model,
                prompt,
                what="illustration",
                references=references,
                max_tokens=self._image_tokens,
                **facts,
            )
        except AgentFailure as failure:
            if not references or failure.code != Code.GENERATION_FAILED:
                raise
            with self._lock:  # the platform or the model refuses an edit: the cover is not shown again, in any page
                self._edits = False
                self.summary["cover_reference"] = "given up: the gateway refused an image edit"
            log(
                "paint.cover_reference_off",
                level="warning",
                why="refused",
                http_status=failure.detail.get("http_status"),
            )
            prompt = story.image_prompt(ctx.task, slot, scene, self._bible(), feedback=feedback, anchored=False)
            return ctx.gateway.draw(
                ctx.image_model, prompt, what="illustration", max_tokens=self._image_tokens, **facts
            )

    def _bible(self) -> Any:
        assert self.ctx.bible is not None
        return self.ctx.bible

    # ------------------------------------------------------------------------------------ critic
    def _critique(self, slot: Slot, scene: str, found: quality.Inspection) -> critic.Review | None:
        """The critic's verdict on one picture, or ``None`` (no objection) when there is no critic, no room for one, or no good answer."""
        ctx = self.ctx
        assert ctx.planner is not None
        if ctx.task.repair_cycles == 0 or self._critics_off or found.seen is None:
            return None
        claim = ctx.planner.try_claim(("vision",), "critic")
        if claim is None:
            return None
        review: critic.Review | None = None
        try:
            messages = critic.page_messages(
                ctx.task, slot, story.painted_scene(scene), self._bible(), found.seen, found.seen_mime
            )
            answer = ctx.gateway.chat(
                ctx.vision_model,
                messages,
                max_tokens=config.CRITIC_MAX_TOKENS,
                what="page critic",
                temperature=0.2,
                page_id=slot.page_id,
            )
            review = critic.parse_review(answer.text())
        except (UnusableAnswer, ValueError) as error:
            log("critic.unusable", level="warning", page_id=slot.page_id, error=type(error).__name__)
        except AgentFailure as failure:
            # a critic never fails the book: the next picture meets the same limit, and says so itself
            log("critic.failed", level="warning", page_id=slot.page_id, code=int(failure.code))
        finally:
            claim.release()
        with self._lock:
            self.summary["critic_calls"] += 1
            self._critic_trouble = 0 if review is not None else self._critic_trouble + 1
            if self._critic_trouble >= config.CRITIC_FAILURES_TO_GIVE_UP and not self._critics_off:
                self._critics_off = True
                log("critic.given_up", level="warning", failures=self._critic_trouble)
        if review is not None:
            log("critic.verdict", page_id=slot.page_id, score=review.score, failed=list(review.failed))
        return review

    # ------------------------------------------------------------------------------------ delivery
    def _deliver(self, slot: Slot, asset_id: str, chosen: Candidate) -> Drawn:
        found = chosen.found
        role = "COVER_IMAGE" if slot.page_role == "cover" else "PAGE_IMAGE"
        measured = self.ctx.store.upload(
            asset_id, chosen.data, mime=found.mime, role=role, request_id=chosen.request_id
        )
        reference = f"assets/{asset_id}.{images.extension(found.signature)}"
        images.write_local(self.ctx.output_dir / reference, chosen.data)
        return Drawn(
            asset_id,
            role,
            found.mime,
            found.width,
            found.height,
            measured["sha256"],
            int(measured["size_bytes"]),
            reference,
        )

    def _keep_cover(self, cover: Candidate) -> None:
        if self._edits and cover.found.seen is not None:
            self._cover = (cover.found.seen_mime, cover.found.seen)

    # ------------------------------------------------------------------------------- the whole book
    def _review_book(self) -> None:
        """One look at the whole book. If one page departs from the cover, it alone is drawn again (once, inside its repair allowance)."""
        ctx = self.ctx
        assert ctx.planner is not None
        thumbs = {
            pid: s.candidate.found.thumbnail for pid, s in self.pages.items() if s.candidate.found.thumbnail is not None
        }
        if ctx.task.repair_cycles == 0 or self._critics_off or len(thumbs) < 2 or self._cover_page not in thumbs:
            return
        cover = self._numbers[self._cover_page]
        others = sorted((self._numbers[pid] for pid in thumbs if pid != self._cover_page))
        by_number = {self._numbers[pid]: pid for pid in thumbs}
        size = config.REVIEW_SHEET_PAGES
        chunks = [others[i : i + size] for i in range(0, len(others), size)][: config.REVIEW_MAX_SHEETS]
        verdicts: list[critic.BookReview] = []
        for chunk in chunks:
            if (verdict := self._look_at_sheet(thumbs, by_number, cover, chunk)) is not None:
                verdicts.append(verdict)
        if not verdicts:
            return
        worst = min(verdicts, key=lambda v: (not v.needs_repair, v.score))
        self.summary["book_review"] = {
            "sheets": len(verdicts),
            "score": min(v.score for v in verdicts),
            "failed": sorted({f for v in verdicts for f in v.failed}),
            "worst_page": by_number.get(worst.worst) if worst.worst is not None else None,
        }
        log("review.done", sheets=len(verdicts), score=worst.score, failed=list(worst.failed), worst=worst.worst)
        if worst.needs_repair and worst.worst in by_number:
            self._redraw_worst(by_number[worst.worst], worst)

    def _look_at_sheet(
        self, thumbs: dict[str, pixels.Raster], by_number: dict[int, str], cover: int, numbers: list[int]
    ) -> critic.BookReview | None:
        ctx = self.ctx
        assert ctx.planner is not None
        claim = ctx.planner.try_claim(("vision",), "review")
        if claim is None:
            return None
        shown = [cover, *numbers]
        cells = [thumbs[by_number[n]] for n in shown]
        sheet = pixels.contact_sheet(cells, config.REVIEW_CELL_PIXELS, min(4, len(cells)), shown)
        try:
            answer = ctx.gateway.chat(
                ctx.vision_model,
                critic.book_messages(ctx.task, self._bible(), pixels.encode_png(sheet), shown, cover),
                max_tokens=config.REVIEW_MAX_TOKENS,
                what="book review",
                temperature=0.2,
            )
            return critic.parse_book_review(answer.text(), set(numbers), cover)
        except (UnusableAnswer, ValueError) as error:
            log("review.unusable", level="warning", error=type(error).__name__)
        except AgentFailure as failure:
            log("review.failed", level="warning", code=int(failure.code))
        finally:
            claim.release()
        return None

    def _redraw_worst(self, page_id: str, review: critic.BookReview) -> None:
        ctx = self.ctx
        assert ctx.planner is not None
        state = self.pages[page_id]
        if state.redraws >= ctx.task.repair_cycles:
            log("review.no_repairs_left", page_id=page_id)
            return
        claim = ctx.planner.try_claim(("image", "vision"), "fix")
        if claim is None:
            return
        try:
            outcome = self._attempt(
                state.slot, self.scenes[page_id], state.attempts + 1, review.feedback(), True, claim
            )
        except AgentFailure as failure:  # the page already has a good picture: this try failing does not fail the book
            if failure.code in (Code.BUDGET_EXCEEDED, Code.DEADLINE_EXCEEDED):
                log("review.redraw_failed", level="warning", code=int(failure.code))
                self._duplicates.claim(page_id, state.candidate.found)
                return
            raise
        with self._lock:
            self.summary["redraws"] += 1
        old = state.candidate
        if isinstance(outcome, Rejected) or (outcome.review is not None and outcome.review.failed):
            # the earlier picture stays, and keeps its place among the book's pictures
            self._duplicates.claim(page_id, old.found)
            log("review.redraw_dropped", page_id=page_id)
            return
        replaced = self._deliver(state.slot, f"{state.asset_id}_r{state.redraws + 1}", outcome)
        # the book names the new file; the old copy is not left beside it
        (ctx.output_dir / state.drawn.storage_ref).unlink(missing_ok=True)
        self.drawn[page_id] = replaced
        self.pages[page_id] = PageState(
            state.slot, state.asset_id, replaced, outcome.slim(), state.attempts + 1, state.redraws + 1
        )
        log("review.redraw_kept", page_id=page_id)

    # ------------------------------------------------------------------------------------ report
    def report(self) -> dict[str, Any]:
        """What the book's quality control did: per page, and for the whole. Facts and numbers only (no task text)."""
        pages = []
        for slot in self.ctx.task.slots:
            state = self.pages.get(slot.page_id)
            if state is None:
                continue
            review = state.candidate.review
            pages.append(
                {
                    "page_id": slot.page_id,
                    "attempts": state.attempts,
                    "critic_score": None if review is None else review.score,
                    "critic_failed": [] if review is None else list(review.failed),
                    "asset_id": state.drawn.asset_id,
                }
            )
        return {**self.summary, "pages": pages}
