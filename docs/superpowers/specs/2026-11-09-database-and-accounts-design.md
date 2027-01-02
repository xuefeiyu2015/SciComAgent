# Database and user accounts — design

Date: 2026-11-09 · Branch: `feat/database` · Status: draft for review

## Why

SciComAgent is a portfolio project. Its hosted version (frontend on Vercel, backend on Railway) is shown to
recruiters and used by the owner plus a few colleagues. Today it has:

- **No durable history.** `api/jobs.py` mirrors every run to `backend/outputs/jobs/*.json` (plus `requests/`, `cards/`),
  images go to `outputs/images/`, uploads to `outputs/uploads/`, reviewed posts to `outputs/reviews/`. On Railway that
  disk is wiped on redeploy, so hosted history is effectively temporary.
- **No users.** One shared access key (`SCICOM_ACCESS_KEY`, `webui/access.py`, `frontend/static/gate.js`) unlocks
  everything. Everyone sees one history and one set of settings; model/search settings are written to a shared
  `config/config.yaml` (also ephemeral on Railway).
- **Unsaved work.** Review decisions (accept/rewrite of flagged sentences) and the conversation are not persisted.

Goal of this round: real accounts, per-user durable storage, and spending limits — built in a way that is clean to
explain in an interview (auth, row-level security, quotas, migration from flat files) and well tested.

## Goals

1. Sign-in with Supabase Auth. Three roles: **admin** (the owner), **member** (invited colleagues), **demo** (shown to
   recruiters).
2. One Supabase Postgres database. Every user-owned row carries `user_id`; row-level security (RLS) makes the database
   itself refuse other users' rows. Admin may read everything (debugging).
3. Durable storage of: runs (request, output, source card, lineage of redrafts), review decisions, conversations,
   feedback, usage. Images and uploaded PDFs go to Supabase Storage.
4. Spending limits enforced **server-side, before a run starts**, per account, editable by admin.
5. All model calls use the owner's API keys, held only as Railway/local env vars. No one but admin can change model
   settings; nobody ever sees key values (the existing `key_status()` booleans remain).
6. Two Supabase projects: `dev` (laptop) and `prod` (Railway). Local runs talk to `dev`.
7. If Supabase is unreachable, fail loudly but never lose a finished run (local outbox, synced later).
8. A daily GitHub Action keeps the free-tier `prod` project from pausing and cleans up old demo data.
9. One-time import of existing JSON history into the database under the admin account.

## Non-goals (this round)

