# Database and User Accounts Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Give SciComAgent Supabase-backed accounts (admin / member / demo guest), per-user durable storage of runs,
reviews, conversations and images, server-side spending limits, and a free featured-sample replay for the demo.

**Architecture:** A `Store` protocol in `backend/api/store.py` with a `MemoryStore` (tests, no network) and a
`SupabaseStore` (supabase-py, service-role key). `api/jobs.py` keeps its in-process registry for live jobs but persists
through the store instead of the disk mirror; an outbox catches writes while Supabase is down. A JWT middleware in
`backend/webui/auth.py` replaces the shared access key; the browser signs in with supabase-js. Ownership and quotas are
business logic in `api/` (`ownership.py`, `quota.py`); `webui/` and `mcp_server/` only marshal.

**Tech Stack:** Python 3.13, Starlette, pydantic 2, `supabase` (supabase-py v2), `pyjwt[crypto]`, Supabase
Postgres/Auth/Storage with SQL migrations (Supabase CLI layout), plain JS frontend with `@supabase/supabase-js@2.45.4`
from jsDelivr, Cloudflare Turnstile, GitHub Actions.

**Spec:** `docs/superpowers/specs/2026-11-09-database-and-accounts-design.md`

## Global Constraints

- All commands run in `backend/`: tests `uv run pytest -q --ignore=tests/faithfulness`, lint `uv run ruff check .`.
- Unit tests never touch the network: the autouse fixture installs `MemoryStore` and a fake token verifier.
- `api/` must never import `webui` or `mcp_server`; routes stay thin.
- One database for all users; every user-owned row carries `user_id`.
- Roles: `admin`, `member`, `demo`, plus `pending` (see Decisions). Admin has no quota.
- Quota defaults: member 20 runs / 10 images / 200 calls per day (UTC); demo guest 2 runs / 2 images / 30 calls in
  total; global demo cap 20 runs / 10 images / 300 calls per day; editable by admin.
- `UsageKind`: `run` (run + redraft), `image` (each image actually generated), `call` (converse, revise, recheck,
  `/api/agent`, MCP `check_draft` / `extract_ledger`). `/api/settings/verify` is admin-only and uncounted.
