#!/usr/bin/env bash
set -euo pipefail
umask 077

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
command=${1:-}
if [[ $EUID != 0 ]]; then
    echo 'Run the Hub host command via sudo.' >&2
    exit 2
fi
if [[ "$command" == bootstrap ]]; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose-v2 nftables python3
    systemctl enable --now docker
    docker compose version
    exit
fi
if [[ "$command" == restore-files ]]; then
    [[ $# == 2 && ${HUB_RESTORE_CONFIRM:-} == empty-target ]]
    exec flock -n /run/lock/depthsight-restore.lock python3 scripts/hub_restore_files.py "$2" .
fi

if ! grep -Eq '^DEPTHSIGHT_DEPLOYMENT=aws-cloud[[:space:]]*$' .env; then
    echo 'A prepared AWS Hub .env is required.' >&2
    exit 2
fi
compose=(docker compose -f docker-compose.yml -f docker-compose.hub.yml)
case "$command" in
    restore-db)
        [[ $# == 2 && ${HUB_RESTORE_CONFIRM:-} == empty-target ]]
        exec 9>/run/lock/depthsight-restore.lock
        flock -n 9
        # Refuse to operate on a running application stack. Only an existing
        # PostgreSQL container from this Compose project may be up.
        export COMPOSE_PROFILES=
        running=$("${compose[@]}" ps --services --status running)
        if [[ -n "$running" && "$running" != postgres ]]; then
            echo 'Restore requires a target with only PostgreSQL running.' >&2
            exit 1
        fi
        backup=$(cd -- "$2" && pwd)
        (cd "$backup" && sha256sum --strict --check SHA256SUMS)
        mkdir -p data
        receipt=$(sha256sum "$backup/db.dump" | cut -d ' ' -f 1)
        if [[ -f data/.aws-db-restored ]]; then
            [[ "$(cat data/.aws-db-restored)" == "$receipt" ]]
            echo 'This database backup was already restored.'
            exit
        fi
        "${compose[@]}" up -d --wait --no-deps postgres
        container=$("${compose[@]}" ps -q postgres)
        [[ -n "$container" ]]
        bash scripts/hub_restore_db.sh "$backup" "$container"
        printf '%s\n' "$receipt" > data/.aws-db-restored
        ;;
    configure-dispatcher)
        [[ $# == 1 ]]
        "${compose[@]}" exec -T postgres sh -ec '
            test -n "$HUB_DISPATCHER_POSTGRES_USER"
            test "$HUB_DISPATCHER_POSTGRES_USER" != "$POSTGRES_USER"
            test -n "$HUB_DISPATCHER_POSTGRES_PASSWORD"
            export PGPASSWORD="$POSTGRES_PASSWORD"
            exec psql -X -w -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"
        ' <<'SQL'
\getenv dispatcher HUB_DISPATCHER_POSTGRES_USER
\getenv password HUB_DISPATCHER_POSTGRES_PASSWORD
BEGIN;
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'dispatcher', :'password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'dispatcher') \gexec
SELECT format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), :'dispatcher') \gexec
GRANT USAGE ON SCHEMA public TO :"dispatcher";
GRANT SELECT, UPDATE ON cloud_compute_jobs, tasks, backtest_runs, genetic_runs,
    dataset_runs, training_runs TO :"dispatcher";
DROP POLICY IF EXISTS depthsight_compute_dispatcher ON cloud_compute_jobs;
CREATE POLICY depthsight_compute_dispatcher ON cloud_compute_jobs TO :"dispatcher" USING (true) WITH CHECK (true);
DROP POLICY IF EXISTS depthsight_compute_dispatcher ON tasks;
CREATE POLICY depthsight_compute_dispatcher ON tasks TO :"dispatcher" USING (true) WITH CHECK (true);
GRANT SELECT ON trading_fleet_instances, cloud_budget_policy TO :"dispatcher";
CREATE OR REPLACE VIEW cloud_billing_rate_snapshot AS
SELECT json_build_object('observed_at', value->'observed_at', 'rate_calibration', value->'rate_calibration') AS value
FROM system_settings WHERE key = 'cloud_billing_snapshot';
GRANT SELECT ON cloud_billing_rate_snapshot TO :"dispatcher";
COMMIT;
SQL
        ;;
    configure-research)
        [[ $# == 1 ]]
        "${compose[@]}" exec -T postgres sh -ec '
            test -n "$HUB_RESEARCH_POSTGRES_PASSWORD"
            test "$POSTGRES_USER" != depthsight_research
            export PGPASSWORD="$POSTGRES_PASSWORD"
            export PIPELINE_RLS="${HUB_PIPELINE_ISOLATED:-false}"
            exec psql -X -w -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"
        ' <<'SQL'
\getenv password HUB_RESEARCH_POSTGRES_PASSWORD
\getenv pipeline_rls PIPELINE_RLS
BEGIN;
SELECT 'CREATE ROLE depthsight_research LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS'
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'depthsight_research') \gexec
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname = 'depthsight_research' AND
        (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolinherit OR r.rolbypassrls
         OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid))) THEN
        RAISE EXCEPTION 'Research role has unexpected privileges';
    END IF;
