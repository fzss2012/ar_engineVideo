\set ON_ERROR_STOP on
GRANT SELECT ON capture.auth_accounts TO :"runtime_role";
GRANT SELECT, INSERT, UPDATE, DELETE ON capture.auth_sessions, capture.auth_refresh_tokens,
    capture.auth_login_limits TO :"runtime_role";
