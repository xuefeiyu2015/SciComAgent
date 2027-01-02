"""Background job registry for long `generate` runs.

A full run is minutes of LLM calls — far longer than an MCP `tools/call` can
stay open through the platform gateway. So `generate` starts a job here, gets a
`session_id` back, and the caller polls `job_status` / `job_result`. Polling,
not `notifications/progress`: notifications are dropped or invisible across an
HTTP proxy hop, a tool result is not.

State lives in this process — a module-level dict plus a thread pool. That is
sound because one uvicorn process serves every request, and because the
`session_id` is a TOOL ARGUMENT rather than the MCP session id, so it survives
`stateless_http` and a gateway that opens a fresh MCP session per call.

Two honesty guarantees, since in-process state can always be lost:

- Every run is saved through `api.store` with its owner: a `running` row when it
  starts, the full result (request, card, output, recorded progress) when it
  finishes. A restart therefore loses nothing a caller has not collected. If
  the database is unreachable when a run STARTS, the run is refused
  (`StoreUnavailable`) before any money is spent; if it is unreachable when a
  run FINISHES, the result goes to `api.outbox` and carries a `saved_locally`
  notice — it is never silently dropped.
- Every id carries a per-process instance tag. An id from another instance (or
  a previous life of this one) is reported as ``lost`` with a message saying
  so, rather than as a baffling "unknown session".

`start_redraft` puts the same registry behind a re-entry of the pipeline: the
paper, its ledger and its card come from an earlier session_id, the caller
supplies only the dials that change, and the redraft gets a session_id of its
own. The original run is never overwritten — it stays in history, and the
redraft is itself redraftable.

/api owns this because it is business logic; mcp_server only wraps it.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field

from api import outbox, quota, run_assets, telemetry, uploads
from api.identity import User
from api.paths import is_safe_session_id
from api.pipeline import EventSink, redraft, run
from api.schema import (
    AgentInput,
    AgentOutput,
    ImageMode,
    JobKind,
    JobProgress,
    JobState,
    Language,
    Notice,
    NoticeCode,
    Platform,
    ProgressEvent,
    REDRAFTABLE_DIALS,
    SourceType,
    Status,
    merge_dials,
)
from api.store import RunRecord, StoreUnavailable, UsageKind, get_store
from api.visuals import illustrate

_log = logging.getLogger(__name__)

_INSTANCE = uuid.uuid4().hex[:6]

# Concurrent background runs. Small on purpose: each run already fans out
# across platforms internally, and provider rate limits are the real ceiling.
_MAX_WORKERS = 4

# In-memory retention. Finished results stay on disk regardless.
_MAX_JOBS = 50
_TTL_S = 24 * 60 * 60

_JOBS: dict[str, "_JobRecord"] = {}
_LOCK = threading.Lock()
_POOL = ThreadPoolExecutor(max_workers=_MAX_WORKERS, thread_name_prefix="scicomm-job")

# Fixed pipeline stages before drafting starts: fetch+ledger, background,
# glossary, style. Kept in step with the ProgressEvents api.pipeline.run emits —
# steps_done is clamped to steps_total, so an uncounted stage would silently eat
# a platform's share of the progress bar.
_PRELUDE_STEPS = 4


@dataclass
class _JobRecord:
    """One job: its pollable progress, its partial output, and its future."""

    progress: JobProgress
    partial: AgentOutput
    owner_id: str = ""
    owner: User | None = None
    channel: str = "board"
    request: AgentInput | None = None
    parent_session_id: str | None = None
    card: dict | None = None
    progress_log: list[dict] = field(default_factory=list)
    future: Future | None = None
    result: AgentOutput | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class RunMeta:
    """Who owns a run, and whether it is a shared sample — enough to authorize."""

    owner_id: str
    is_sample: bool
    kind: JobKind


# --- public API -------------------------------------------------------------

def start(inp: AgentInput, *, owner: User, channel: str = "board") -> str:
    """Accept a run and return its session_id immediately.

    The pipeline executes on a worker thread; nothing about `inp` is validated
    here beyond what AgentInput already guarantees. When `inp.images` is not
    `off`, the run is chained straight into `illustrate` (#31) — the caller
    gets a result with `images` already populated, not a second call to make.

    `owner` is captured here, at submit time: the job may finish long after the
    request that started it is gone, and it is still saved under this user.

    Raises:
        StoreUnavailable: the run could not be recorded, so it was not started.
        ValueError: a local pdf `source` that is not one of the owner's uploads.
    """
    if inp.source_type is SourceType.pdf:
        uploads.owned_upload(inp.source, owner)
    def work(on_event: EventSink, session_id: str) -> AgentOutput:
        out = run(_local_source(inp, owner), on_event=on_event)
        card = read_card(session_id) or {}
        return _chain_images(
            out, session_id, inp.images, card, inp.language, inp.liveliness, on_event, owner,
        )

    return _submit(inp, work, owner=owner, channel=channel)


def start_redraft(
    session_id: str,
    changes: dict,
    allow_restate: bool = False,
    *,
    owner: User,
    channel: str = "board",
) -> str:
    """Accept a redraft of an earlier run and return its OWN session_id.

    This is what makes the agent a loop rather than a one-shot drafter. The
    paper, the ledger and the card all come from `session_id`; the caller
    supplies only the dials that change.

    The new job records its own request and card sidecars, exactly as a first
    run does, so the redraft is itself redraftable — "now in English" can be
    followed by "and also for Xiaohongshu" without going back to the URL.

    Args:
        session_id: the run being redrafted.
        changes: dial values to apply, filtered by `schema.REDRAFTABLE_DIALS`.
        allow_restate: permission, already given by a human, to fall back to
            restating the ledger from its stored evidence when the paper
            cannot be read again. Default False: the run comes back with a
            `can_restate` notice instead, so the human can be asked.

    Returns:
        A new session_id to poll. The original run is untouched and stays in
        history — a redraft never overwrites what a human already reviewed.

    Raises:
        LookupError: the run cannot be reopened — the id expired, it came from
            another instance, its request sidecar was never recorded, or it is
            still drafting. The message says which.
        ValueError: `changes` asks for nothing this may touch, or for a value
            that is not valid for its field.
    """
    before = read_request(session_id)
    prev = result(session_id)
    if before is None or prev is None:
        raise LookupError(_lost_message(session_id))
    if prev.status is Status.running:
        raise LookupError(
            f"job {session_id} is still drafting — poll `job_status` and "
            "redraft it once it reports state=done"
        )

    after = merge_dials(before, changes)
    # A restate is itself the change: "do it anyway, from what you have" needs
    # no new dials, and refusing it for asking twice would be absurd.
    if after == before and not allow_restate:
        raise ValueError(
            "nothing to redraft: none of those are things a redraft can change "
            f"({', '.join(sorted(REDRAFTABLE_DIALS))})"
        )

    # Missing card -> redraft() falls back to a full run. That is slower, not
    # wrong, so it is not worth refusing over.
    card = read_card(session_id) or {}

    def work(on_event: EventSink, new_session_id: str) -> AgentOutput:
        out = redraft(
            prev, before, _local_source(after, owner), card,
            on_event=on_event, allow_restate=allow_restate,
        )
        # Same images logic as `start`'s closure: `after`'s dials and the
        # `card` already resolved above, not re-derived — a redraft with
        # images enabled is not a silent no-op (#33).
        return _chain_images(
            out, new_session_id, after.images, card, after.language, after.liveliness,
            on_event, owner,
        )

    return _submit(
        after, work, kind=JobKind.redraft, owner=owner, channel=channel,
        parent_session_id=session_id,
    )


def _chain_images(
    out: AgentOutput,
    session_id: str,
    mode: ImageMode,
    card: dict,
    language: Language,
    liveliness: int,
    on_event: EventSink,
    owner: User,
) -> AgentOutput:
    """Chain a just-finished run straight into `illustrate` (#31).

    Skipped entirely — no `illustrate` call, no ProgressEvent, no
    image-specific work at all — when `mode` is `off` or the run ended
    `failed`/`no_claims`: an image stage has nothing sensible to draw from a
    run that produced no reviewable draft. Otherwise this is the only place
    that emits `ProgressEvent(stage="images")`, exactly once, through
    `on_event` — the same milestone channel every other pipeline stage uses,
    so it flows through `_on_event`'s `min(steps_done + 1, steps_total)`
    clamp like any other stage and the `+1` `_submit` already reserved for it
    (see `_submit`) gets accounted for.
    """
    if mode is ImageMode.off or out.status in (Status.failed, Status.no_claims):
        return out
    refusal = _charge_first_image(owner, session_id)
    if refusal is not None:
        out = out.model_copy(deep=True)
        out.notices.append(refusal)
        on_event(ProgressEvent(stage="images", message="images skipped — limit reached"))
        return out
    illustrated = illustrate(out, session_id, mode, card, language, liveliness)
    _settle_images(owner, session_id, illustrated)
    on_event(ProgressEvent(stage="images", message="images generated"))
    return illustrated


def _charge_first_image(owner: User, session_id: str) -> Notice | None:
    """Charge one image before any is made; a refusal becomes a notice.

    How many images `illustrate` will make is not known in advance (a cover,
    plus claim cards up to the configured cap), so one is charged up front —
    proving the user has image budget left — and the rest after
    (`_settle_images`). The draft never depends on images: a refusal skips
    them and says why.
    """
    try:
        quota.charge(owner, UsageKind.image, 1, session_id=session_id)
    except quota.QuotaRefusal as refusal:
        return Notice(code=NoticeCode.image_error, message=refusal.message_en)
    return None


def _settle_images(owner: User, session_id: str, out: AgentOutput) -> None:
    """Charge the images beyond the first, and copy them all to Storage."""
    extra = len(out.images) - 1
    if extra > 0:
        try:
            quota.charge(owner, UsageKind.image, extra, session_id=session_id)
        except quota.QuotaRefusal:
            # Already generated; the overshoot is bounded by the image cap.
            _log.info("job %s: %d extra images went past %s's limit", session_id, extra, owner.id)
        except StoreUnavailable:
            pass
    run_assets.upload_images(session_id, owner.id, out)


def _local_source(inp: AgentInput, owner: User) -> AgentInput:
    """An uploaded PDF the redeploy wiped is fetched back from Storage first."""
    if inp.source_type is not SourceType.pdf:
        return inp
    return inp.model_copy(update={"source": uploads.ensure_local(inp.source, owner.id)})


def _submit(
    inp: AgentInput,
    work: Callable[[EventSink, str], AgentOutput],
    kind: JobKind = JobKind.run,
    *,
    owner: User,
    channel: str = "board",
    parent_session_id: str | None = None,
) -> str:
    """Register a job for `work` and hand back its session_id immediately.

    `work` is whatever produces the AgentOutput — a first run or a redraft —
    and receives the job's own `on_event` sink plus the `session_id` `_submit`
    mints for it (needed to chain into `illustrate`, which writes assets
    keyed by that id). Everything downstream of here (progress, partials, the
    mirror, the request sidecar, eviction) is identical for both, which is the
    point of the seam. `kind` is the one thing that is not: it rides along so
    that the job can say what it was when it reports itself finished.
    """
    session_id = f"j_{_INSTANCE}_{uuid.uuid4().hex[:8]}"
    now = time.time()
    record = _JobRecord(
        progress=JobProgress(
            session_id=session_id,
            state=JobState.queued,
            kind=kind,
            steps_total=_PRELUDE_STEPS + len(inp.platforms)
            + (1 if inp.images is not ImageMode.off else 0),
            started_at=now,
            updated_at=now,
            message="queued",
        ),
        partial=AgentOutput(status=Status.running, session_id=session_id),
        owner_id=owner.id,
        owner=owner,
        channel=channel,
        request=inp,
        parent_session_id=parent_session_id,
    )
    # Pre-flight: a run the database cannot record is not started at all, and
    # nothing is charged for it. Then the run is charged — before any model
    # call — and only then handed to a worker.
    get_store().save_run(_record_of(session_id, record))
    try:
        quota.charge(owner, UsageKind.run, 1, session_id=session_id)
    except quota.QuotaRefusal:
        refused = _record_of(session_id, record)
        refused.status = "refused"
        _persist(refused)
        raise
    with _LOCK:
        _evict_locked()
        _JOBS[session_id] = record
    record.future = _POOL.submit(_execute, session_id, work)
    return session_id


def wait(session_id: str, timeout_s: float) -> bool:
    """Block up to `timeout_s` for the job to finish.

    Returns True if it reached a terminal state (including failure), False if
    it is still running — or if the id is unknown, which is never going to
    become ready by waiting.
    """
    record = _get(session_id)
    if record is None or record.future is None:
        return False
    try:
        record.future.result(timeout=timeout_s)
    except TimeoutError:
        return False
    except Exception:  # the worker records failures; it never propagates them
        return True
    return True


def status(session_id: str) -> JobProgress:
    """Current progress. An id this process cannot account for reads `lost`."""
    record = _get(session_id)
    if record is not None:
        with record.lock:
            progress = record.progress.model_copy(deep=True)
        if progress.state in (JobState.queued, JobState.running):
            progress.elapsed_s = round(time.time() - progress.started_at, 1)
        return progress

    if _stored_output(session_id) is not None:
        return JobProgress(
            session_id=session_id,
            state=JobState.done,
            stage="done",
            result_available=True,
            message="recovered from the database after a restart",
        )
    return JobProgress(
        session_id=session_id,
        state=JobState.lost,
        message=_lost_message(session_id),
    )


def result(session_id: str) -> AgentOutput | None:
    """The job's output: partial while running, final once done.

    Returns None for an id with nothing behind it — neither in memory nor on
    disk. A partial carries `status=running` so it can never be mistaken for a
    finished, reviewable draft.
    """
    record = _get(session_id)
    if record is not None:
        with record.lock:
            if record.result is not None:
                return record.result.model_copy(deep=True)
            partial = record.partial.model_copy(deep=True)
        partial.status = Status.running
        partial.notices = [
            Notice(
                code=NoticeCode.running,
                message=(
                    "Still working — this is a partial result. Poll `job_status` "
                    f"with session_id={session_id!r} and call `job_result` again "
                    "when it reports state=done."
                ),
            )
        ]
        return partial
    return _stored_output(session_id)


def illustrate_session(
    session_id: str, mode: ImageMode, force: bool = False, *, owner: User
) -> AgentOutput:
    """Turn a bare `session_id` into `illustrate`'s inputs, for a run that
    already finished.

    This is the session-level entry point: it assembles nothing itself beyond
    what is already on disk for `session_id`. #33's standalone `illustrate`
    MCP tool calls this directly rather than resolving the run/card/dials
    itself.

    Reads the run (`result`), the paper card (`read_card`, falling back to
    `{}` when the sidecar is absent — a missing card is NORMAL, not an error:
    `illustrate`/#30 treat a sparse card as fine, producing a thinner cover,
    so no `image_error` notice is raised for that case alone), and the dials
    (`read_request`, falling back to `AgentInput`'s own defaults —
    `Language.zh` / `liveliness=3` — when the request sidecar is absent),
    then calls `api.visuals.illustrate` and saves the illustrated output back
    to the store (`_persist`, which falls back to the outbox). `owner` is the
    caller; authorizing them is the route's job (`api.ownership.can_act`).

    Never raises, for any input:
      - unknown/expired `session_id` (`result(session_id) is None`) returns a
        `failed` AgentOutput carrying a `NoticeCode.unknown_session` notice.
      - a `session_id` whose job is still running (`result(session_id).status
        is Status.running`) also returns a `failed` AgentOutput with a
        notice, rather than illustrating a partial run — mirrors
        `start_redraft`'s guard against redrafting a still-running job,
        except this path must not raise: nothing in `mcp_server` may see an
        exception (#33).
    """
    out = result(session_id)
    if out is None:
        return AgentOutput(
            status=Status.failed,
            session_id=session_id,
            notices=[
                Notice(code=NoticeCode.unknown_session, message=_lost_message(session_id)),
            ],
        )
    if out.status is Status.running:
        return AgentOutput(
            status=Status.failed,
            session_id=session_id,
            notices=[
                Notice(
                    code=NoticeCode.running,
                    message=(
                        f"job {session_id} is still running — poll `job_status` and "
                        "call `illustrate` again once it reports state=done"
                    ),
                ),
            ],
        )

    card = read_card(session_id) or {}
    request = read_request(session_id)
    language = request.language if request is not None else Language.zh
    liveliness = request.liveliness if request is not None else 3

    refusal = _charge_first_image(owner, session_id)
    if refusal is not None:
        refused = out.model_copy(deep=True)
        refused.notices.append(refusal)
        return refused
    illustrated = illustrate(out, session_id, mode, card, language, liveliness, force)
    _settle_images(owner, session_id, illustrated)  # the caller owns the run (can_act)
    record = _get(session_id)
    if record is not None:
        # Live: the in-memory record is the newest full state of this run.
        with record.lock:
            record.result = illustrated.model_copy(deep=True)
            record.progress.updated_at = time.time()
        saved = _persist(_record_of(session_id, record))
    else:
        stored = get_store_run(session_id)
        saved = True
        if stored is not None:
            stored.output = illustrated.model_dump(mode="json")
            stored.finished_at = time.time()
            saved = _persist(stored)
    if not saved:
        illustrated.notices.append(_saved_locally_notice())
    return illustrated


# --- execution --------------------------------------------------------------

def _execute(session_id: str, work: Callable[[EventSink, str], AgentOutput]) -> None:
    """Worker body: do the work, recording progress and the outcome.

    `work` stays opaque — a first run, a redraft, either chained into images
    or not — `_execute` hands it the event sink and the session_id and does
    not care what it does with them; no image-specific code lives here.
    """
    record = _get(session_id)
    if record is None:  # evicted before it ever started
        return

    _update(record, state=JobState.running, stage="fetch", message="fetching source")
    try:
        # One Langfuse trace per job (a no-op without keys). It opens HERE, on
        # the worker thread, so every LLM call the work makes nests under it.
        with telemetry.job_trace(
            session_id, record.progress.kind.value, record.request, user_id=record.owner_id
        ):
            output = work(lambda event: _on_event(record, event), session_id)
    except Exception as err:  # a crash is a result, not an exception to lose
        output = AgentOutput(
            status=Status.failed,
            notices=[
                Notice(
                    code=NoticeCode.fetch_error,
                    message=f"the run failed: {err}",
                )
            ],
        )
        state = JobState.failed
    else:
        state = JobState.done

    output.session_id = session_id
    with record.lock:
        record.result = output
        record.progress.state = state
        record.progress.stage = "done"
        record.progress.steps_done = record.progress.steps_total
        record.progress.updated_at = time.time()
        record.progress.elapsed_s = round(
            record.progress.updated_at - record.progress.started_at, 1
        )
        record.progress.result_available = True
        record.progress.message = _finished_message(record.progress.kind, state)
    _log_progress(record, "done", record.progress.message)
    if not _persist(_record_of(session_id, record)):
        with record.lock:
            record.result.notices.append(_saved_locally_notice())
    telemetry.record_quality(session_id, output)


def _finished_message(kind: JobKind, state: JobState) -> str:
    """The status line a job ends on.

    It used to be the bare word "done", which polls right past a human: it sat
    in the same slot as "draft:xhs" and read like one more stage going by. A
    finished job says it is finished, says which kind it was, and says what to
    call next — the caller is the only one who can pass that on.
    """
    if state is not JobState.done:
        return "failed — see the notices on the result"
    subject = "redraft" if kind is JobKind.redraft else "draft"
    return f"the {subject} is finished — call `job_result` for it"


def _on_event(record: _JobRecord, event: ProgressEvent) -> None:
    """Fold one pipeline milestone into the job's progress and partial output."""
    with record.lock:
        progress = record.progress
        progress.stage = event.stage
        progress.steps_done = min(progress.steps_done + 1, progress.steps_total)
        progress.updated_at = time.time()
        progress.elapsed_s = round(progress.updated_at - progress.started_at, 1)
        if event.message:
            progress.message = event.message

        if event.ledger:
            record.partial.claim_ledger = list(event.ledger)
            record.partial.status = Status.running
        if event.draft is not None:
            record.partial.platform_outputs.append(event.draft)
            record.partial.overreach_flags.extend(event.flags)
            platform = event.draft.platform
            if platform not in progress.platforms_ready:
                progress.platforms_ready.append(platform)
        progress.result_available = bool(
            record.partial.platform_outputs or record.partial.claim_ledger
        )
        if event.card:
            record.card = dict(event.card)
    _log_progress(record, event.stage, event.message)


def _update(record: _JobRecord, **fields) -> None:
    """Set progress fields under the record's lock."""
    with record.lock:
        for name, value in fields.items():
            setattr(record.progress, name, value)
        record.progress.updated_at = time.time()
    if "stage" in fields:
        _log_progress(record, fields["stage"], fields.get("message", ""))


def _log_progress(record: _JobRecord, stage: str, message: str) -> None:
    """Record one step with its time since start — what the demo replay plays."""
    with record.lock:
        t = round(max(0.0, time.time() - record.progress.started_at), 2)
        record.progress_log.append({"stage": stage, "message": message or "", "t": t})


# --- registry helpers -------------------------------------------------------

def _get(session_id: str) -> _JobRecord | None:
    with _LOCK:
        return _JOBS.get(session_id)


def _evict_locked() -> None:
    """Drop expired and surplus records. Caller must hold `_LOCK`.

    Only jobs that have finished are evicted — an in-flight run is never
    dropped out from under its worker — and their results remain on disk.
    """
    cutoff = time.time() - _TTL_S
    finished = [
        (sid, rec)
        for sid, rec in _JOBS.items()
        if rec.progress.state in (JobState.done, JobState.failed)
    ]
    for sid, rec in finished:
        if rec.progress.started_at < cutoff:
            _JOBS.pop(sid, None)

    surplus = len(_JOBS) - _MAX_JOBS + 1  # +1: making room for the incoming job
    if surplus <= 0:
        return
    oldest_first = sorted(
        (
            (sid, rec)
            for sid, rec in _JOBS.items()
            if rec.progress.state in (JobState.done, JobState.failed)
        ),
        key=lambda item: item[1].progress.started_at,
    )
    for sid, _rec in oldest_first[:surplus]:
        _JOBS.pop(sid, None)


def _lost_message(session_id: str) -> str:
    """Explain WHY an id is unknown — the two cases need different fixes."""
    if not session_id.startswith(f"j_{_INSTANCE}_"):
        return (
            "No such job here: this session_id was issued by a different server "
            "instance (or before a restart). Nothing is polling-recoverable — "
            "call `generate` again."
        )
    return (
        "No such job: it expired from the registry, or the server restarted "
        "while it was still running. Call `generate` again."
    )


# --- persistence ------------------------------------------------------------

def get_store_run(session_id: str) -> RunRecord | None:
    """The stored row for a run, or None (unknown id, or the store is down)."""
    if not is_safe_session_id(session_id):
        return None
    try:
        return get_store().get_run(session_id)
    except StoreUnavailable:
        return None


def _stored_output(session_id: str) -> AgentOutput | None:
    rec = get_store_run(session_id)
    if rec is None or rec.output is None:
        return None
    try:
        return AgentOutput.model_validate(rec.output)
    except Exception as err:  # a corrupt row is the same as a missing one
        _log.debug("job %s: unreadable stored output (%s)", session_id, err)
        return None


def _title_of(out: AgentOutput | None) -> str:
    for draft in (out.platform_outputs if out else []):
        for option in draft.title_options:
            if option.strip():
                return option.strip()
    return ""


def _record_of(session_id: str, record: _JobRecord) -> RunRecord:
    """The store row for a live job, as it stands right now."""
    with record.lock:
        inp = record.request
        out = record.result
        return RunRecord(
            session_id=session_id,
            user_id=record.owner_id,
            kind=record.progress.kind,
            parent_session_id=record.parent_session_id,
            status=out.status.value if out is not None else Status.running.value,
            title=_title_of(out),
            source=inp.source if inp is not None else "",
            language=inp.language.value if inp is not None else "",
            platforms=[p.value for p in inp.platforms] if inp is not None else [],
            request=inp.model_dump(mode="json") if inp is not None else None,
            output=out.model_dump(mode="json") if out is not None else None,
            card=dict(record.card) if record.card else None,
            progress=[dict(p) for p in record.progress_log],
            channel=record.channel,
            created_at=record.progress.started_at,
            finished_at=record.progress.updated_at if out is not None else None,
        )


def _persist(rec: RunRecord) -> bool:
    """Save a finished run; on an outage keep it in the outbox. True if saved."""
    try:
        get_store().save_run(rec)
        return True
    except StoreUnavailable as err:
        _log.warning("job %s: database unreachable at finish (%s)", rec.session_id, err)
        try:
            outbox.write(rec)
        except OSError as disk_err:
            _log.error("job %s: outbox write failed too (%s)", rec.session_id, disk_err)
        return False


def _saved_locally_notice() -> Notice:
    return Notice(
        code=NoticeCode.saved_locally,
        message=(
            "Saved on this server only — it will be added to your history when the "
            "database is reachable again."
        ),
    )


def read_request(session_id: str) -> AgentInput | None:
    """The request behind a run, or None when it was never recorded."""
    record = _get(session_id)
    if record is not None and record.request is not None:
        return record.request.model_copy(deep=True)
    rec = get_store_run(session_id)
    if rec is None or not rec.request:
        return None
    try:
        return AgentInput.model_validate(rec.request)
    except Exception as err:
        _log.debug("job %s: unreadable stored request (%s)", session_id, err)
        return None


def read_card(session_id: str) -> dict | None:
    """The source card behind a run, or None when it was never recorded.

    A run with no card is normal — a caller without one redrafts the slow way,
    from the source.
    """
    record = _get(session_id)
    if record is not None:
        with record.lock:
            if record.card:
                return dict(record.card)
    rec = get_store_run(session_id)
    return dict(rec.card) if rec is not None and isinstance(rec.card, dict) and rec.card else None


def run_meta(session_id: str) -> RunMeta | None:
    """Owner, sample flag and kind of a run — live registry first, then the store."""
    record = _get(session_id)
    if record is not None:
        # The admin may mark a run as a sample while it is still in the live
        # registry; that flag lives only in the store.
        stored = get_store_run(session_id)
        return RunMeta(
            owner_id=record.owner_id,
            is_sample=bool(stored and stored.is_sample),
            kind=record.progress.kind,
        )
    rec = get_store_run(session_id)
    if rec is None:
        return None
    return RunMeta(owner_id=rec.user_id, is_sample=rec.is_sample, kind=rec.kind)


def progress_of(session_id: str) -> list[dict]:
    """The steps a run went through, with seconds since start ([] if unknown)."""
    record = _get(session_id)
    if record is not None:
        with record.lock:
            return [dict(p) for p in record.progress_log]
    rec = get_store_run(session_id)
    return [dict(p) for p in rec.progress] if rec is not None else []


__all__ = [
    "start", "start_redraft", "wait", "status", "result", "read_request",
    "read_card", "run_meta", "progress_of", "RunMeta", "Platform", "illustrate_session",
]
