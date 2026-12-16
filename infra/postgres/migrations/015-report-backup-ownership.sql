\set ON_ERROR_STOP on

BEGIN;
ALTER TABLE report_operation_run OWNER TO dashboard_app;
ALTER VIEW v_report_readiness OWNER TO dashboard_app;
ALTER VIEW v_report_operation_log OWNER TO dashboard_app;
COMMIT;
