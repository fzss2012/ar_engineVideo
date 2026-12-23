\set ON_ERROR_STOP on
GRANT CONNECT ON DATABASE :"DBNAME" TO :"runtime_role";
GRANT USAGE ON SCHEMA capture TO :"runtime_role";
GRANT SELECT, INSERT, UPDATE ON capture.datasets, capture.members, capture.folders, capture.sessions,
    capture.uploads, capture.files, capture.frames, capture.previews TO :"runtime_role";
GRANT DELETE ON capture.folders, capture.members TO :"runtime_role";
