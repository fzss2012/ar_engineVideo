BEGIN;
DROP INDEX capture.auth_accounts_login_name;
ALTER TABLE capture.auth_accounts DROP COLUMN login_name;
COMMIT;
