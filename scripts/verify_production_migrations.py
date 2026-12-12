"""Run guard checks and optional PostgreSQL tests against an empty loopback sandbox."""

import asyncio
import os
import unittest
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from unittest.mock import patch

import asyncpg
from pglast import split

import production_migrations as release


BASELINE, FILES = release.load_files()
# Restrict the synthetic database fixture to the initial cutover.
INITIAL = {n: sql for n, sql in FILES.items() if n.split("_")[0] <= "20261211000100"}
TEST = release.history(INITIAL)
PROD = TEST[:2]
LEGACY = {**BASELINE["legacy"], release.OLD_TURF: release.OLD_TURF_HASH}
PENDING = list(INITIAL)[-4:]
RUN = "123"
SHA = "a" * 40
APPROVAL = release.approval_id(RUN, SHA, PENDING, INITIAL)


class GuardTests(unittest.TestCase):
    def test_initial_plan(self):
        self.assertEqual(release.plan(BASELINE, INITIAL, TEST, PROD, LEGACY), PENDING)

    def test_history_drift(self):
        for test, prod, legacy in [
            (TEST[:-1], PROD, LEGACY), (TEST, [], LEGACY),
            (TEST, PROD + TEST[-1:], LEGACY), (TEST, PROD, BASELINE["legacy"]),
            (TEST, PROD, {**LEGACY, "other.sql": "unexpected"}),
            (TEST, [{**PROD[0], "sha": "changed"}, PROD[1]], LEGACY),
            (TEST[:-1] + [{**TEST[-1], "sha": "changed"}], PROD, LEGACY),
        ]:
            with self.assertRaises(release.Blocked):
                release.plan(BASELINE, INITIAL, test, prod, legacy)

    def test_approval_is_specific(self):
        for args in [("124", SHA, PENDING, INITIAL), (RUN, "b"*40, PENDING, INITIAL),
                     (RUN, SHA, PENDING[1:], INITIAL),
                     (RUN, SHA, PENDING, {**INITIAL, PENDING[0]: "changed"})]:
            self.assertNotEqual(release.approval_id(*args), APPROVAL)

    def test_target_validation(self):
        url = f"postgresql://postgres.{release.PRODUCTION}:p%40ss@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres"
        self.assertEqual(release.connection_options(url, release.PRODUCTION)["password"], "p@ss")
        for invalid in ["", url.replace("5432", "6543"), url.replace("5432", "invalid"),
                        url.replace(release.PRODUCTION, release.TEST), url + "?sslmode=disable",
                        url.replace(".com", ".com.invalid"), url.replace("p%40ss", "")]:
            with self.assertRaises(release.Blocked):
                release.connection_options(invalid, release.PRODUCTION)

    def test_future_migrations(self):
        with TemporaryDirectory() as folder:
            root = copytree(release.ROOT / "migrations", Path(folder) / "migrations").parent
            (root / "production-baseline.json").write_bytes((release.ROOT / "production-baseline.json").read_bytes())
            path = root / "migrations" / "20990101000000_release_probe.sql"
            valid = "alter table public.arenas add column release_probe text;"
            path.write_text(valid)
            _, files = release.load_files(root)
            self.assertIn(path.name, files)
            for bad in ["commit;", "drop table public.players;", "delete from public.arenas;",
                        valid + "rollback;", valid + "truncate public.turfs;",
                        valid.replace("text", "text not null"), valid.replace("public.", "auth."),
                        valid.replace("text", "text default 'foo'"), ""]:
                path.write_text(bad)
                with self.assertRaises(release.Blocked):
                    release.load_files(root)
            path.write_text(valid)
            path.with_name("20990101000000_duplicate.sql").write_text(valid)
            with self.assertRaises(release.Blocked):
                release.load_files(root)
            path.unlink()
            (root / "migrations" / PENDING[0]).write_text(valid)
            with self.assertRaises(release.Blocked):
                release.load_files(root)


