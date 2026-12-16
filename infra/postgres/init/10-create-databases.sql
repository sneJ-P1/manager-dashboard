\set ON_ERROR_STOP on
\getenv superset_db_password SUPERSET_DB_PASSWORD
\getenv dashboard_db_password DASHBOARD_DB_PASSWORD

CREATE ROLE superset_app LOGIN PASSWORD :'superset_db_password';
CREATE ROLE dashboard_app LOGIN PASSWORD :'dashboard_db_password';

CREATE DATABASE superset_meta OWNER superset_app;
CREATE DATABASE dashboard_data OWNER dashboard_app;

GRANT CONNECT ON DATABASE dashboard_data TO dashboard_app;
