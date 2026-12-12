"""Plan or apply the same SQL recorded in Test, preserving both legacy ledgers."""

import asyncio
import hashlib
import json
import os
import re
import ssl
from pathlib import Path
from urllib.parse import unquote, urlsplit

import asyncpg
from pglast import ast, parse_sql, split
from pglast.enums import AlterTableType, ObjectType


ROOT = Path(__file__).resolve().parents[1] / "supabase"
PRODUCTION = "vlpviciicffvtvxbuqkr"
TEST = "euikqycpwkqmfeafolpx"
# Production ran the older version from 4e9bece, before a turf backfill changed.
OLD_TURF = "202607190001_add_turfs_and_maintenance.sql"
OLD_TURF_HASH = "9c3a0e77857b3b481fd424f79891c48499952be1c0a30bf7779952e403c76464"
HISTORY = """
select version, name,
       encode(sha256(convert_to(replace(array_to_string(statements, chr(30)),
                                chr(13)||chr(10), chr(10)), 'UTF8')), 'hex') as sha
from supabase_migrations.schema_migrations order by version
"""
# Objects from the five manual changes and critical RLS protections.
BASELINE_CHECK = """
select exists(select from information_schema.columns where table_schema='public'
              and table_name='user_roles' and column_name='updated_at'
              and data_type='timestamp with time zone' and is_nullable='YES')
   and to_regclass('public.idx_arena_contact_events_type_created') is not null
   and to_regclass('public.idx_arena_contact_events_session_unique') is not null
   and to_regprocedure('public.commit_arena_import(uuid,integer,uuid)') is not null
   and to_regprocedure('public.finalize_media_import(uuid,uuid,text,jsonb)') is not null
   and to_regprocedure('public.append_gallery_media(uuid,uuid,text,jsonb,text,uuid)') is not null
   and exists(select from storage.buckets where id='arena-import-staging' and not public)
   and exists(select from pg_policies where schemaname='storage' and tablename='objects'
              and policyname='Private arena import staging' and permissive='RESTRICTIVE')
   and (select count(*) from pg_class where relnamespace='public'::regnamespace
        and relname in ('arenas','turfs','arena_slots','players','reviews','bookings',
                        'payments','arena_imports','media_imports','media_import_items')
        and relrowsecurity) = 10
"""
POLICIES = """
select count(*) = 8 from pg_policies where schemaname='public'
  and (tablename, policyname) in (
    ('arenas','Owners manage own arenas'), ('arenas','Admins manage all arenas'),
    ('turfs','Owners manage own turfs'), ('turfs','Admins manage all turfs'),
    ('players','Admins can read player profiles'), ('reviews','Admins manage all reviews'),
    ('arena_slots','Owners manage own arena slots'), ('arena_slots','Admins manage all arena slots')
  ) and roles = array['authenticated']::name[]
"""
SEARCH = """select to_regprocedure('public.search_public_arenas_text(
text,text,double precision,double precision,double precision,integer,integer,text)') is not null"""


class Blocked(Exception):
    """Safe to display in Actions. Never include a DSN, raw SQL or server message."""


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def connection_options(url, project):
    try:
        uri = urlsplit(url.strip())
        valid = (
            uri.scheme in {"postgres", "postgresql"}
            and uri.username == f"postgres.{project}"
            and re.fullmatch(r"[a-z0-9-]+\.pooler\.supabase\.com", uri.hostname or "")
            and uri.port in (None, 5432) and uri.path == "/postgres"
            and uri.password and not uri.fragment and uri.query in ("", "sslmode=require", "sslmode=verify-full")
        )
    except ValueError:
        valid = False
    if not valid:
        raise Blocked(f"Missing or invalid session pooler URL for {project}. Check the backend secret.")
    ca = Path(__file__).with_name("supabase-root-2021.crt")
    return dict(host=uri.hostname, user=uri.username, password=unquote(uri.password),
                database="postgres", port=5432, ssl=ssl.create_default_context(cafile=ca),
                statement_cache_size=0, timeout=15, command_timeout=60)


def additive(statement):
    """Auto-admit only plain nullable columns. Other changes need explicit hash review."""
    if not (isinstance(statement, ast.AlterTableStmt)
            and statement.objtype == ObjectType.OBJECT_TABLE
            and statement.relation.schemaname == "public" and not statement.missing_ok):
        return False
    for cmd in statement.cmds:
        if cmd.subtype != AlterTableType.AT_AddColumn or cmd.missing_ok:
            return False
        col = cmd.def_
        if (col.constraints or col.raw_default or col.collClause or col.is_not_null
                or col.typeName.typmods or col.typeName.arrayBounds
                or [n.sval for n in col.typeName.names] not in (
                    ["text"], ["uuid"], ["jsonb"], ["timestamptz"], ["pg_catalog", "int4"],
                    ["pg_catalog", "int8"], ["pg_catalog", "bool"])):
            return False
    return True


