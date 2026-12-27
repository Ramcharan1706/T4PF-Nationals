# Sound Buddy — therapist-guided speech practice

Sound Buddy connects therapist-created plans, child practice, caregiver progress, private recordings, and care-team messaging.

## Architecture

- React + TypeScript + Vite frontend (Vercel).
- FastAPI backend (Render).
- **Neon PostgreSQL** for application data, or legacy Supabase PostgREST; SQLite for local development.
- Supabase Auth and private `practice-audio` Storage remain separate services when Neon is used.
- WebSocket notifications from the API; clients re-read server data, including on reconnect.
- Local Whisper or configured hosted transcription, bounded concurrent processing, and authorized private playback of saved recordings. The score is **transcript similarity for practice feedback, not a validated clinical phoneme assessment**. Therapist decisions remain authoritative.

## Run locally

From repository root, install the backend dependencies and run:

```bash
python -m pip install -r backend/requirements.txt
python -m uvicorn app.main:app --app-dir backend --host 0.0.0.0 --port 8000
```

In another terminal:

```bash
cd frontend
npm ci
npm run dev
```

Open http://localhost:5173. SQLite automatically initializes its word and tongue-placement library, with no patient records. Create accounts and child profiles through the app. Therapist invitation codes are optional by default for synthetic demos. In a private clinic, set `THERAPIST_INVITE_REQUIRED=true` and a strong `THERAPIST_INVITE_CODE` on the backend; the registration form then requests it. The invite secret is never sent to the browser.  A linked caregiver must grant speech-recording permission; the caregiver dashboard includes an enable/withdraw control.

Never commit runtime databases, recordings, .env files, or provider credentials.

## Neon cloud setup

Read [Neon deployment and migration](neon/SETUP.md). The new repository, PostgreSQL migrations, and seed data are available without changing the frontend API URLs. **The existing Render blueprint stays on Supabase until you explicitly switch after staging and verification.** Do not switch a live deployment until existing authorized application rows and user IDs have been migrated or a new empty deployment is intended.

## Legacy Supabase deployment

For a Supabase database, apply `supabase/migrations/001_mvp_schema.sql` through `008_production_integrity.sql` in order and initialize the required registration organization and curriculum. Set `DATABASE_BACKEND=supabase`. Missing transaction migrations fail closed; the API will no longer silently fall back to non-atomic therapy-plan writes.

## Verification

```bash
cd backend
python -m pytest -q
cd ../frontend
npm run typecheck
node --test tests/hotfix.test.mjs
VITE_API_URL=https://api.example.invalid npm run build
```

PostgreSQL tests run when `TEST_DATABASE_URL` points to a disposable database whose name ends in `_test`. They apply the migration twice and exercise CRUD, consent, scope, duplicate prevention and concurrent progress updates. GitHub Actions runs backend tests using a PostgreSQL 16 service and the frontend typecheck/build.

## Privacy and production notes

- Only synthetic/in-memory demo fixtures are appropriate for demos. Never use real child data in a public repository.
- Recording consent enables future processing and access, not automatic deletion of earlier records. A retention/deletion workflow and authorized data migration are separate operational tasks.
- The scoring token is purpose-bound, tied to the submitting user, and single-use by assessment ID. Old login tokens issued by earlier releases will require a fresh sign-in.
- Neon stores application metadata, not recordings. The runtime uses an application-specific database login with least privilege; API authorization controls the care circle.
- Production requires secure JWT and service credentials, HTTPS origins and private storage. Open therapist registration is for synthetic demos only. Before real clinical use, enable the invitation gate, verify professional identity and email ownership, and review link/transfer authorization. Invitations are an access gate, not professional verification. Therapists can find care-team accounts by exact email without listing unrelated clinic contacts. Shared guidance edits require administrator privileges.
- Multi-instance WebSocket event delivery is not durable yet. Clients resync when reconnecting. Before real clinical use, add validated speech assessment, retention and privacy procedures, and a deployment/clinical review.
