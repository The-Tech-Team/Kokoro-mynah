# Mynah deployment checklist

Steps that live outside the repo deploys. The frontend ships by FTP on
push to `main`; everything below is manual.

## Supabase

Dashboard: https://supabase.com/dashboard/project/wykpsnymaqptfutwckmy

- [x] **Redirect URLs** (Authentication -> URL Configuration): covered by
      the existing `https://mynah.btwo.me/**` glob; signup confirmation
      lands in the studio.
- [x] **Migrations** (SQL Editor): `001_tts_schema.sql` and
      `002_api_tokens.sql` both applied.

## Edge functions

From `robotech_v1/` with the Supabase CLI (`supabase link --project-ref
wykpsnymaqptfutwckmy` first time). All four are deployed (2026-12-14):

- [x] `supabase functions deploy contact-form`
      Secrets set: `RESEND_API_KEY`, `CONTACT_TO=mynah@contact.btwo.me`,
      `CONTACT_FROM=Mynah <mynah@contact.btwo.me>`. Gotcha: `CONTACT_FROM`
      must be an address on the *verified* Resend domain — here
      `contact.btwo.me`, not `btwo.me`, or Resend rejects with
      `send_failed`. Verified end-to-end (test email received).
- [x] `supabase functions deploy api-tokens`
      `SUPABASE_URL`/`SUPABASE_ANON_KEY`/`SUPABASE_SERVICE_ROLE_KEY` are
      injected automatically. Verified: rejects anon key with 401.
- [x] `supabase functions deploy billing-portal`
      Secret set: `STRIPE_SECRET_KEY`. Requires a Stripe customer portal
      configuration (Stripe Dashboard -> Settings -> Billing -> Customer
      portal) or session creation fails. Verified: rejects anon key
      with 401.
- [x] `supabase functions deploy stripe-webhooks --no-verify-jwt`
      `--no-verify-jwt` is required: Stripe's calls carry no Supabase
      JWT, so the gateway would 401 them before the function's own
      signature check runs. Still needs `STRIPE_WEBHOOK_SIGNING_SECRET`
      and a webhook endpoint in Stripe pointing at
      `https://wykpsnymaqptfutwckmy.supabase.co/functions/v1/stripe-webhooks`.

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
