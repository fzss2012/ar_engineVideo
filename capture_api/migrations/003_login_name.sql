BEGIN;

ALTER TABLE capture.auth_accounts ADD COLUMN login_name text;
CREATE UNIQUE INDEX auth_accounts_login_name
    ON capture.auth_accounts ((COALESCE(login_name, subject_id)));

COMMIT;
