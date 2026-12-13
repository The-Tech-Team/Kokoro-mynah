# Mynah deployment checklist

Steps that live outside the repo deploys. The frontend ships by FTP on
push to `main`; everything below is manual.

## Supabase

Dashboard: https://supabase.com/dashboard/project/wykpsnymaqptfutwckmy

- [ ] **Redirect URLs** (Authentication -> URL Configuration): add
      `https://mynah.btwo.me/apps-tts.html` so the signup confirmation
      email lands in the studio.
- [ ] **Migrations** (SQL Editor): run any unapplied files in
      `robotech_v1/supabase/migrations/` (`001_tts_schema.sql` should
      already be live; `002_api_tokens.sql` is new).

## Edge functions

From `robotech_v1/` with the Supabase CLI (`supabase link --project-ref
wykpsnymaqptfutwckmy` first time):

- [ ] `supabase functions deploy contact-form`
      Secrets: `RESEND_API_KEY`, `CONTACT_TO` (recipient inbox).
      `CONTACT_FROM` defaults to `Mynah <contact@btwo.me>`; that domain
      must be verified in Resend, or use `onboarding@resend.dev`.
- [ ] `supabase functions deploy api-tokens`
      `SUPABASE_URL`/`SUPABASE_ANON_KEY`/`SUPABASE_SERVICE_ROLE_KEY` are
      injected automatically.
- [ ] `supabase functions deploy billing-portal`
      Secret: `STRIPE_SECRET_KEY` (shared with stripe-webhooks).
      Requires a Stripe customer portal configuration (Stripe Dashboard
      -> Settings -> Billing -> Customer portal) or session creation
      fails.

## GPU box (Kokoro-mynah service env)

- [ ] `ENABLE_USAGE_GATE=true`
- [ ] `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `SUPABASE_SERVICE_ROLE_KEY`
      (Dashboard -> Settings -> API Keys)
- [ ] `ENABLE_JOB_API=true` for the long-form job endpoints
- [ ] Optional: `QUOTA_*`, `JOB_MAX_CHARS`, `JOB_TTL_HOURS`, `JOBS_DIR`

## Verify

- [ ] `curl https://voice.i.rickey.io/v1/audio/speech` without a token
      429s after ~2000 chars/hr from one IP.
- [ ] Mint a token on https://mynah.btwo.me/apps-tts-settings.html, then
      `curl -H "Authorization: Bearer mk_..." .../v1/audio/speech` works
      and `last_used_at` updates in `api_tokens`.
- [ ] `POST /v1/audio/jobs` 202s, `GET /v1/audio/jobs/{id}` reaches
      `done`, `/download` returns a zip of `part-*.mp3`.
