"""First-run initialization for configured external data stores."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from pathlib import Path
from typing import Any

from app.core.config import settings

logger = logging.getLogger("uvicorn")
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations" / "supabase"
CORE_MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations" / "core"
POSTGRES_MIGRATIONS_DIR = CORE_MIGRATIONS_DIR
VERSION_RE = re.compile(r"^\d+_[A-Za-z0-9_-]+\.sql$")


def _migration_files(directory: Path = MIGRATIONS_DIR) -> list[tuple[str, str, Path]]:
    if not directory.is_dir():
        raise RuntimeError(f"Migration directory is missing: {directory}")
    files: list[tuple[str, str, Path]] = []
    paths_to_run = list(directory.glob("*.sql"))
    # Supabase-managed Postgres needs the same application baseline before
    # the provider-specific feature migrations. Plain Postgres gets only the
    # portable baseline because Auth and Storage belong to the Supabase project.
    if directory == MIGRATIONS_DIR:
        if not CORE_MIGRATIONS_DIR.is_dir():
            raise RuntimeError(f"Core migration directory is missing: {CORE_MIGRATIONS_DIR}")
        paths_to_run.extend(CORE_MIGRATIONS_DIR.glob("*.sql"))
    paths = sorted(
        paths_to_run,
        key=lambda item: (int(item.name.split("_", 1)[0]), item.name),
    )
    for path in paths:
        if not VERSION_RE.fullmatch(path.name):
            raise RuntimeError(f"Invalid Supabase migration filename: {path.name}")
        version = path.stem
        _, name = version.split("_", 1)
        files.append((version, name, path))
    if not files:
        raise RuntimeError(f"No migrations found in {directory}")
    return files


def _is_initialized(connection: Any) -> bool:
    """Return true for an app schema or migration ledger from any prior run."""
    cursor = connection.execute("SELECT to_regclass('supabase_migrations.schema_migrations')")
    if cursor.fetchone()[0] is not None:
        cursor = connection.execute("SELECT EXISTS (SELECT 1 FROM supabase_migrations.schema_migrations)")
        if cursor.fetchone()[0]:
            return True

    cursor = connection.execute(
        """SELECT EXISTS (
                 SELECT 1 FROM information_schema.tables
                 WHERE table_schema = 'public'
                   AND table_name = ANY(%s)
                   AND table_type = 'BASE TABLE'
             )""",
        (["users", "documents", "conversations", "messages", "file_job", "tickets"],),
    )
    if cursor.fetchone()[0]:
        return True

    cursor = connection.execute("SELECT to_regclass('kchat_internal.schema_migrations')")
    if cursor.fetchone()[0] is not None:
        cursor = connection.execute("SELECT EXISTS (SELECT 1 FROM kchat_internal.schema_migrations)")
        return bool(cursor.fetchone()[0])
    return False


def _apply_migrations_sync(
    database_url: str,
    *,
    migration_dir: Path = MIGRATIONS_DIR,
    allow_empty_database: bool = True,
) -> dict[str, Any]:
    try:
        import psycopg
    except ImportError as error:  # pragma: no cover - dependency is pinned in requirements
        raise RuntimeError("psycopg is required to run Supabase migrations") from error

    migrations = _migration_files(migration_dir)
    applied_now: list[str] = []
    with psycopg.connect(database_url, connect_timeout=15) as connection:
        with connection.transaction():
            connection.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("kchat:schema:migrations",))
            if _is_initialized(connection):
                logger.info("Database bootstrap skipped: KChat schema or migration history already exists")
                return {"status": "already_initialized", "applied": [], "total": len(migrations)}
            if not allow_empty_database:
                logger.info("Database bootstrap skipped: the existing PostgreSQL database has no KChat schema")
                return {"status": "existing_database_untouched", "applied": [], "total": len(migrations)}
            connection.execute("CREATE SCHEMA IF NOT EXISTS kchat_internal")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS kchat_internal.schema_migrations (
                    version text PRIMARY KEY,
                    name text NOT NULL,
                    checksum text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )"""
            )
            connection.execute("REVOKE ALL ON SCHEMA kchat_internal FROM PUBLIC")
            connection.execute("REVOKE ALL ON ALL TABLES IN SCHEMA kchat_internal FROM PUBLIC")
            cursor = connection.execute("SELECT version, checksum FROM kchat_internal.schema_migrations")
            applied = {row[0]: row[1] for row in cursor.fetchall()}

            for version, name, path in migrations:
                if version in applied:
                    if applied[version] != hashlib.sha256(path.read_bytes()).hexdigest():
                        raise RuntimeError(
                            f"Applied migration {path.name} changed; create a new migration instead"
                        )
                    continue
                sql = path.read_text(encoding="utf-8")
                checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
                logger.info("Supabase migration started: %s_%s", version, name)
                # psycopg's simple-query path supports the multi-statement SQL
                # files produced by Supabase migrations. DDL and history are
                # committed atomically for each file.
                connection.execute(sql, prepare=False)
                connection.execute(
                    "INSERT INTO kchat_internal.schema_migrations "
                    "(version, name, checksum) VALUES (%s, %s, %s)",
                    (version, name, checksum),
                )
                applied_now.append(version)
                logger.info("Supabase migration applied: %s_%s", version, name)

    return {"status": "initialized", "applied": applied_now, "total": len(migrations)}