- A run for someone else's `session_id` answers 404, never 403.
- Admin may read every run but act (redraft, converse, review, illustrate) only on their own.
- Supabase failures are never silent: refused before a run (pre-flight), outbox after a run.
- Guest cleanup: anonymous `demo` users older than 7 days, with all their data; never sample runs.
- Replay target length ~18 s with a "Skip to result" button; no model call.
- No key value ever reaches the browser. Tokens never appear in URLs or logs.
- Commits: no `Co-Authored-By` trailer (owner's standing rule).

## Decisions made while planning (owner: please check)

1. **Service-role key for all backend DB access; ownership enforced in `api/ownership.py`.** The spec preferred
   user-JWT reads so RLS also guards the backend; that doubles the client plumbing for every read. RLS policies are
   still created (they guard any direct browser access to the database) and tested in Task 13; backend isolation is
   proven by route tests. Flagged as a deviation.
2. **Invite-only without disabling sign-up.** Supabase's "disable sign-ups" switch also blocks anonymous sign-in, so it
   stays on. Instead, the `handle_new_user` trigger gives `member` only to users with `auth.users.invited_at` set,
   `demo` to anonymous users, and `pending` (no access, no quota) to anyone else. The owner's account is promoted to
   `admin` once by SQL.
3. **Images authenticate with an HttpOnly cookie.** After sign-in and each token refresh the frontend calls
   `POST /api/auth/session` with its bearer token; the backend sets `scicom_session` (same-site, HttpOnly, expires with
   the token). The middleware accepts `Authorization: Bearer` or that cookie. `<img>` needs nothing extra.
4. Rendering still writes images to local disk (`api/assets.py` is unchanged); finished images are then uploaded to
   Storage at `images/<user_id>/<session_id>/<file>`. `/images/...` serves the local file if present, else redirects
   to a 5-minute signed URL.
5. Uploaded PDFs are stored at `uploads/<user_id>/<name>` and also kept locally; `api/uploads.ensure_local` downloads
   one back if the local copy is gone (redeploy) before a redraft reads it.
6. Recorded progress per run is `[{stage, message, t}]` (`t` = seconds since start), not the partial payloads; the
   replay plays stages, then loads the finished result.

## Review Focus

1. **A job thread finishing after its owner's token has expired** → the result is still saved under the right
   user (job writes carry `owner_id` captured at submit, never read from a request). Test in Task 4.
2. **Two browser tabs (or two guests) racing the last unit of quota** → at most one run starts beyond the limit; the
   check-and-charge is one store call (`try_charge`). Test in Task 6.
3. **A `session_id` from before this change** (no owner, only on disk in someone's checkout) → 404 to non-admins, not a
   crash; visible to admin only after import. Test in Task 5.
4. **Supabase reachable but slow/timeouting mid-flush** → an outbox file is deleted only after a confirmed write; a
   half-flushed outbox resumes next time without duplicates (upsert by `session_id`). Test in Task 8.
5. **Featured sample unset or deleted when a guest hits the limit** → a friendly refusal with no replay, never an
   empty or broken board. Test in Task 6 (backend) and Task 11 (frontend smoke).

---

### Task 1: Store protocol, records, and MemoryStore

**Files:**
- Create: `backend/api/identity.py`, `backend/api/store.py`, `backend/api/store_memory.py`
- Modify: `backend/tests/conftest.py` (add autouse `memory_store` fixture)
- Test: `backend/tests/test_store_memory.py`

**Interfaces:**
- Produces (`api/identity.py`):
  - `class Role(str, Enum): admin, member, demo, pending`
  - `@dataclass(frozen=True) class User: id: str; email: str; role: Role; is_anonymous: bool = False`
- Produces (`api/store.py`):
  - `class StoreUnavailable(Exception)`
  - `class UsageKind(str, Enum): run, image, call`
  - pydantic `RunRecord`: `session_id: str, user_id: str, kind: JobKind, parent_session_id: str | None, status: str,
    title: str, source: str, language: str, platforms: list[str], request: dict | None, output: dict | None,
    card: dict | None, progress: list[dict], channel: Literal["board","mcp"], is_sample: bool,
    created_at: float, finished_at: float | None`
  - pydantic `Profile`: `id, email, role: Role, is_anonymous: bool, daily_runs: int | None, daily_images: int | None,
    daily_calls: int | None, created_at: float` (None = role default)
  - pydantic `ReviewRecord`: `session_id, user_id, platform: str, decisions: dict, text: str, updated_at: float`
  - `class Store(Protocol)` with:
    `ping() -> None`; `save_run(rec: RunRecord) -> None` (upsert by session_id);
    `get_run(session_id: str) -> RunRecord | None`;
    `list_runs(user_id: str | None, limit: int, samples: bool = False) -> list[RunRecord]` (newest first; `user_id=None`
    = all users; `samples=True` = only `is_sample`);
    `set_sample(session_id: str, is_sample: bool) -> None`;
    `save_review(rec: ReviewRecord) -> None`; `get_reviews(session_id: str) -> list[ReviewRecord]`;
    `save_conversation(session_id: str, user_id: str, messages: list[dict]) -> None`;
    `get_conversation(session_id: str) -> list[dict] | None`;
    `save_feedback(session_id: str, user_id: str, payload: dict) -> None`;
    `try_charge(user_id: str, kind: UsageKind, n: int, limit: int | None, since: float, session_id: str | None,
    demo_cap: int | None = None, cap_since: float | None = None) -> bool` (atomically: count the user's `kind` usage
    since `since` and, when `demo_cap` is given, all demo users' `kind` usage since `cap_since`; if either count + n
    exceeds its non-None limit, record nothing and return False; else record n events);
    `usage_since(user_id: str | None, since: float, demo_only: bool = False) -> dict[UsageKind, int]`;
    `get_profile(user_id: str) -> Profile | None`; `list_profiles() -> list[Profile]`;
    `update_profile(user_id: str, **fields) -> Profile`;
    `read_app_settings() -> dict`; `write_app_settings(values: dict) -> None` (merge);
    `put_object(bucket: str, path: str, data: bytes, content_type: str) -> None`;
    `get_object(bucket: str, path: str) -> bytes | None`; `signed_url(bucket: str, path: str, ttl_s: int) -> str`;
    `stale_guests(older_than: float) -> list[str]`; `delete_user(user_id: str) -> None` (rows + objects; keeps
    `is_sample` runs).
  - `get_store() -> Store`, `set_store(store: Store) -> None` (module-level; `get_store` builds from env
    `SCICOM_STORE=supabase|memory`, default `supabase` when `SUPABASE_URL` is set, else `memory`).

- [ ] **Step 1: Write failing tests** in `test_store_memory.py`:
  `test_save_and_get_run_roundtrip`, `test_list_runs_filters_by_user_and_orders_newest_first`,
  `test_list_runs_samples_only`, `test_try_charge_refuses_past_limit_and_records_nothing`
  (limit 2: charge 1 → True, charge 2 → False, `usage_since(...)[UsageKind.run] == 1`),
  `test_try_charge_demo_cap_counts_all_demo_users`, `test_delete_user_keeps_sample_runs`,
  `test_unavailable_store_raises` (`MemoryStore(down=True).save_run(...)` raises `StoreUnavailable`).
- [ ] **Step 2: Run** `uv run pytest tests/test_store_memory.py -q` → FAIL (import error).
- [ ] **Step 3: Implement** the modules above. `MemoryStore(down: bool = False)` holds dicts under one `threading.Lock`
  (that lock is what makes `try_charge` atomic); `down` is a public attribute tests flip.
- [ ] **Step 4: Add autouse fixture** `memory_store` in `conftest.py` that does `set_store(MemoryStore())`, yields it,
  and restores the previous store.
- [ ] **Step 5: Run** the new tests → PASS; full suite → PASS.
- [ ] **Step 6: Commit** `feat(store): Store protocol, records and in-memory store`.

### Task 2: Schema migration (tables, trigger, RLS, buckets)

**Files:**
- Create: `backend/supabase/config.toml` (from `supabase init`), `backend/supabase/migrations/20261109000000_accounts.sql`,
  `backend/supabase/README.md` (how to link dev/prod and `supabase db push`)

**Interfaces:**
- Produces tables matching Task 1 records: `profiles`, `runs`, `reviews` (pk `session_id, platform`),
  `conversations` (pk `session_id`), `feedback`, `usage_events` (`user_id, kind, n, session_id, is_demo, created_at`),
  `app_settings` (single row, `id = 1`, `values jsonb`). Private buckets `images`, `uploads`.
- SQL function `public.try_charge(p_user uuid, p_kind text, p_n int, p_limit int, p_since timestamptz,
  p_session text, p_demo_cap int, p_cap_since timestamptz) returns boolean` — does the check and insert in one statement under
  `pg_advisory_xact_lock(hashtext(p_kind))` so concurrent calls serialize. Used by `SupabaseStore.try_charge`.

- [ ] **Step 1: Write the migration.** Trigger `handle_new_user` after insert on `auth.users`: role = `demo` if
  `new.is_anonymous`, `member` if `new.invited_at is not null`, else `pending`. RLS on every table: select/insert/update
  where `user_id = auth.uid()`; runs also selectable when `is_sample`; admin select-all via
  `exists (select 1 from profiles where id = auth.uid() and role = 'admin')`; `profiles`: users select own row, no
  user update. Storage policies: object name's first folder = `auth.uid()::text`. Grant `try_charge` to
  `service_role` only.
- [ ] **Step 2: Verify** with the Supabase CLI against a local stack: `supabase start && supabase db reset` → applies
  cleanly. (Owner action if Docker is unavailable: apply to `scicom-dev` with `supabase db push`.)
- [ ] **Step 3: Commit** `feat(db): initial accounts schema, RLS and buckets`.

### Task 3: SupabaseStore

**Files:**
- Create: `backend/api/store_supabase.py`
- Modify: `backend/pyproject.toml` (add `supabase>=2.10`, `pyjwt[crypto]>=2.9`), `backend/.env.example`
- Test: `backend/tests/test_store_supabase.py` (marked `supabase`, skipped unless `SUPABASE_TEST_URL` set),
  `backend/pyproject.toml` `[tool.pytest.ini_options] markers` + `addopts = "-m 'not supabase'"`

**Interfaces:**
- Consumes: Task 1 `Store`, records; Task 2 tables and `try_charge` RPC.
- Produces: `SupabaseStore(url: str, service_key: str, timeout_s: float = 10)`; every network failure
  (`httpx` errors, 5xx, timeouts) re-raised as `StoreUnavailable`.

- [ ] **Step 1: Write the integration tests**: run the same scenarios as Task 1's tests against the dev project
  (parametrize a shared helper module `tests/store_contract.py` used by both test files, so both stores obey one contract).
- [ ] **Step 2: Implement** with `supabase.create_client`; timestamps stored as `timestamptz`, converted to epoch
  floats on read.
- [ ] **Step 3: `.env.example`** gains `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`,
  `SCICOM_ENV=dev`, `SCICOM_MCP_USER_ID`, `TURNSTILE_SITE_KEY`, and loses `SCICOM_ACCESS_KEY` if listed.
- [ ] **Step 4: Run** `uv run pytest -q -m supabase tests/test_store_supabase.py` with dev creds → PASS; default suite →
  PASS (supabase tests deselected).
- [ ] **Step 5: Commit** `feat(store): Supabase-backed store`.

### Task 4: Jobs persist through the store (owner, progress, outbox)

**Files:**
- Create: `backend/api/outbox.py`
- Modify: `backend/api/jobs.py`, `backend/api/schema.py` (NoticeCode `saved_locally`, `store_unavailable`,
  `quota_exceeded`), `backend/api/telemetry.py` (`job_trace(..., user_id: str | None = None)` → Langfuse user id),
  `backend/tests/conftest.py` (drop the mirror redirects; redirect `outbox._OUTBOX_DIR`)
- Test: `backend/tests/test_jobs.py` (update), `backend/tests/test_outbox.py`

**Interfaces:**
- Consumes: Task 1 `get_store`, `RunRecord`, `User`, `StoreUnavailable`.
- Produces (`api/jobs.py`):
  - `start(inp: AgentInput, owner: User, channel: str = "board") -> str`
  - `start_redraft(session_id, changes, allow_restate=False, *, owner: User, channel: str = "board") -> str`
  - `illustrate_session(session_id, images, force=False, *, owner: User) -> AgentOutput`
  - `@dataclass class RunMeta: owner_id: str; is_sample: bool; kind: JobKind`
  - `run_meta(session_id: str) -> RunMeta | None` (live registry first, then store)
  - `read_request`, `read_card` now read from the store record; `result`/`status` fall back to the store.
  - `progress_of(session_id: str) -> list[dict]`
  - Removed: `jobs_dir`, `_mirror_*`, `_write_request`, `_write_card`.
- Produces (`api/outbox.py`): `write(rec: RunRecord) -> Path`, `flush(store: Store) -> int` (files written),
  `_OUTBOX_DIR = outputs/outbox`.

- [ ] **Step 1: Write failing tests**: `test_start_saves_running_record_with_owner`,
  `test_finished_run_saved_with_output_card_and_progress` (progress is a list of `{stage, message, t}` with
  non-decreasing `t`), `test_result_falls_back_to_store_after_registry_eviction`,
  `test_owner_is_captured_at_submit` (owner passed to `start`, store record `user_id` equals it even when the job
  finishes after the caller is gone — Review Focus 1),
  `test_store_down_at_finish_writes_outbox_and_adds_saved_locally_notice`,
  `test_flush_writes_then_deletes`, `test_flush_keeps_file_when_store_still_down` (Review Focus 4),
  `test_flush_is_idempotent` (flush twice after a crash between write and delete → one record).
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** `_JobRecord` gains `owner_id`, `channel`, `progress_log: list[dict]`. `_submit` saves the
  initial record (status `running`); if that save raises `StoreUnavailable`, `_submit` raises it (pre-flight — the run
  does not start). `_on_event` appends `{stage, message, t}` and stores the card on the in-memory record.
  `_execute` saves the final record; on `StoreUnavailable` → `outbox.write` + `Notice(code=saved_locally, message="Saved
  on this server only — it will be added to your history when the database is reachable again.")`.
- [ ] **Step 4: Update** existing `test_jobs.py` / `test_pipeline.py` callers to pass `owner=` (a `member` fixture
  user in `conftest.py`: `member_user`, `other_user`, `admin_user`, `demo_user`).
- [ ] **Step 5: Run** full suite → PASS.
- [ ] **Step 6: Commit** `feat(jobs): persist runs to the store with owner, progress and outbox`.

### Task 5: Ownership, history over the store, legacy-safe reads

**Files:**
- Create: `backend/api/ownership.py`
- Modify: `backend/api/history.py`
- Test: `backend/tests/test_ownership.py`, `backend/tests/test_history.py` (rewrite)

**Interfaces:**
- Consumes: `User`, `RunMeta`, `jobs.run_meta`, `get_store().list_runs`.
- Produces: `can_read(user: User, meta: RunMeta | None) -> bool` (owner, admin, or `is_sample`; False for None);
  `can_act(user: User, meta: RunMeta | None) -> bool` (owner only; `pending` never);
  `history.list_runs(user: User, limit: int = 50, everyone: bool = False) -> list[HistoryEntry]`
  (`everyone` honoured only for admin); `history.list_samples(limit: int = 20) -> list[HistoryEntry]`.
  `HistoryEntry` gains `is_sample: bool = False`, `owner_email: str = ""` (filled for admin only).

- [ ] **Step 1: Failing tests**: `test_member_cannot_read_others_run`, `test_admin_reads_but_cannot_act_on_others_run`,
  `test_everyone_reads_samples_nobody_else_acts`, `test_unknown_session_is_unreadable` (meta None → False — Review
  Focus 3), `test_pending_user_cannot_act`, `test_history_lists_only_own_runs_newest_first`,
  `test_admin_history_everyone_includes_owner_email`, `test_list_samples`.
- [ ] **Step 2–4: Run → FAIL, implement, run → PASS.**
- [ ] **Step 5: Commit** `feat(access): run ownership rules and per-user history`.

### Task 6: Quotas and featured sample

**Files:**
- Create: `backend/api/quota.py`
- Test: `backend/tests/test_quota.py`

**Interfaces:**
- Consumes: `User`, `Role`, `UsageKind`, `get_store().try_charge/get_profile/read_app_settings`.
- Produces:
  - `DEFAULTS: dict[Role, dict[UsageKind, int | None]]` = member `{run: 20, image: 10, call: 200}`, demo
    `{run: 2, image: 2, call: 30}`, admin all None, pending all 0.
  - `DEMO_CAP_DEFAULT = {run: 20, image: 10, call: 300}` (overridable via `app_settings["demo_cap"]`).
  - `@dataclass class QuotaRefusal(Exception): kind: UsageKind; message: str; featured_sample: str | None`
  - `charge(user: User, kind: UsageKind, n: int = 1, session_id: str | None = None) -> None` — raises
    `QuotaRefusal`; members/admin windows start 00:00 UTC today; demo guests' window is all time (`since=0`) with the
    demo cap window 00:00 UTC.
  - `featured_sample() -> str | None` — `app_settings["featured_sample_session_id"]` if that run still exists and is a
    sample, else None.
  - `limits_for(user: User) -> dict[UsageKind, int | None]` (profile override, else default);
    `usage_today(user: User) -> dict[UsageKind, int]`.
  - Messages (exact copy): run → "You've used today's runs. Here's a finished example while you wait." (en) /
    "今天的生成次数已用完。先看看这个已完成的示例吧。" (zh) — the route picks by `Accept-Language`; the refusal carries both
    as `message_en` / `message_zh`.

- [ ] **Step 1: Failing tests**: `test_member_refused_after_20_runs`, `test_admin_never_refused`,
  `test_pending_always_refused`, `test_guest_limit_is_lifetime_not_daily`, `test_global_demo_cap_refuses_fresh_guest`,
  `test_refusal_carries_featured_sample`, `test_featured_sample_none_when_unset_or_deleted` (Review Focus 5),
  `test_concurrent_charges_never_exceed_limit` (20 threads × `charge` against limit 3 → exactly 3 succeed — Review
  Focus 2), `test_profile_override_beats_default`.
- [ ] **Step 2–4: Run → FAIL, implement, run → PASS.**
- [ ] **Step 5: Commit** `feat(quota): per-role limits, global demo cap and featured sample`.

### Task 7: Auth middleware and identity from tokens

**Files:**
- Create: `backend/webui/auth.py`
- Modify: `backend/api/identity.py` (token verification), `backend/webui/app.py` (middleware, `/static/config.js`
  serves Supabase URL/anon key/Turnstile key from env locally), delete `backend/webui/access.py`,
  `backend/tests/test_access.py`
- Test: `backend/tests/test_auth.py`

**Interfaces:**
- Produces (`api/identity.py`): `verify_token(token: str) -> dict` (claims; JWKS from
  `{SUPABASE_URL}/auth/v1/.well-known/jwks.json` via `jwt.PyJWKClient`, audience `authenticated`; raises
  `InvalidToken`), `set_verifier(fn: Callable[[str], dict] | None)` for tests,
  `user_from_token(token: str) -> User` (claims `sub`, `email`, `is_anonymous` + `get_store().get_profile`; missing
  profile → `pending`).
- Produces (`webui/auth.py`): `middleware() -> list[Middleware]` (CORS with `allow_headers=["Content-Type",
  "Authorization"]`, credentials on, origins from `SCICOM_FRONTEND_ORIGINS`, then `_Auth`); `current_user(request)
  -> User` (from `request.scope["user"]`);
  routes `POST /api/auth/session` (bearer → sets `scicom_session` cookie, HttpOnly, SameSite=Lax, Secure on https,
  max-age = token exp − now) and `POST /api/auth/logout` (clears it).
  Open paths: `/`, `/board`, `/static/*`, `/api/strings`, `/api/auth/session`, `/health`.
- `conftest.py`: autouse `set_verifier` mapping `"tok-member"`, `"tok-other"`, `"tok-admin"`, `"tok-demo"`,
  `"tok-pending"` to claims; seeds matching profiles in the memory store; fixture `client_as(role) -> TestClient`
  with the bearer header preset.

- [ ] **Step 1: Failing tests**: `test_api_without_token_is_401`, `test_bad_token_is_401`,
  `test_bearer_token_sets_user`, `test_session_cookie_authenticates_images`, `test_cookie_is_httponly_and_expires_with_token`,
  `test_open_paths_need_no_token`, `test_token_never_logged` (caplog contains no `tok-`), `test_cors_allows_authorization_header`.
- [ ] **Step 2–4: Run → FAIL, implement, run → PASS.**
- [ ] **Step 5: Commit** `feat(auth): Supabase JWT middleware replaces the shared access key`.

### Task 8: Routes become per-user

**Files:**
- Modify: `backend/webui/app.py`, `backend/api/jobs.py` (image charging, `upload_images` call),
  `backend/tests/test_webui.py` (use `client_as`)
- Create: `backend/api/uploads.py`, `backend/api/run_assets.py`
- Test: `backend/tests/test_webui_accounts.py`

**Interfaces:**
- Consumes: Tasks 4–7.
- Produces (`api/uploads.py`): `store_upload(user: User, name: str, data: bytes) -> Path` (local + Storage);
  `ensure_local(source: str, user_id: str) -> str`.
- Produces (`api/run_assets.py`): `upload_images(session_id: str, user_id: str, out: AgentOutput) -> None` (called by
  `jobs._execute` and `illustrate_session` after images exist; failures logged, never fatal);
  `image_location(session_id: str, file: str) -> tuple[Literal["file","url"], str]`.
- Route behaviour:
  - `generate`, `redraft`, `revise`, `recheck`, `converse`, `agent`: `quota.charge` first (`run` for generate/redraft,
    `call` otherwise); `QuotaRefusal` → 429 `{"error", "code": "quota_exceeded", "message_en", "message_zh",
    "featured_sample"}`; `StoreUnavailable` on pre-flight → 503 `{"error": "The database is unreachable, so nothing was
    started and nothing was charged. Try again in a minute.", "code": "store_unavailable"}`.
    Images are charged by the job, not the route: `jobs._chain_images` and `illustrate_session` call
    `quota.charge(owner, UsageKind.image, n)` for the n images about to be generated; a refusal skips images with an
    `image_error` notice carrying the refusal message, and the draft still stands.
  - `job_status`, `job_result`: `can_read` else 404. `redraft`, `revise`, `converse`, `illustrate`: `can_act` else 404.
  - `history`: own runs; `?everyone=1` for admin; response adds `samples: [...]`.
  - `save`: writes `ReviewRecord` per platform (body adds `decisions`), still returns the plain text for download;
    `outputs/reviews/` no longer written. New `GET /api/run/{session_id}/review`.
  - New `POST /api/conversation` `{session_id, messages}` (own runs) and `GET /api/run/{session_id}/conversation`.
    Store down → 503 with `code: "store_unavailable"` (frontend shows "Not saved — retry").
  - `feedback`: also `store.save_feedback`.
  - New `GET /api/run/{session_id}/progress` → `{progress: [...]}` (`can_read`).
  - New `GET /api/me` → `{id, email, role, is_anonymous, limits, usage_today, featured_sample}`.
  - `/images/{session_id}/{file}`: `can_read` else 404; local file → `FileResponse`; else 307 to signed URL (300 s).
  - Settings writes and `/api/settings/verify`: admin only (404 otherwise). `/api/settings` read: everyone, `keys`
    stays booleans.
  - Startup: `outbox.flush` once, then every 300 s in a daemon thread.

- [ ] **Step 1: Failing tests** (`test_webui_accounts.py`): `test_generate_records_owner`,
  `test_other_members_result_is_404`, `test_admin_can_read_but_redraft_is_404`, `test_quota_refusal_is_429_with_featured_sample`,
  `test_store_down_preflight_is_503_and_nothing_charged`, `test_history_is_per_user_and_includes_samples`,
  `test_save_review_roundtrip`, `test_conversation_roundtrip`, `test_conversation_save_store_down_is_503`,
  `test_progress_route_returns_recorded_steps`, `test_image_of_other_user_is_404`,
  `test_image_falls_back_to_signed_url`, `test_settings_write_is_admin_only`, `test_me_reports_usage`,
  `test_image_quota_refusal_keeps_draft`.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement**; update existing `test_webui.py` to use `client_as("member")`.
- [ ] **Step 4: Run** full suite → PASS.
- [ ] **Step 5: Commit** `feat(webui): per-user routes, quotas, reviews, conversations and images`.

### Task 9: Settings and admin API in the store

**Files:**
- Modify: `backend/api/settings.py`, `backend/api/config_loader.py`, `backend/webui/app.py`
- Create: `backend/api/admin.py`
- Test: `backend/tests/test_settings.py` (extend), `backend/tests/test_admin.py`

**Interfaces:**
- Produces (`config_loader`): `set_overlay(values: dict) -> None` — merged over the YAML in `_load_config` (overlay wins),
  cache dropped. App startup and every settings write call `set_overlay(get_store().read_app_settings())`.
- `settings.write_models` / `write_search_sources` write `app_settings` when the store is Supabase, YAML when memory
  (local dev without Supabase keeps working for tests).
- Produces (`api/admin.py`): `list_users() -> list[dict]` (profile + limits + usage today);
  `update_user(user_id: str, role: Role | None, limits: dict[UsageKind, int | None] | None) -> Profile`
  (cannot demote the last admin → `ValueError`); `set_sample(session_id: str, sample: bool, featured: bool) -> None`
  (featured implies sample; unsampling the featured run clears `featured_sample_session_id`);
  `get_demo_cap() / set_demo_cap(values: dict[UsageKind, int]) -> dict`.
- Routes (admin only, else 404): `GET /api/admin/users`, `POST /api/admin/users/{user_id}`,
  `POST /api/admin/samples`, `GET|POST /api/admin/demo-cap`.

- [ ] **Step 1: Failing tests**: `test_overlay_beats_yaml`, `test_models_write_goes_to_app_settings`,
  `test_cannot_demote_last_admin`, `test_featured_implies_sample`, `test_unsample_featured_clears_featured`,
  `test_admin_routes_404_for_member`, `test_list_users_includes_usage`.
- [ ] **Step 2–4: Run → FAIL, implement, run → PASS.**
- [ ] **Step 5: Commit** `feat(admin): settings in the database, user limits and sample runs`.

### Task 10: MCP path under a service user

**Files:**
- Modify: `backend/mcp_server/server.py`
- Test: `backend/tests/test_mcp_server.py` (extend)

**Interfaces:**
- Consumes: `jobs.start/start_redraft/illustrate_session(owner=)`, `jobs.run_meta`, `quota.charge`, `User`.
- Produces: `_mcp_user() -> User` from `SCICOM_MCP_USER_ID` + its profile (unset → tools that start work return a
  `failed` AgentOutput with notice "MCP is not configured with a service user (SCICOM_MCP_USER_ID)."). All job tools
  answer `unknown_session` / `lost` for any run whose `owner_id` is not the MCP user. `generate`/`redraft` charge `run`;
  `check_draft`/`extract_ledger` charge `call`; refusal → `failed` with a `quota_exceeded` notice. Runs carry
  `channel="mcp"`.

- [ ] **Step 1: Failing tests**: `test_mcp_generate_owned_by_service_user`, `test_mcp_cannot_read_board_users_run`,
  `test_mcp_quota_refusal_is_a_notice`, `test_mcp_without_service_user_fails_politely`.
- [ ] **Step 2–4: Run → FAIL, implement, run → PASS.**
- [ ] **Step 5: Commit** `feat(mcp): MCP runs owned by a service user and isolated`.

### Task 11: Frontend sign-in, guest demo and per-user board

**Files:**
- Create: `frontend/static/auth.js` (replaces `gate.js`), `frontend/static/replay.js`
- Modify: `frontend/static/config.js` (add `SCICOM_SUPABASE_URL`, `SCICOM_SUPABASE_ANON_KEY`,
  `SCICOM_TURNSTILE_SITE_KEY`), `frontend/index.html`, `frontend/board.html`, `frontend/static/board.js`,
  `frontend/static/front.js`, `frontend/static/i18n.js` / `backend/webui/i18n.json` (new strings), delete
  `frontend/static/gate.js`

**Interfaces:**
- Consumes: routes from Tasks 7–9.
- Produces (`auth.js`, globals): `SciAuth.ready(): Promise<{user, role}>` (resolves when signed in; otherwise shows the
  sign-in dialog), `SciAuth.token(): Promise<string>`, `SciAuth.signOut()`, `SciAuth.tryDemo(): Promise<void>`
  (Turnstile → `supabase.auth.signInAnonymously({options: {captchaToken}})`). On `SIGNED_IN` / `TOKEN_REFRESHED` it
  calls `POST /api/auth/session`. Dialog: email → magic link (`signInWithOtp({email, options: {shouldCreateUser: false}})`),
  bilingual, same visual style as the old gate.
- Produces (`replay.js`): `replayRun(steps: {stage, message, t}[], render: (step) => void, opts?: {targetMs?: number,
  minStepMs?: number, signal?: AbortSignal}): Promise<void>` — `targetMs` default 18000, `minStepMs` 400; step times
  scaled by `targetMs / last.t`, floored at `minStepMs`.
- Board changes: `api()` sends `Authorization: Bearer`; history rail gets a "Samples" section; ⚙ gains an admin-only
  "Users & limits" tab (users table, role/limit edits, demo cap, mark sample/featured on the open run); a 429
  `quota_exceeded` opens the featured sample: banner with the refusal message, `replayRun` through the existing progress
  UI, "Skip to result" button, then the result view. No featured sample → banner only (Review Focus 5). Conversation
  and review saves show "Not saved — retry" on 503. Landing page: "Try the demo" button + Turnstile widget.

- [ ] **Step 1: Run locally** (`uv run python -m webui.app` against dev) and verify by hand, recording a GIF with
  Claude in Chrome: magic-link sign-in; guest demo sign-in; generate; history shows own runs only (second browser
  profile as another user); guest past limit → featured replay with Skip; admin tab edits a limit; images load.
- [ ] **Step 2: Commit** `feat(frontend): Supabase sign-in, guest demo and featured replay`.

### Task 12: Legacy import and daily GitHub Action

**Files:**
- Create: `backend/scripts/import_legacy_runs.py`, `backend/scripts/supabase_daily.py`,
  `.github/workflows/supabase-daily.yml`
- Delete: `backend/scripts/prune_jobs.py`
- Test: `backend/tests/test_import_legacy.py`, `backend/tests/test_supabase_daily.py`

**Interfaces:**
- `import_legacy_runs.py`: `main(argv) -> int`; args `--target {dev,prod}` (must equal env `SCICOM_ENV`, else exit 2
  with a message), `--admin-email`, `--source outputs/` (default), `--apply` (default: report only). Function
  `import_runs(store: Store, source: Path, admin_id: str, apply: bool) -> ImportReport(found, imported, skipped,
  images)`; skips session_ids already in the store; only runs with a draft.
- `supabase_daily.py`: `main(argv) -> int`; `--project` repeated; for each: `store.ping()` then
  `cleanup(store, now, days=7) -> int` (deletes `stale_guests`). Workflow: cron `17 3 * * *` + `workflow_dispatch`,
  matrix over `prod` and `dev`, secrets `SUPABASE_{PROD,DEV}_URL`, `SUPABASE_{PROD,DEV}_SERVICE_ROLE_KEY`.

- [ ] **Step 1: Failing tests**: `test_import_reports_without_apply`, `test_import_is_idempotent`,
  `test_import_skips_runs_without_draft`, `test_import_refuses_target_mismatch`, `test_cleanup_deletes_old_guests_only`,
  `test_cleanup_keeps_sample_runs_of_deleted_guest`.
- [ ] **Step 2–4: Run → FAIL, implement, run → PASS.**
- [ ] **Step 5: Commit** `feat(ops): legacy history import and daily keep-alive/cleanup action`.

### Task 13: RLS tests and setup docs

**Files:**
- Create: `backend/tests/test_rls.py` (marked `supabase`)
- Modify: `README.md` (accounts, roles, env vars, Supabase setup, invite flow, promoting the admin), `backend/CLAUDE.md`
  (store/ownership rules), `agent.manifest.yaml` untouched

**Interfaces:**
- Consumes: Task 2 policies; dev project with two invited test users and one anonymous user.

- [ ] **Step 1: Write tests** using the anon key and real user sessions: `test_user_cannot_select_others_runs`,
  `test_user_can_select_samples`, `test_user_cannot_update_own_role`, `test_storage_other_folder_denied`,
  `test_uninvited_email_user_is_pending`.
- [ ] **Step 2: Run** `uv run pytest -q -m supabase tests/test_rls.py` with dev creds → PASS.
- [ ] **Step 3: Docs**, then **commit** `test(db): RLS policies; docs for accounts and Supabase setup`.

## Owner actions (not code)

1. Create Supabase projects `scicom-dev` and `scicom-prod`; enable email (magic link) and anonymous sign-in with
   Turnstile CAPTCHA; set site URL / redirect URLs (local `http://127.0.0.1:8080`, prod frontend).
2. Push the migration to both; invite yourself, then `update profiles set role='admin' where email='…'`.
3. Set env vars on Railway (prod) and in `backend/.env` (dev); GitHub secrets for the daily action.
4. Run the import against prod once; run "Attention Is All You Need" and mark it featured.
