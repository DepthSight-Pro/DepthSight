-- Run as depthsight_research against a disposable, migrated database.
BEGIN;
DO $$
DECLARE
    sample record;
BEGIN
    IF current_user <> 'depthsight_research'
        OR has_any_column_privilege(current_user, 'public.users', 'SELECT, INSERT, UPDATE')
        OR has_any_column_privilege(current_user, 'public.api_keys', 'SELECT, INSERT, UPDATE')
        OR has_table_privilege(current_user, 'public.system_settings', 'SELECT')
        OR NOT has_table_privilege(current_user, 'public.tasks', 'SELECT') THEN
        RAISE EXCEPTION 'Unexpected research role grants';
    END IF;
    SELECT * INTO STRICT sample FROM users WHERE username = 'audit-research-role-fixture';
    IF sample.hashed_password IS NOT NULL OR sample.totp_secret IS NOT NULL
        OR sample.totp_backup_codes IS NOT NULL OR sample.tradingview_webhook_token IS NOT NULL
        OR sample.email IS NOT NULL THEN
        RAISE EXCEPTION 'Account credentials leaked through the research view';
    END IF;
    UPDATE users SET xp = xp + 1 WHERE id = sample.id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Research XP update is unavailable';
    END IF;
END $$;
ROLLBACK;