def _create_postgres_database_sync() -> tuple[str, bool]:
    """Create the dedicated database on a regular PostgreSQL server if absent."""
    if not settings.postgres_admin_url and not settings.app_database_url:
        raise RuntimeError("Set POSTGRES_ADMIN_URL (or DATABASE_URL) for PostgreSQL mode")

    try:
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import conninfo_to_dict, conninfo_to_str
    except ImportError as error:  # pragma: no cover - dependency is pinned in requirements
        raise RuntimeError("psycopg is required to create the PostgreSQL database") from error

    source = settings.postgres_admin_url or settings.app_database_url
    admin_info = conninfo_to_dict(source)
    admin_info["dbname"] = "postgres"
    admin_url = conninfo_to_str(admin_info)
    try:
        with psycopg.connect(admin_url, connect_timeout=15, autocommit=True) as connection:
            exists = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_database WHERE datname = %s)",
                (settings.database_name,),
            ).fetchone()[0]
            created = False
            if not exists:
                try:
                    connection.execute(
                        sql.SQL("CREATE DATABASE {}").format(sql.Identifier(settings.database_name))
                    )
                    created = True
                    logger.info("Created PostgreSQL database: %s", settings.database_name)
                except psycopg.errors.DuplicateDatabase:
                    # Another application replica won the create race.
                    pass
    except Exception as error:
        raise RuntimeError(
            "Unable to provision PostgreSQL database. POSTGRES_ADMIN_URL must connect "
            "to an existing maintenance database and its role must have CREATEDB."
        ) from error

    admin_info["dbname"] = settings.database_name
    return conninfo_to_str(admin_info), created


async def initialize_datastores() -> dict[str, Any]:
    """Provision a new application database once, then initialize Qdrant/Redis."""
    if not settings.auto_initialize_datastores:
        logger.warning("Datastore auto-initialization is disabled")
        return {"status": "disabled"}

    report: dict[str, Any] = {}

    provider = settings.database_provider
    if provider == "auto":
        if settings.postgres_admin_url or settings.app_database_url:
            provider = "postgres"
        elif settings.supabase_url or settings.next_public_supabase_url:
            provider = "supabase"
    settings.database_provider = provider

    if provider == "postgres":
        try:
            database_url, database_created = await asyncio.to_thread(_create_postgres_database_sync)
            settings.app_database_url = database_url
            report["postgres"] = await asyncio.to_thread(
                _apply_migrations_sync, database_url, migration_dir=POSTGRES_MIGRATIONS_DIR,
                allow_empty_database=database_created,
            )
            report["postgres"]["database_created"] = database_created
        except Exception as error:
            raise RuntimeError(f"PostgreSQL initialization failed: {error}") from error
    elif provider == "supabase":
        if settings.auto_migrate_supabase:
            try:
                if not settings.supabase_db_url:
                    raise RuntimeError(
                        "SUPABASE_DB_URL is required to initialize a fresh Supabase project. "
                        "Supabase provisions its own database; startup only creates the KChat schema."
                    )
                report["supabase"] = await asyncio.to_thread(
                    _apply_migrations_sync, settings.supabase_db_url
                )
            except Exception as error:
                raise RuntimeError(f"Supabase initialization failed: {error}") from error
        else:
            report["supabase"] = {"status": "disabled"}
    else:
        report["database"] = {"status": "skipped", "reason": "No database provider is configured"}

    if settings.qdrant_url:
        try:
            from app.services.qdrant_service import ensure_rag_collection, get_qdrant_client

            client = get_qdrant_client()
            await client.get_collections()
            await ensure_rag_collection(client)
            if settings.semantic_cache_enabled:
                from app.api.dependencies import get_semantic_cache

                await get_semantic_cache().ensure_collection()
            report["qdrant"] = {"status": "ready"}
        except Exception as error:
            raise RuntimeError(f"Qdrant schema initialization failed: {error}") from error
    else:
        logger.info("Qdrant initialization skipped: QDRANT_URL is not configured")
        report["qdrant"] = {"status": "skipped"}

    if settings.redis_url:
        from redis.asyncio import Redis

        redis = Redis.from_url(settings.redis_url, socket_connect_timeout=5, socket_timeout=5)
        try:
            if not await redis.ping():
                raise RuntimeError("Redis PING returned false")
            # Redis is schemaless; session, queue, and rate-limit keys are
            # created on first use, so initialization is a connectivity check.
            report["redis"] = {"status": "ready", "schema": "schemaless"}
        except Exception as error:
            raise RuntimeError(f"Redis initialization failed: {error}") from error
        finally:
            await redis.aclose()
    else:
        logger.info("Redis initialization skipped: REDIS_URL is not configured")
        report["redis"] = {"status": "skipped"}

    logger.info("Datastore initialization complete: %s", report)
    return report
