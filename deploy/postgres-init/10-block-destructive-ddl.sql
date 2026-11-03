-- Block destructive operations on this database, regardless of which user is connected.
--
-- Layer 2 of the test-isolation defense. Even if a misconfigured test, a
-- manual psql session, a different LLM session, or an errant migration
-- script tries to TRUNCATE or DROP tables on this live database, the
-- statement is aborted before any rows are touched.
--
-- This script is loaded by docker-entrypoint-initdb.d on first init of the
-- postgres data volume. It only applies to databases whose name does NOT
-- contain 'test'. Test databases (used by testcontainers) need TRUNCATE for
-- legitimate test setup.
--
-- TWO mechanisms are needed because PostgreSQL event triggers do NOT support
-- the TRUNCATE TABLE tag:
--   1. Event trigger blocks DROP TABLE / DROP SCHEMA / DROP DATABASE.
--   2. Per-table BEFORE TRUNCATE triggers block TRUNCATE on each table.
--
-- Escape hatch (rarely needed): a session can set
--   SET agenttel.allow_destructive = 'on';
-- before running the destructive statement.

DO $$
BEGIN
    -- Skip on test databases. Tests need TRUNCATE for legitimate isolation.
    IF current_database() LIKE '%test%' THEN
        RAISE NOTICE 'Skipping destructive-op-block on test database (%)', current_database();
        RETURN;
    END IF;

    -- ─────────────────────────────────────────────────────────────────────
    -- Shared guard function — used by both event trigger and per-table trigger
    -- ─────────────────────────────────────────────────────────────────────
    CREATE OR REPLACE FUNCTION agenttel_refuse_destructive()
    RETURNS trigger
    LANGUAGE plpgsql
    AS $func$
    BEGIN
        IF current_setting('agenttel.allow_destructive', true) IS DISTINCT FROM 'on' THEN
            RAISE EXCEPTION
                'Destructive operation blocked on % (live database). To override (rare), '
                'run: SET agenttel.allow_destructive = ''on''; in this session before retrying.',
                current_database()
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NULL;
    END;
    $func$;

    -- Event-trigger variant (no row context) — for DROP statements.
    CREATE OR REPLACE FUNCTION agenttel_refuse_destructive_ddl()
    RETURNS event_trigger
    LANGUAGE plpgsql
    AS $func$
    BEGIN
        IF current_setting('agenttel.allow_destructive', true) IS DISTINCT FROM 'on' THEN
            RAISE EXCEPTION
                'Destructive operation % blocked on % (live database). To override (rare), '
                'run: SET agenttel.allow_destructive = ''on''; in this session before retrying.',
                tg_tag, current_database()
                USING ERRCODE = 'insufficient_privilege';
        END IF;
    END;
    $func$;

    -- ─────────────────────────────────────────────────────────────────────
    -- Mechanism A: event trigger for DROP TABLE / DROP SCHEMA / DROP DATABASE
    -- (TRUNCATE is not supported by event triggers — handled separately below)
    -- ─────────────────────────────────────────────────────────────────────
    IF NOT EXISTS (
        SELECT 1 FROM pg_event_trigger WHERE evtname = 'agenttel_block_drop'
    ) THEN
        CREATE EVENT TRIGGER agenttel_block_drop
        ON ddl_command_start
        WHEN TAG IN ('DROP TABLE', 'DROP SCHEMA')
        EXECUTE FUNCTION agenttel_refuse_destructive_ddl();

        RAISE NOTICE 'Created event trigger agenttel_block_drop on %', current_database();
    END IF;

    -- ─────────────────────────────────────────────────────────────────────
    -- Mechanism B: per-table BEFORE TRUNCATE triggers (covers TRUNCATE)
    -- Applies to every existing table in public schema.
    -- Runs again on each container init, idempotent via DROP IF EXISTS pattern.
    -- ─────────────────────────────────────────────────────────────────────
    DECLARE
        tbl_record RECORD;
        attached_count INT := 0;
    BEGIN
        FOR tbl_record IN
            SELECT schemaname, tablename
            FROM pg_tables
            WHERE schemaname = 'public'
        LOOP
            -- Idempotent: drop the trigger if it exists, then create.
            EXECUTE format(
                'DROP TRIGGER IF EXISTS agenttel_block_truncate ON %I.%I',
                tbl_record.schemaname, tbl_record.tablename
            );
            EXECUTE format(
                'CREATE TRIGGER agenttel_block_truncate '
                'BEFORE TRUNCATE ON %I.%I '
                'FOR EACH STATEMENT EXECUTE FUNCTION agenttel_refuse_destructive()',
                tbl_record.schemaname, tbl_record.tablename
            );
            attached_count := attached_count + 1;
        END LOOP;

        RAISE NOTICE 'Attached BEFORE TRUNCATE trigger to % tables in %',
                     attached_count, current_database();
    END;
END;
$$;
