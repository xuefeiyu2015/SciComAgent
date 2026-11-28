# Supabase

Schema for accounts, per-user runs, quotas and files. There are two projects: `scicom-dev` (your laptop) and
`scicom-prod` (Railway). Both get the same migrations from `migrations/`.

## One-time setup per project

1. Create the project at https://supabase.com/dashboard.
2. Install the CLI (`brew install supabase/tap/supabase`), then from `backend/`:
   ```bash
   supabase link --project-ref <project-ref>
   supabase db push            # applies migrations/*.sql
   ```
   Without the CLI: paste each file in `migrations/` into the SQL editor, oldest first.
3. Authentication → Providers: enable **Email** (magic link) and **Anonymous sign-ins**. Keep "Allow new users to
   sign up" **on**: the `handle_new_user` trigger makes uninvited email users `pending` (no access), so sign-up
   being open does not let strangers in, and turning it off would also block guests.
4. Authentication → Attack protection: enable **CAPTCHA** with Cloudflare Turnstile and paste the Turnstile secret.
   The site key goes into `TURNSTILE_SITE_KEY` (backend env, served to the page via `/static/config.js`) or
   `frontend/static/config.js` for the hosted frontend.
5. Authentication → URL configuration: site URL = the frontend address; add `http://127.0.0.1:8080` to redirect
   URLs for `dev`.
6. Invite yourself (Authentication → Users → Invite), sign in once, then in the SQL editor:
   ```sql
   update public.profiles set role = 'admin' where email = 'you@example.org';
   ```
7. Create the MCP service user (Authentication → Users → Add user, any email), and put its id in
   `SCICOM_MCP_USER_ID`. It is a `member` once invited; give it its own limits from the admin tab.

## Environment variables

| Variable | Where | What |
| --- | --- | --- |
| `SUPABASE_URL` | backend | Project URL |
| `SUPABASE_ANON_KEY` | backend (served to the page) | Public anon key |
| `SUPABASE_SERVICE_ROLE_KEY` | backend only, never the browser | Full-access server key |
| `SCICOM_ENV` | backend | `dev` or `prod` (the import script checks it) |
| `SCICOM_MCP_USER_ID` | backend | Owner of runs started through MCP |
| `TURNSTILE_SITE_KEY` | backend (served to the page) | Cloudflare Turnstile site key |

## Testing against a project

`uv run pytest -q -m supabase` runs the store contract and RLS tests against the project named by
`SUPABASE_TEST_URL` / `SUPABASE_TEST_SERVICE_ROLE_KEY` / `SUPABASE_TEST_ANON_KEY`. Use `dev`, never `prod`: the tests
create and delete rows.
