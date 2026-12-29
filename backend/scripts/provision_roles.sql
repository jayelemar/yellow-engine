\set ON_ERROR_STOP on
BEGIN;

-- Run as the local administrator while connected to the application database.
DO $roles$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'yellow_migration') THEN
        CREATE ROLE yellow_migration LOGIN NOINHERIT;
    END IF;
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'yellow_runtime') THEN
        CREATE ROLE yellow_runtime LOGIN NOINHERIT;
    END IF;

    IF EXISTS (
        SELECT FROM pg_roles role
        WHERE rolname IN ('yellow_migration', 'yellow_runtime')
          AND (NOT rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole
               OR rolreplication OR rolbypassrls
               OR EXISTS (SELECT FROM pg_auth_members WHERE member = role.oid))
    ) THEN
        RAISE EXCEPTION 'Yellow Engine roles must be dedicated, unprivileged logins';
    END IF;

    IF EXISTS (
        SELECT FROM pg_database db JOIN pg_roles role ON role.oid = db.datdba
        WHERE db.datname = current_database()
          AND role.rolname IN ('yellow_migration', 'yellow_runtime')
    ) THEN
        RAISE EXCEPTION 'The application database must be owned by the administrator';
    END IF;
END
$roles$;

SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC, yellow_runtime, yellow_migration',
              current_database()) \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO yellow_migration, yellow_runtime',
              current_database()) \gexec

ALTER SCHEMA public OWNER TO yellow_migration;
REVOKE ALL ON SCHEMA public FROM PUBLIC, yellow_runtime;
GRANT USAGE ON SCHEMA public TO yellow_runtime;

COMMIT;