END $$;
SELECT format('ALTER ROLE depthsight_research LOGIN PASSWORD %L', :'password') \gexec
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM depthsight_research;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM depthsight_research;
REVOKE UPDATE (xp, level) ON public.users FROM depthsight_research;
CREATE SCHEMA IF NOT EXISTS depthsight_research_runtime;
CREATE OR REPLACE VIEW depthsight_research_runtime.system_settings AS
SELECT key, value, description, updated_at, updated_by_user_id
FROM public.system_settings WHERE key = 'plans_config';
GRANT USAGE ON SCHEMA depthsight_research_runtime TO depthsight_research;
GRANT SELECT ON depthsight_research_runtime.system_settings TO depthsight_research;
-- Preserve ORM reads and research XP updates without exposing account credentials.
CREATE OR REPLACE VIEW depthsight_research_runtime.users AS
SELECT id, username, NULL::varchar AS email, NULL::varchar AS hashed_password,
       is_active, plan, plan_expires_at, xp, level, role,
       NULL::double precision AS affiliate_commission_rate, NULL::varchar AS payout_address,
       NULL::text AS admin_notes, NULL::json AS push_subscription, symbol_selection_config,
       NULL::varchar AS totp_secret, false AS is_totp_enabled, NULL::json AS totp_backup_codes,
       NULL::integer AS totp_last_used_step, share_community_memories, created_at,
       NULL::varchar AS referral_code, NULL::varchar AS tradingview_webhook_token,
       NULL::integer AS referred_by_user_id
FROM public.users;
GRANT SELECT ON depthsight_research_runtime.users TO depthsight_research;
GRANT UPDATE (xp, level) ON depthsight_research_runtime.users TO depthsight_research;
SELECT format('ALTER ROLE depthsight_research IN DATABASE %I SET search_path = depthsight_research_runtime, public', current_database()) \gexec
GRANT USAGE ON SCHEMA public TO depthsight_research;
GRANT SELECT ON strategy_configs, app_configs, achievements TO depthsight_research;
GRANT SELECT, INSERT ON user_achievements TO depthsight_research;
GRANT SELECT ON bonuses TO depthsight_research;
GRANT UPDATE (quantity, status) ON bonuses TO depthsight_research;
GRANT SELECT, INSERT, UPDATE ON tasks, cloud_compute_jobs, backtest_runs, genetic_runs,
    dataset_runs, training_runs, agent_memories, ai_chat_messages TO depthsight_research;
\if :pipeline_rls
DROP POLICY IF EXISTS depthsight_research_jobs ON cloud_compute_jobs;
CREATE POLICY depthsight_research_jobs ON cloud_compute_jobs TO depthsight_research
USING (task_name IS DISTINCT FROM 'tasks.stage_history')
WITH CHECK (task_name IS DISTINCT FROM 'tasks.stage_history');
DROP POLICY IF EXISTS depthsight_research_tasks ON tasks;
CREATE POLICY depthsight_research_tasks ON tasks TO depthsight_research
USING (task_type IS DISTINCT FROM 'data_pipeline')
WITH CHECK (task_type IS DISTINCT FROM 'data_pipeline');
ALTER TABLE cloud_compute_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE tasks ENABLE ROW LEVEL SECURITY;
REVOKE UPDATE ON cloud_compute_jobs FROM depthsight_research;
GRANT UPDATE (state, task_arn, claimed_at, heartbeat_at, result_artifact) ON cloud_compute_jobs TO depthsight_research;
\endif
SELECT format('GRANT USAGE ON SEQUENCE %s TO depthsight_research', seq)
FROM (VALUES (pg_get_serial_sequence('user_achievements', 'id')),
             (pg_get_serial_sequence('agent_memories', 'id')),
             (pg_get_serial_sequence('ai_chat_messages', 'id'))) sequences(seq)
WHERE seq IS NOT NULL \gexec
DO $$
BEGIN
    IF has_table_privilege('depthsight_research', 'api_keys', 'SELECT, INSERT, UPDATE, DELETE')
        OR has_any_column_privilege('depthsight_research', 'api_keys', 'SELECT, INSERT, UPDATE')
        OR has_any_column_privilege('depthsight_research', 'public.users', 'SELECT, INSERT, UPDATE')
        OR has_table_privilege('depthsight_research', 'trading_order_writes', 'SELECT, INSERT, UPDATE, DELETE')
        OR has_table_privilege('depthsight_research', 'hub_telemetry_reports', 'SELECT, INSERT, UPDATE, DELETE') THEN
        RAISE EXCEPTION 'Research role can reach protected trading data';
    END IF;
END $$;
COMMIT;
SQL
        ;;
    verify)
        source infra/compose_mode.sh
        mode=$(sed -nE 's/^HUB_COMPUTE_MODE=([^[:space:]]+)[[:space:]]*$/\1/p' .env | tail -n 1)
        profile=$(hub_compute_profile "$mode")
        "${compose[@]}" --profile "$profile" --profile live ps --all
        "${compose[@]}" exec -T postgres sh -ec 'pg_isready -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
        "${compose[@]}" exec -T redis sh -ec 'REDISCLI_AUTH="${REDIS_API_PASSWORD:-$REDIS_PASSWORD}" redis-cli --user api ping | grep -qx PONG'
        "${compose[@]}" exec -T api python -c 'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/openapi.json", timeout=10).close()'
        ;;
    *)
        printf 'Usage: %s bootstrap | restore-files BACKUP_DIR | restore-db BACKUP_DIR | configure-dispatcher | configure-research | verify\n' "$0" >&2
        exit 2
        ;;
esac
