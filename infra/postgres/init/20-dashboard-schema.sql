\set ON_ERROR_STOP on
\connect postgres
\i /migrations/001-runtime-roles.sql
SET ROLE dashboard_app;
\i /migrations/002-ingestion-schema.sql
\i /migrations/003-weekly-snapshots.sql
\i /migrations/004-attention-queue.sql
\i /migrations/005-manager-ui.sql
\i /migrations/006-manager-friendly-views.sql
\i /migrations/007-manager-terms.sql
\i /migrations/008-object-dashboard-and-changes.sql
\i /migrations/009-drive-metadata-and-dashboard-empty-state.sql
\i /migrations/010-no-placeholder-rows.sql
\i /migrations/011-object-detail-dashboard.sql
\i /migrations/012-object-mail-detail.sql
RESET ROLE;
\i /migrations/013-reliable-publication.sql
\i /migrations/014-report-operations.sql
\i /migrations/015-report-backup-ownership.sql
\i /migrations/016-report-readiness.sql
\i /migrations/017-mtp-v2.sql
\i /migrations/018-report-schedules.sql
\i /migrations/019-source-validation-gate.sql
\i /migrations/020-object-navigation.sql
