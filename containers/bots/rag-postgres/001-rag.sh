#!/bin/sh
# First start of the dedicated rag-postgres instance (pgvector/pgvector:pg16 image).
# The superuser creates the extension (pgvector is not a trusted extension) and a
# least-privilege login for the bots: it may create its own two tables in "public"
# and nothing else. Houdini's database is a different instance; this one holds only
# the public knowledge base, rebuildable from the repo at any time.
set -eu
: "${RAG_BOTS_PASSWORD:?RAG_BOTS_PASSWORD must come from a Secret}"
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -v bots_pw="$RAG_BOTS_PASSWORD" -v db="$POSTGRES_DB" <<'SQL'
CREATE EXTENSION IF NOT EXISTS vector;
CREATE ROLE bots_rag LOGIN PASSWORD :'bots_pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
REVOKE ALL ON DATABASE :"db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"db" TO bots_rag;
GRANT USAGE, CREATE ON SCHEMA public TO bots_rag;
SQL
