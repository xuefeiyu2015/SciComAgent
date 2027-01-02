/* Where the backend lives, and the PUBLIC sign-in settings. Hosted: the
 * Railway service and the prod Supabase project (fill these in when the
 * project exists; the anon key and the Turnstile site key are public by
 * design — the service-role key never goes here). A local checkout never loads
 * this file: backend/webui/app.py answers /static/config.js itself from its
 * own environment. */
globalThis.SCICOM_API_BASE = 'https://scicom-api.agents.turingplanet.ai';
globalThis.SCICOM_SUPABASE_URL = 'https://kmjwfeuwjlacrjchvrzk.supabase.co';
globalThis.SCICOM_SUPABASE_ANON_KEY = 'sb_publishable_7lzOxbyQ4S3BqulcC3Dk9w_O90wgHnX';
globalThis.SCICOM_TURNSTILE_SITE_KEY = '0x4AAAAAAGWmZXveEqYwm8af';
