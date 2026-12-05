#!/bin/sh
set -eu
psql --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" --set ON_ERROR_STOP=1 <<'SQL'
\getenv app_password GATEHOUSE_BOOTSTRAP_PASSWORD
CREATE ROLE gatehouse_app LOGIN PASSWORD :'app_password';
GRANT CONNECT ON DATABASE gatehouse TO gatehouse_app;
GRANT USAGE, CREATE ON SCHEMA public TO gatehouse_app;
SQL
