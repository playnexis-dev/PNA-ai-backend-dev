# PLAYNEXIS production database releases

Use **Release Production** in the backend repo. This workflow changes database schema and permissions only. It does not deploy the apps, copy Test data, create a backup or undo a committed release.

## First setup

1. Review the backend changes on `setup/test-release-record`. Include the Test booking smoke check and the December 11 SQL already on Test. Merge after Backend CI passes. Wait for the new main run to deploy Test and upload its release record.
2. In Supabase, open PLAYNEXIS (`vlpviciicffvtvxbuqkr`) and select **Connect > Session pooler > URI**. Use the host shown there, the production database password with special characters percent-encoded, user `postgres.vlpviciicffvtvxbuqkr`, port 5432 and database `postgres`. Keep this URI private.
3. In **PNA-ai-backend-dev > Settings > Secrets and variables > Actions > Secrets** add `SUPABASE_PRODUCTION_DB_URL`. Retain `SUPABASE_TEST_DB_URL` for the separate Test project (`euikqycpwkqmfeafolpx`). Use trusted repository writers only. Restrict changes to main, SQL, workflow and migration scripts. Keep the frontend dispatch token limited to Actions and never grant it Variables write or repository administration.
4. The migration client checks the hostname and certificate using [Supabase's public CA](https://supabase-downloads.s3-ap-southeast-1.amazonaws.com/prod/ssl/prod-ca-2021.crt) in `scripts/supabase-root-2021.crt`. Review and update the CA if Supabase rotates it. See [SSL enforcement](https://supabase.com/docs/guides/platform/ssl-enforcement).

## Release procedure

1. Open the successful **Backend CI** main push or **Deploy Test** run. Copy the numeric run ID from the URL after `/actions/runs/`. Use current backend main. The release workflow checks the test artifact, SQL checksums, backend tests, frontend tests and Vercel deployments.
2. Open **Actions > Release Production > Run workflow**, select **main**, paste the run ID and select **plan**. This is the default. It reads Test and Production migration history and checks selected Production objects. It does not execute pending SQL.
3. Review every linked SQL file in **production-database**. If nothing is pending, stop. The initial four files add the public arena text search function, adjust eight management policies to authenticated users and grant table or column access for discovery and booking reads. Check compatibility with the live apps. Existing broader production grants remain in place.
4. Before approving, verify a recoverable production backup and a recovery plan. Wait for a suitable low-traffic window. In the backend **Settings > Secrets and variables > Actions > Variables**, create or update `PRODUCTION_DB_APPROVAL` with the exact approval ID from that plan. This authorizes that pending set, test run and backend commit. Anyone able to dispatch can start that approved release while the variable is set. Keep the approval window short.
5. Start a **new** Release Production run with **main**, the same test run ID and **apply**. Checks repeat. The job takes a database lock and executes pending SQL and history inserts within one transaction. A changed plan requires fresh approval. Clear the approval variable after the attempt, including after a failure.
6. Check the summary for a verified commit. Run **plan** again and expect zero pending. Verify production API readiness, public arena search, details, slots and authenticated user flows. If verification fails after commit, use a reviewed forward fix or your recovery plan. Reverting application code cannot reverse SQL.

## Existing history and future changes

The December 12 baseline freezes 33 Test files. Two were recorded by Supabase on Production, 22 by the old bootstrapper and five were handled manually. The turf migration used the version from Git commit `4e9bece`. The runner verifies that historical checksum separately. The five manual changes are checked through selected database objects. These checks do not prove full schema, data or permission parity.

The first four pending migrations are explicitly allowed by checksum. The runner compares Test's recorded statements with the files, checks both Production ledgers, and appends only new entries to Supabase history. The older ledger and manual records are left untouched. After the first release, expect six entries in Production's Supabase ledger and 33 in Test. **Never run a blanket db push, repair or the bootstrap script on Production.** See [Supabase migration tracking](https://supabase.com/docs/guides/deployment/database-migrations).

Use a new, increasing 14-digit timestamp and lowercase name in `supabase/migrations`. Never edit a released file. Only simple, nullable column additions with supported types and no defaults are admitted automatically for planning. They still need approval to apply. Other SQL requires separate review and an explicit LF-normalized SHA-256 entry under `pending` in `supabase/production-baseline.json` before CI can pass. That entry is a permanent code-level allowlist. Review access, transaction safety, long locks, data loss and backward compatibility. Do not allow transaction control, destructive operations or external side effects. Keep manual and legacy sections fixed. Extend the sandbox tests when changing these rules.

If a check fails, investigate the mismatch before editing any baseline or migration history. An error inside the transaction rolls it back. If the connection drops during commit, run **plan** to determine the outcome before retrying. Database changes outside this workflow can invalidate the plan. The guard checks selected objects and ledgers, not every live schema definition.

## Local verification

Backend CI runs `python scripts/verify_production_migrations.py` with the pinned Linux packages in `scripts/production-requirements.txt` and a disposable PostgreSQL 17 service. Without `SANDBOX_PORT`, only the guard tests run. The integration test uses loopback, a dedicated empty database named `migration_sandbox`, user `postgres` and `SANDBOX_PASSWORD`. It checks the initial four files against a synthetic schema, an intentional failure in the last file, transaction rollback, retry, access grants, policy roles, search and a preserved booking. Test deployment and release validation cover the selected repository version separately.
