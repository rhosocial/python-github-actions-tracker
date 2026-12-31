#!/bin/sh
# docker/init.d/10-schema.sh
#
# First-boot operational script: create the database and apply the schema.
#
# This is deployment data, not image logic. docker-compose.yml mounts
# ./docker/init.d at /docker-entrypoint-init.d and the entrypoint runs it once,
# when `rhosocial-github-actions-tracker-db is-initialized` reports no schema.
#
# The schema is a set of **named queries** -- plain functions in
# `rhosocial.github_actions_tracker.models.impl.postgres.schema` that take the
# PostgreSQL dialect and return typed DDL statements. They are applied here by
# the backend's own CLI, which is the documented way to run them; the application
# never renders or executes DDL itself. Every statement is `IF NOT EXISTS`, so
# re-running by hand or with GHAT_INITDB=force is safe.
#
# The backend CLI reads its connection from POSTGRES_*, while this project names
# the same values RHOSOCIAL_GHAT_DB_* (branded) or GHAT_DB_* (the pre-brand
# spelling, accepted for one release). Mapping them here keeps one vocabulary on
# each side instead of teaching either of them a second set of names. The
# password goes through the environment, never through an argument.
set -eu

echo "github-actions-tracker init: applying the schema's named queries"

POSTGRES_HOST="${RHOSOCIAL_GHAT_DB_HOST:-${GHAT_DB_HOST:-localhost}}"
POSTGRES_PORT="${RHOSOCIAL_GHAT_DB_PORT:-${GHAT_DB_PORT:-5432}}"
POSTGRES_DATABASE="${RHOSOCIAL_GHAT_DB_NAME:-${GHAT_DB_NAME:-test_db}}"
POSTGRES_USER="${RHOSOCIAL_GHAT_DB_USER:-${GHAT_DB_USER:-root}}"
POSTGRES_PASSWORD="${RHOSOCIAL_GHAT_DB_PASSWORD:-${GHAT_DB_PASSWORD:-password}}"
POSTGRES_SSL="${RHOSOCIAL_GHAT_DB_SSLMODE:-${GHAT_DB_SSLMODE:-prefer}}"
export POSTGRES_HOST POSTGRES_PORT POSTGRES_DATABASE POSTGRES_USER \
    POSTGRES_PASSWORD POSTGRES_SSL

# `db schema` prints one backend-CLI invocation per named query, in the order a
# deploy must apply them (schema, extension, tables, indexes, partitions). It
# issues no DDL itself, so the statements that run are exactly the ones it
# printed. The database itself has to exist before any statement can be applied,
# so that CREATE DATABASE -- database lifecycle, not schema -- comes first.
rhosocial-github-actions-tracker-db ensure-database

rhosocial-github-actions-tracker-db schema --commands | while IFS= read -r command; do
    echo "  $command"
    sh -c "$command"
done

echo "github-actions-tracker init: schema applied"
