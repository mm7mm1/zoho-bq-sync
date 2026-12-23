-- Freshness: modules without a successful commit in the last 26 hours. _sync_runs adds the modules
-- that have only ever failed: they have no _sync_state row.
SELECT module, state.updated_at AS last_success,
       TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), state.updated_at, MINUTE) / 60 AS hours_since_success,
       COALESCE(TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), state.updated_at, HOUR) > 26, TRUE) AS is_stale
FROM (SELECT DISTINCT module FROM zoho_crm._sync_runs) AS runs
FULL JOIN zoho_crm._sync_state AS state USING (module)
ORDER BY is_stale DESC, hours_since_success DESC;
