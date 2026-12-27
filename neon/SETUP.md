# Neon deployment and migration

## Design decision

Use Neon for PostgreSQL application tables; keep existing Supabase Auth and the private `practice-audio` bucket. This avoids resetting passwords or moving recordings. The FastAPI server alone holds database and service-role credentials. There is no client-side Neon SDK or connection string.

## A. New empty deployment

1. Create a Neon project and database. Choose a region near your API deployment. Use an unpooled/direct **migration-owner** URL locally with TLS.
2. Install backend requirements and initialize:

   ```bash
   # From the repository root. Put the URL in a local, untracked environment
   # variable or secret store; never paste real credentials into git.
   python backend/scripts/migrate_neon.py
   ```

   The script reads `DIRECT_DATABASE_URL`. It applies `001_schema.sql` and `002_seed.sql` idempotently. It creates the registration clinic, existing Supabase curriculum (33 words) and three tongue-placement guides, without creating accounts or child data. The registration organization ID must match the seeded value unless you intentionally create a different organization.

3. In Neon, create a separate application login with a strong generated password using the owner console. Give it **only** required database privileges. For a fresh dedicated database, with the role name `soundbuddy_app`, run as the migration owner:

   ```sql
   -- Create the login securely via the Neon console first.
   grant usage on schema public to soundbuddy_app;
   grant select on public.organizations, public.words, public.sounds to soundbuddy_app;
   grant select, insert, update, delete on
     public.users, public.organization_members, public.children,
     public.caregiver_child, public.therapy_plans, public.therapy_plan_targets,
     public.sessions, public.attempts, public.progress_snapshots,
     public.therapist_notes, public.messages, public.audit_logs,
     public.tongue_placements, public.consents
   to soundbuddy_app;
   ```

   Ensure the login has CONNECT for this database, USAGE on the two application enum types, and no ownership, schema CREATE, elevated role membership, or external access. Verify permissions with the actual login. Do not use the owner or grant a browser access. The new schema is API-only and does not copy Supabase RLS policies; the FastAPI care-circle checks must remain in place.

4. Set these **server-only** Render variables, using the pooled connection string for the new runtime login:

   | Variable | Value |
   |---|---|
   | `DATABASE_BACKEND` | `neon` when ready |
   | `DATABASE_URL` | Neon pooled PostgreSQL URL, with TLS (`sslmode=require` or stronger) |
   | `DATABASE_POOL_SIZE` | `5` initially |
   | `ENVIRONMENT` | `production` |
   | `DEMO_MODE` | `false` |
   | `JWT_SECRET` | Strong random value, at least 32 characters; preserve the existing secret when appropriate |
   | `SUPABASE_URL` | Existing Supabase project URL |
   | `SUPABASE_ANON_KEY` | Existing project key, server side |
   | `SUPABASE_SERVICE_ROLE_KEY` | Server-only service credential |
   | `THERAPIST_INVITE_REQUIRED` | `false` for synthetic demos (default); `true` for private clinics |
   | `THERAPIST_INVITE_CODE` | Required only if invitation enforcement is enabled; never expose to frontend |
   | `REGISTRATION_ORGANIZATION_ID` | `11111111-1111-1111-1111-111111111111` for the supplied seed |
   | `CORS_ORIGINS` | Exact frontend HTTPS origin(s) |
   | `OPENAI_API_KEY` | Optional hosted transcription; only configure after reviewing provider data processing |
   | `WHISPER_MODEL` | `tiny` for local CPU testing |

   Do not configure the direct owner URL in the running web API. The Blueprint leaves `DATABASE_BACKEND` dashboard-managed so an existing service is not moved between databases by a sync. Set `DATABASE_BACKEND=neon` explicitly only after the Neon deployment has been staged and verified. Existing services must set any missing dashboard variables manually.
5. Create/verify the private `practice-audio` Supabase bucket and storage access policy. Use the original project if preserving users or audio. Vercel continues to need only the public `VITE_API_URL` pointing to Render.
6. Verify `/api/health/live` and `/api/health/ready`. Readiness must show `database: neon`, `demo_mode: false`.
7. On synthetic data, register a therapist (code is needed only if enforcement is enabled), register a caregiver, link an authorized child account, create a plan, grant recording consent, record a word, confirm progress, send a care-team message, withdraw consent, and verify further recording attempts are blocked. Check that reconnecting refreshes the latest progress.

## B. Existing Supabase application data

Do not run the seed over existing production data or copy runtime files from Git. First back up the source, use a restricted staging branch/database, and take an authorized inventory of the source's application tables. Preserve all UUIDs (especially `public.users.id`, which must still correspond to the original Supabase Auth users). Keep existing audio object names and bucket. If migrating previously recorded consents, verify that they were valid caregiver permissions; do not assume consent merely because a row exists.

Use **only** the Neon schema migration for an empty migration target (not the seed):

```bash
psql "$DIRECT_DATABASE_URL" -v ON_ERROR_STOP=1 -f neon/migrations/001_schema.sql
```

Export authorized application-table rows from the source's `public` schema using an unpooled source connection. Do not blindly import Supabase schema/ownership/RLS/auth/storage/realtime definitions. Load data-only into the new schema in foreign-key dependency order and in a transaction; preserve the original curriculum IDs before plan-target arrays, and user IDs before dependent records. The new target has stronger unique constraints; resolve duplicates and inconsistent session/child links first. The `therapy_plan_targets.sort_order` column defaults to zero for older rows, so verify plan ordering after import. If importing data from SQLite, its JSON-record format requires a separate deliberate conversion to the relational schema.

Reconcile source and destination counts, orphaned references, active plans, role assignments, recording consent and audio playback. Run a read-only smoke test followed by synthetic test writes. Freeze writes during final migration/cutover and do not enable simultaneous writes to two databases. Keep the previous source and configuration for rollback; after accepting writes into Neon, reconcile them before rolling back. No existing cloud data was migrated by this code patch.

## C. Public repository cleanup

Previous repository commits tracked a SQLite runtime database and seven audio blobs. The upgrade ignores such artifacts; the following staged removals keep local files intact:

```bash
git rm --cached --ignore-unmatch backend/data/soundbuddy.db
git rm -r --cached --ignore-unmatch backend/data/audio
```

Review and commit. This does not purge earlier Git history or forks. If the artifacts contained personal information, treat the exposure seriously, coordinate a history cleanup after making authorized private backups, and restrict access where appropriate. Do not blindly force-push a history rewrite.

## D. Remaining production limitations

- Supabase Auth/Storage requests are retained and require their live credentials; no real provider calls were made in local tests.
- The API serves recordings through authenticated, consent-checked requests without issuing new signed URLs. Consent withdrawal blocks new reads, but cannot retract already downloaded bytes or previously issued unexpired URLs. It is not a complete deletion/retention system; reconcile expired or abandoned preview recordings.
- Neon transactions lock the child on attempt writes and recompute progress including the latest score. Legacy SQLite/Supabase have more limited concurrency protection; Neon is recommended for deployment.
- The existing realtime server remains a single-process event notifier, not an outbox or durable multi-instance message bus. Resync mitigates missed events.
- The speech score is text similarity and requires clinical validation before any treatment decisions. Use fictional demo data until clinical/privacy readiness is reviewed.
