CREATE FUNCTION notify_panel_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_notify('aether_panel_change', TG_ARGV[0]);
    RETURN NULL;
END
$$;

DO $$
DECLARE
    source record;
BEGIN
    FOR source IN SELECT * FROM (VALUES
        ('config_overrides', 'config'),
        ('agent_settings', 'personality'),
        ('workspace_files', 'workspace'),
        ('events', 'events'),
        ('memory_chunks', 'memory'),
        ('facts', 'memory'),
        ('commitments', 'memory'),
        ('summaries', 'memory'),
        ('identities', 'people'),
        ('identity_handles', 'people'),
        ('entity_notes', 'people'),
        ('scheduled_actions', 'tasks'),
        ('proactive_tasks', 'tasks'),
        ('alerts', 'alerts'),
        ('audit_log', 'audit'),
        ('decision_traces', 'traces'),
        ('app_secrets', 'providers'),
        ('provider_connections', 'providers'),
        ('provider_sync_state', 'providers')
    ) AS sources(table_name, page_group)
    LOOP
        EXECUTE format(
            'CREATE TRIGGER panel_change AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON %I'
            ' FOR EACH STATEMENT EXECUTE FUNCTION notify_panel_change(%L)',
            source.table_name, source.page_group
        );
    END LOOP;
END
$$;
