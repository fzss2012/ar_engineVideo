BEGIN;
DROP TABLE capture.previews, capture.frames, capture.files, capture.uploads,
    capture.sessions, capture.folders, capture.members, capture.datasets;
DROP SCHEMA capture;
COMMIT;