FIXTURE = """
create role anon;
create role authenticated;
create role service_role;
create schema supabase_migrations;
create table supabase_migrations.schema_migrations (version text primary key, name text, statements text[]);
create table public.schema_migrations (filename text primary key, checksum text);
create table public.user_roles (updated_at timestamptz);
create table public.arena_contact_events (id int);
create index idx_arena_contact_events_type_created on public.arena_contact_events(id);
create unique index idx_arena_contact_events_session_unique on public.arena_contact_events(id);
create schema storage;
create table storage.buckets (id text, public boolean);
insert into storage.buckets values ('arena-import-staging',false);
create table storage.objects (id text);
create policy "Private arena import staging" on storage.objects as restrictive using (false);
create function public.commit_arena_import(uuid,integer,uuid) returns int language sql as 'select 1';
create function public.finalize_media_import(uuid,uuid,text,jsonb) returns int language sql as 'select 1';
create function public.append_gallery_media(uuid,uuid,text,jsonb,text,uuid) returns int language sql as 'select 1';
create table public.arenas (id uuid, owner_id uuid, name text, description text, sport text, city text, address text, latitude numeric(10,7), longitude numeric(10,7), price_per_hour numeric(10,2), images jsonb, amenities jsonb, status text, rating numeric(3,2), total_reviews integer, created_at timestamp with time zone, updated_at timestamp with time zone, state text, country text, base_price numeric(12,2), price_unit text, is_active boolean, review_count integer, metadata jsonb, booking_enabled boolean, management_mode text, city_normalized text);
create table public.turfs (id uuid, arena_id uuid, owner_id uuid, name text, sport text, price_per_slot numeric(12,2), size text, flooring text, capacity integer, status text, is_active boolean, media jsonb, metadata jsonb, created_at timestamp with time zone, updated_at timestamp with time zone, address text, city text, state text, country text, latitude numeric, longitude numeric);
create table public.players (id uuid, full_name text, avatar_url text);
create table public.arena_maintenance_windows (id int);
create table public.arena_slots (id int);
create table public.reviews (id int);
create table public.bookings (id int);
create table public.payments (id int);
create table public.arena_imports (id int);
create table public.media_imports (id int);
create table public.media_import_items (id int);
create policy "Admins manage all arenas" on public.arenas using (true);
create policy "Owners manage own arenas" on public.arenas using (true);
create policy "Admins manage all turfs" on public.turfs using (true);
create policy "Owners manage own turfs" on public.turfs using (true);
create policy "Admins manage all arena slots" on public.arena_slots using (true);
create policy "Owners manage own arena slots" on public.arena_slots using (true);
create policy "Admins can read player profiles" on public.players using (true);
create policy "Admins manage all reviews" on public.reviews using (true);
insert into public.arenas(name,status,is_active) values ('Test Arena','active',true);
insert into public.bookings values (42);
"""


@unittest.skipUnless(os.getenv("SANDBOX_PORT"), "Set SANDBOX_PORT for PostgreSQL integration")
class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    @patch.object(release, "report", lambda message: None)
    async def test_release_transaction(self):
        db = await asyncpg.connect(host="127.0.0.1", database="migration_sandbox", user="postgres",
                                   port=int(os.environ["SANDBOX_PORT"]), password=os.environ["SANDBOX_PASSWORD"])
        self.addAsyncCleanup(db.close)
        # Outer transaction rolls back fixture roles, schema and rows even on test failure.
        sandbox = db.transaction()
        await sandbox.start()

        async def clean_up():
            await sandbox.rollback()

        self.addAsyncCleanup(clean_up)
        await db.execute(FIXTURE)
        for table in ("arenas turfs arena_slots players reviews bookings payments arena_imports "
                      "media_imports media_import_items").split():
            await db.execute(f"alter table public.{table} enable row level security")
        await db.executemany("insert into public.schema_migrations values ($1,$2)", list(LEGACY.items()))
        for name in list(INITIAL)[:2]:
            version, label = name[:-4].split("_", 1)
            await db.execute("insert into supabase_migrations.schema_migrations values ($1,$2,$3)",
                             version, label, list(split(INITIAL[name])))

        async def run(apply, key):
            await release.migrate(db, TEST, BASELINE, INITIAL, RUN, SHA, apply, key)

        await run(False, "")
        self.assertFalse(await db.fetchval(release.SEARCH))
        with self.assertRaises(release.Blocked):
            await run(True, "stale")
        await db.execute('alter policy "Admins manage all reviews" on public.reviews rename to "missing"')
        with self.assertRaises(asyncpg.UndefinedObjectError):
            await run(True, APPROVAL)
        self.assertFalse(await db.fetchval(release.SEARCH))
        self.assertEqual(len(await db.fetch(release.HISTORY)), 2)
        await db.execute('alter policy "missing" on public.reviews rename to "Admins manage all reviews"')
        await run(True, APPROVAL)
        await run(True, APPROVAL)
        self.assertEqual(len(await db.fetch(release.HISTORY)), 6)
        self.assertEqual(await db.fetchval("select id from public.bookings"), 42)
        self.assertTrue(await db.fetchval(release.POLICIES))
        self.assertTrue(await db.fetchval("select has_column_privilege('anon','public.players','full_name','SELECT')"))
        self.assertFalse(await db.fetchval("select has_table_privilege('anon','public.players','SELECT')"))
        self.assertTrue(await db.fetchval("select has_table_privilege('service_role','public.arena_slots','UPDATE')"))
        self.assertFalse(await db.fetchval("select has_table_privilege('anon','public.arena_slots','UPDATE')"))
        self.assertEqual(await db.fetchval(
            "select arena->>'name' from public.search_public_arenas_text(p_query=>'Test')"), "Test Arena")
        self.assertTrue(await db.fetchval("select has_table_privilege('anon','public.arena_slots','SELECT')"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