- Public self-sign-up, billing, teams/shared workspaces.
- Per-user API keys (everyone uses the owner's keys).
- Per-user MCP tokens. MCP callers keep working (see "MCP path").
- Exact per-run dollar cost in the app. Cost per user is read in Langfuse, filtered by the user tag this design adds.

## Anti-goals (would make this a failure even if it works)

- A silent fallback to local files that splits history across two places.
- Any path where one non-admin user can read another user's runs, images or uploads.
- A demo that a recruiter opens and finds paused, broken, or showing someone else's papers.
- Key values reaching the browser.

## Decisions made with the owner

- Supabase (Postgres + Auth + Storage). One database, not one per user.
- Roles admin / member / demo; the owner is admin with no quota.
- Colleagues use the owner's API keys; it is not production.
- Local runs connect to Supabase (a separate `dev` project), not a separate file mode.
- On Supabase failure: no silent fallback; outbox + loud notice instead.
- Keep-alive via a scheduled GitHub Action.
- Leave `feat/agent-evaluation` in place.

## Design

### Identity and sign-in

- Supabase Auth, **invite-only**: public sign-ups disabled in the Supabase project; admin invites colleagues from the
  Supabase dashboard (email magic link). Google sign-in may be enabled too (builder's call; magic link alone is enough).
- The frontend (plain HTML/JS, no build step) loads `@supabase/supabase-js` v2 from jsDelivr pinned to an exact version,
  signs the user in, and sends `Authorization: Bearer <access_token>` on every call to the board API (fetch and image
  loads — see Storage). `frontend/static/config.js` gains the Supabase URL and anon key (both public by design).
- `gate.js` is replaced by a sign-in dialog of the same shape (bilingual, same look). The shared access key, the access
  cookie and `/api/unlock` are removed. CORS for the frontend origin stays.
- The backend verifies the JWT (Supabase JWKS or JWT secret — builder's call) in an ASGI middleware that replaces
  `_Gate`, and puts a `CurrentUser(id, email, role)` on the request scope. Open paths: `/api/strings`, health, config.js.
- **Local runs also sign in** (one code path everywhere). The loopback bypass in `access.py` goes away.
- **Demo = separate guest visitors** (owner's decision). A "Try the demo" button on the landing page uses Supabase
  **anonymous sign-in**: each visitor gets their own temporary user with role `demo`, no email needed, and sees only
  their own runs plus the sample runs. Anonymous sign-in is protected by a CAPTCHA (Cloudflare Turnstile, which
  Supabase supports natively) so a script cannot mint unlimited guests *(my call)*. Anonymous users are not
  "invited", so enabling anonymous sign-in must not reopen public email sign-up.
- **Sample runs** (owner's decision): a handful of finished runs the admin marks as samples. Every signed-in user
  (including guests) can open them read-only; cleanup never deletes them. A recruiter sees good output in seconds even
  when the day's demo budget is spent.
- **Featured sample with replay** (owner's decision): admin picks one sample as *featured* (intended: "Attention Is
  All You Need", run by the owner). When a demo guest arrives and their limit or the global demo cap is already
  reached, the board opens the featured sample automatically in the main window with a banner ("Today's demo runs are
  used up — here is a finished run on 'Attention Is All You Need'"). It first **replays** the run's recorded progress
  steps (fetch → ledger → draft → check …) sped up to roughly 15–20 s, with a "Skip to result" button, then shows
  the finished draft, ledger and flags exactly as a live run would. No model is called; it costs nothing and works
  with the budget at zero. A guest can also start the replay from the samples list at any time *(my call)*.

### Roles and what each can do

| | admin | member | demo |
|---|---|---|---|
| Run / redraft / illustrate / converse / revise | yes | yes, within quota | yes, within quota |
| Sees runs | everyone's | own + samples | own + samples (each guest isolated) |
| Change models / search sources | yes | no (read-only view) | no (read-only view) |
| Admin view (users, limits, today's usage) | yes | no | no |

Roles live in a `profiles` table, set by admin (dashboard or admin view). New invited users default to `member`.

### Data model (Postgres, schema `public`)

All tables have RLS enabled. Policy pattern: a user may select/insert/update rows where `user_id = auth.uid()`; admin
(checked through `profiles.role`) may select all. Exact column types and indexes are the builder's call; the shape:

- `profiles` — `id` (= `auth.users.id`), `email`, `role` (`admin|member|demo`), `daily_runs`, `daily_images`,
  `daily_converse`, `created_at`. Created by a trigger on new auth user. Users may read their own row, never change
  `role` or limits.
- `runs` — `session_id` (pk, the existing id), `user_id`, `is_sample` (bool; admin-only to set; readable by every
  signed-in user, read-only for non-owners), `kind` (`run|redraft`), `parent_session_id` (redraft lineage),
  `status`, `title`, `source`, `language`, `platforms`, `request` (jsonb, today's request sidecar), `output` (jsonb,
  `AgentOutput`), `card` (jsonb, today's card sidecar), `created_at`, `finished_at`, `channel` (`board|mcp`), `progress` (jsonb: the `ProgressEvent`s the run emitted,
  with timestamps, recorded for every run — needed for replay and handy for debugging).
- `reviews` — per run and platform: the human's decisions on flagged sentences and the edited text; upserted.
  Replaces `outputs/reviews/*.txt` (`/api/save` writes here; a download of the text stays available).
- `conversations` — per run: the message list (jsonb), upserted after each turn. Survives a redraft the same way it does
  in the UI today (builder decides whether the redraft row points at the same conversation or a copy).
- `feedback` — thumb / rating / comment per run, written in addition to the existing Langfuse score.
- `usage_events` — `user_id`, `kind` (`run|redraft|image|converse|revise`), `session_id`, `created_at`. The quota
  source of truth.
- `app_settings` — single row: models per role, search sources, image settings, global demo cap,
  `featured_sample_session_id`. Replaces writes to
  `config/config.yaml` on hosted runs; admin-only write. Reading order: `app_settings` row if present, else
  `config.yaml`, else env (keeps today's precedence otherwise).

`HistoryEntry` stays the API shape; `api/history.py` becomes a query over `runs` instead of a directory scan.

### Storage (Supabase Storage)

- Private buckets `images` and `uploads`; object path `<user_id>/<session_id>/<file>`. Storage RLS mirrors the tables.
- The board keeps loading images from the backend's `/images/...` route (so `<img>` tags need no token juggling): the
  backend checks the requesting user owns the run (or is admin) and redirects to a short-lived signed URL. Since
  `<img>` cannot send a header, the frontend appends the access token as a query parameter for `/images` only, or the
  backend issues a short-lived cookie at sign-in — builder's call, but tokens must not end up in logs.
- Uploaded PDFs are stored before the run starts; the run reads them back from Storage.

### Backend structure

- New `api/store.py` (business logic, no HTTP): a `Store` protocol with the operations the app needs
  (`save_run`, `get_run`, `list_runs`, `save_review`, `save_conversation`, `record_usage`, `usage_today`,
  `read_settings`, `write_settings`, `put_object`, `signed_url`, …). Two implementations:
  `SupabaseStore` (real) and `MemoryStore` (tests). Selected by env at startup; tests never need Supabase.
- `api/jobs.py` keeps its in-process registry and thread pool for **live** jobs (polling is unchanged). What changes:
  `start`/`start_redraft` take the owning `user_id`; finished results, request and card are written through the store
  instead of `_mirror_to_disk` / `_write_request` / `_write_card`; `result()` falls back to the store instead of disk.
  The "lost" instance-tag message stays for live jobs.
- Background writes from job threads use the **service-role key** and always set `user_id` explicitly. Reads done on
  behalf of a request go through a client carrying that user's JWT so RLS applies (defence in depth), or, if the
  builder uses the service key for reads too, every query must filter by user and tests must prove it. Prefer the
  former.
- `webui/app.py` passes `CurrentUser` into every route; routes that touch a run check ownership (404 for someone
  else's run, not 403, so ids cannot be probed).
- Langfuse traces get the user id as a tag/user field so cost per user is visible in Langfuse.
- Keep the repo's split: `api/` holds logic, `webui/` and `mcp_server/` only marshal.

### Quotas

- Checked in `api/` before any paid work starts: count `usage_events` for the user since 00:00 UTC against the limits on
  their profile. Over the limit → a clear refusal (new `NoticeCode`), no job started, no money spent.
- Usage is recorded at start (a run that later fails still counts — it spent money).
- Starting defaults *(my call, editable by admin)*: member 20 runs / 10 images / 200 calls per day; each demo guest
  2 runs / 2 images / 30 calls **in total** (guests are short-lived); admin unlimited.
- **Global demo cap** (owner's decision, numbers my call): all demo guests together share a daily budget, default
  20 runs / 10 images / 300 calls, stored in `app_settings` and editable by admin. When a guest's own limit or the
  global cap is reached, the run is refused with a friendly message pointing to the sample runs.
- Admin view (a tab in the existing ⚙ settings, admin-only): list of users with role, limits and today's usage; edit
  limits and role.

### Supabase unavailable

- **Pre-flight:** before a run starts, the backend checks it can reach the database and that quota remains. If the
  database is unreachable, the run is refused with a clear notice (no quota can be checked, so no money is spent).
- **Mid-run outage:** the model work does not need the database. If writing the finished result fails, it goes to
  `backend/outputs/outbox/<session_id>.json` (with `user_id`, request, card, output), the job result carries a notice
  "saved locally, will sync", and it is still returned to the caller.
- **Sync:** at startup and every few minutes, the backend tries to flush the outbox into the store, deleting each file
  only after a confirmed write. The outbox is never read as history.
- On Railway the outbox is as ephemeral as any other file; that is accepted (outages and redeploys rarely coincide).

### MCP path

MCP callers (the fleet gateway, other agents) have no browser to sign in with. This round: runs started through MCP are
owned by a dedicated service user (`SCICOM_MCP_USER_ID`, role `member`, its own quota), `channel='mcp'`. Admin sees
them. `job_status`/`job_result` keep working by `session_id`. Per-user MCP tokens are a later round.

### Environments and configuration

- Two Supabase projects: `scicom-dev` and `scicom-prod`. Schema lives in versioned SQL migrations in the repo
  (`backend/supabase/migrations/`, Supabase CLI layout) and is applied to both.
- New env vars (in `.env.example`, Railway, GitHub secrets as needed): `SUPABASE_URL`, `SUPABASE_ANON_KEY`,
  `SUPABASE_SERVICE_ROLE_KEY`, JWT verification setting, `SCICOM_MCP_USER_ID`, `SCICOM_STORE` (`supabase|memory`).
- `SCICOM_ACCESS_KEY` is retired.

### Scheduled jobs (GitHub Actions)

One workflow, `.github/workflows/supabase-daily.yml`, on a daily cron plus manual dispatch:

1. **Keep-alive:** a trivial authenticated query against `prod` (and `dev`) so the free tier does not pause.
2. **Guest cleanup:** delete anonymous `demo` users older than 7 days *(my call)* together with their runs, reviews,
   conversations, usage and storage objects — never sample runs — via a small script run with the service key from
   repository secrets.

### Migration of existing history

`backend/scripts/import_legacy_runs.py`: reads `outputs/jobs/*.json` + `requests/` + `cards/` + `outputs/images/`,
writes them to the chosen project under the admin user id. Idempotent (re-running skips existing `session_id`s),
reports by default, writes with `--apply` (same convention as `scripts/prune_jobs.py`). After import, the disk mirrors
are no longer written or read; `prune_jobs.py` is retired or pointed at the store.

### Testing

- Unit tests run against `MemoryStore`; no network. Existing tests keep passing with a default test user.
- Tests that matter most: a member cannot read another member's run (route returns 404) and cannot load their image;
  quota refusal happens before any job is submitted; outbox write on store failure and flush on recovery; legacy
  import idempotence; admin-only settings writes.
- RLS policies get SQL-level tests against the `dev` project (or a local Supabase via CLI), marked so the default
  `pytest -q` skips them, like the faithfulness suite.

## Left to the builder

- JWT verification method; Google sign-in or not; exact column types, indexes and policy SQL.
- How `<img>` requests authenticate (query token vs. short cookie).
- Whether the Python side uses `supabase-py` or plain Postgres (`psycopg`) + Storage REST.
- Outbox flush interval; admin view layout (it should match the existing settings tabs).
- Splitting the work into PRs (suggested order: store + schema + migrations → auth middleware + sign-in → per-user
  routes and storage → quotas + admin view → outbox → import script → GitHub Action).

## Calls made after review (owner: please check)

- **MCP isolation.** The fleet gateway is the auth boundary for `/mcp`. All MCP tools (`job_status`, `job_result`,
  `redraft`, `illustrate`, …) only see runs owned by `SCICOM_MCP_USER_ID`; any other `session_id` is reported as
  unknown. Tested.
- **Quota units.** `daily_runs` counts `run` and `redraft`. `daily_images` counts each image actually generated,
  including ones made automatically inside `generate`. `daily_converse` covers every other paid model call: converse,
  revise, recheck, `/api/agent`, and MCP `check_draft` / `extract_ledger`. `/api/settings/verify` is admin-only and
  uncounted. `usage_events.kind` therefore has three values: `run`, `image`, `call`.
- **Admin on others' runs: read-only.** Admin can open any run, its ledger, review and conversation for debugging, but
  cannot redraft, converse, review or illustrate on someone else's run. Insert/update policies stay
  `user_id = auth.uid()`.
- **Import target.** `import_legacy_runs.py --target dev|prod` (default `dev`) resolves the admin by email in that
  project, uploads images to Storage, and is idempotent. The owner runs it against `prod` once to fill hosted history.
- **Reviews and conversations during an outage.** Not queued. The save is refused with a visible "not saved, retry"
  state; the edit stays on screen in the browser so nothing is lost while the page is open. The outbox stays
  finished-runs-only.

## Open questions

None at the moment.
