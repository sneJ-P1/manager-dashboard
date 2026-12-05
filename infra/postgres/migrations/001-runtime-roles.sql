\set ON_ERROR_STOP on
\getenv dashboard_ingest_password DASHBOARD_INGEST_PASSWORD
\getenv dashboard_reader_password DASHBOARD_READER_PASSWORD

SELECT format('CREATE ROLE dashboard_ingest LOGIN PASSWORD %L', :'dashboard_ingest_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dashboard_ingest')
\gexec
SELECT format('CREATE ROLE dashboard_reader LOGIN PASSWORD %L', :'dashboard_reader_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'dashboard_reader')
\gexec

ALTER ROLE dashboard_ingest PASSWORD :'dashboard_ingest_password';
ALTER ROLE dashboard_reader PASSWORD :'dashboard_reader_password';
GRANT CONNECT ON DATABASE dashboard_data TO dashboard_ingest, dashboard_reader;
\connect dashboard_data
GRANT USAGE ON SCHEMA public TO dashboard_ingest, dashboard_reader;
ALTER DEFAULT PRIVILEGES FOR ROLE dashboard_app IN SCHEMA public
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO dashboard_ingest;
ALTER DEFAULT PRIVILEGES FOR ROLE dashboard_app IN SCHEMA public
    GRANT USAGE, SELECT ON SEQUENCES TO dashboard_ingest;