def load_files(root=ROOT):
    baseline = json.loads((root / "production-baseline.json").read_text())
    frozen = {key: value for group in baseline.values() for key, value in group.items()}
    files = {}
    versions = set()
    for path in sorted((root / "migrations").rglob("*.sql")):
        name = path.name
        version = name.split("_")[0]
        if (path.is_symlink() or path.parent != root / "migrations"
                or not re.fullmatch(r"\d{12}(?:\d{2})?_[a-z0-9_]+\.sql", name)
                or version in versions):
            raise Blocked("Unexpected migration path or duplicate version.")
        versions.add(version)
        sql = path.read_text(encoding="utf-8")
        if name in frozen:
            if digest(sql) != frozen[name]:
                raise Blocked(f"Frozen migration changed: {name}")
        elif len(version) != 14 or version <= "20261211000100":
            raise Blocked(f"Backdated or unknown historical migration: {name}")
        files[name] = sql
    if frozen.keys() - files.keys():
        raise Blocked("Historical SQL files are missing.")
    historical = baseline["legacy"].keys() | baseline["manual"].keys() | baseline["supabase"].keys()
    for name in sorted(files.keys() - historical):
        statements = parse_sql(files[name])
        if not statements or any(isinstance(s.stmt, ast.TransactionStmt) for s in statements):
            raise Blocked(f"Empty SQL or explicit transaction control: {name}")
        if name not in baseline["pending"] and not all(additive(s.stmt) for s in statements):
            raise Blocked(f"Manual SQL review required before approving this file in the manifest: {name}")
    return baseline, files


def history(files):
    return [
        {"version": name.split("_")[0], "name": name.split("_", 1)[1][:-4],
         "sha": digest(chr(30).join(split(sql)))}
        for name, sql in files.items()
    ]


def plan(baseline, files, test, production, legacy):
    if test != history(files):
        raise Blocked("Test migration versions, names or SQL differ from the release.")
    if legacy != {**baseline["legacy"], OLD_TURF: OLD_TURF_HASH}:
        raise Blocked("Production legacy migration history differs from the known baseline.")
    eligible = {name: sql for name, sql in files.items()
                if name not in baseline["legacy"] and name not in baseline["manual"]}
    expected = history(eligible)
    if len(production) < len(baseline["supabase"]) or expected[:len(production)] != production:
        raise Blocked("Unexpected Production version, gap or changed SQL. Reconcile history before releasing.")
    return list(eligible)[len(production):]


def approval_id(run_id, sha, pending, files):
    fingerprint = [PRODUCTION, run_id, sha, [(name, digest(files[name])) for name in pending]]
    return digest(json.dumps(fingerprint))


def report(message):
    print(message)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as out:
            print(message, file=out)


async def migrate(db, test, baseline, files, run_id, sha, apply, approval):
    async with db.transaction(readonly=not apply):
        await db.execute("SET LOCAL lock_timeout = '5s'")
        await db.execute("SET LOCAL statement_timeout = '45s'")
        if apply:
            await db.execute("SELECT pg_advisory_xact_lock(hashtext('playnexis_manual_schema_bootstrap'))")
            await db.execute("LOCK TABLE supabase_migrations.schema_migrations IN SHARE ROW EXCLUSIVE MODE")
        if not await db.fetchval(BASELINE_CHECK):
            raise Blocked("Missing Production baseline object or RLS protection.")
        legacy = dict(await db.fetch("select filename, checksum from public.schema_migrations"))
        rows = await db.fetch(HISTORY)
        pending = plan(baseline, files, test, [dict(r) for r in rows], legacy)
        if await db.fetchval(SEARCH) != ("202612060001_arena_text_search.sql" not in pending):
            raise Blocked("Arena search function and migration history disagree.")
        if not pending and not await db.fetchval(POLICIES):
            raise Blocked("The eight arena and booking policies need review.")
        report(f"### Production database - {len(pending)} pending migration(s)\n")
        if not pending:
            report("Database history is up to date. No changes made.")
            return
        for name in pending:
            report(f"- [{name}](https://github.com/playnexis-dev/PNA-ai-backend-dev/blob/{sha}/supabase/migrations/{name})")
        key = approval_id(run_id, sha, pending, files)
        if not apply:
            report(f"\nRead-only plan for test run {run_id}. Approval ID: `{key}`")
            return
        if approval != key:
            raise Blocked("Missing or stale PRODUCTION_DB_APPROVAL. Review a fresh plan.")
        for name in pending:
            version, label = name[:-4].split("_", 1)
            report(f"\nApplying `{name}`")
            await db.execute(files[name])
            await db.execute(
                "insert into supabase_migrations.schema_migrations (version,name,statements) values ($1,$2,$3)",
                version, label, list(split(files[name])),
            )
        if (plan(baseline, files, test, [dict(r) for r in await db.fetch(HISTORY)], legacy)
                or not await db.fetchval(BASELINE_CHECK) or not await db.fetchval(SEARCH)
                or not await db.fetchval(POLICIES)):
            raise Blocked("Post-migration verification failed.")
        await db.execute("NOTIFY pgrst, 'reload schema'")
    report("\nProduction transaction committed and migration history verified.")


async def main():
    env = os.environ
    mode = env["DB_MODE"]
    if (mode not in {"plan", "apply"} or env["GITHUB_REF"] != "refs/heads/main"
            or env["GITHUB_SHA"] != env["TESTED_SHA"] or env["GITHUB_EVENT_NAME"] != "workflow_dispatch"):
        raise Blocked("Select a deployment tested on the current backend main commit.")
    baseline, files = load_files()
    test = await asyncpg.connect(**connection_options(env.get("SUPABASE_TEST_DB_URL", ""), TEST))
    try:
        async with test.transaction(readonly=True):
            rows = [dict(row) for row in await test.fetch(HISTORY)]
    finally:
        await test.close()
    db = await asyncpg.connect(**connection_options(env.get("SUPABASE_PRODUCTION_DB_URL", ""), PRODUCTION))
    try:
        await migrate(db, rows, baseline, files, env["TEST_RUN_ID"], env["GITHUB_SHA"],
                      mode == "apply", env.get("PRODUCTION_DB_APPROVAL", ""))
    finally:
        await db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Blocked as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(f"Database operation failed ({type(error).__name__}, "
                         f"SQLSTATE {getattr(error, 'sqlstate', None)}). Recheck plan before retrying.") from None
