BEGIN;
CREATE SCHEMA IF NOT EXISTS capture;
REVOKE ALL ON SCHEMA capture FROM PUBLIC;

CREATE TABLE capture.datasets (
    dataset_id uuid PRIMARY KEY,
    slug text UNIQUE NOT NULL CHECK (slug ~ '^[a-z0-9]+(-[a-z0-9]+)*$'),
    title text NOT NULL,
    description text NOT NULL DEFAULT '',
    revision bigint NOT NULL DEFAULT 1,
    exported_revision bigint NOT NULL DEFAULT 0
);
CREATE TABLE capture.members (
    dataset_id uuid REFERENCES capture.datasets NOT NULL,
    subject_id text NOT NULL,
    role text NOT NULL CHECK (role IN ('viewer', 'uploader', 'manager')),
    PRIMARY KEY (dataset_id, subject_id)
);
CREATE TABLE capture.folders (
    folder_id uuid PRIMARY KEY,
    dataset_id uuid REFERENCES capture.datasets NOT NULL,
    parent_id uuid,
    name text NOT NULL,
    version bigint NOT NULL DEFAULT 1,
    UNIQUE (dataset_id, folder_id),
    FOREIGN KEY (dataset_id, parent_id) REFERENCES capture.folders (dataset_id, folder_id)
);
CREATE UNIQUE INDEX folders_root_name ON capture.folders (dataset_id, name) WHERE parent_id IS NULL;
CREATE UNIQUE INDEX folders_child_name ON capture.folders (dataset_id, parent_id, name) WHERE parent_id IS NOT NULL;

CREATE TABLE capture.sessions (
    capture_id uuid PRIMARY KEY,
    dataset_id uuid REFERENCES capture.datasets NOT NULL,
    folder_id uuid,
    title text,
    source_session_id text,
    capture_status text CHECK (capture_status IN ('completed', 'aborted')),
    captured_at timestamptz,
    mode text,
    num_frames integer,
    grade text,
    total_bytes bigint NOT NULL CHECK (total_bytes >= 0),
    manifest jsonb,
    integrity_state text CHECK (integrity_state IN ('verified', 'damaged')),
    published_at timestamptz,
    deleted_at timestamptz,
    version bigint NOT NULL DEFAULT 1,
    FOREIGN KEY (dataset_id, folder_id) REFERENCES capture.folders (dataset_id, folder_id),
    CHECK (published_at IS NULL OR (captured_at IS NOT NULL AND capture_status IS NOT NULL))
);
CREATE INDEX sessions_folder_page ON capture.sessions
    (dataset_id, folder_id, capture_status, captured_at DESC, capture_id DESC)
    WHERE published_at IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX sessions_dataset_page ON capture.sessions
    (dataset_id, capture_status, captured_at DESC, capture_id DESC)
    WHERE published_at IS NOT NULL AND deleted_at IS NULL;
CREATE INDEX sessions_folder_occupancy ON capture.sessions (dataset_id, folder_id);
CREATE INDEX sessions_trash_page ON capture.sessions (dataset_id, captured_at DESC, capture_id DESC)
    WHERE deleted_at IS NOT NULL;

CREATE TABLE capture.uploads (
    upload_id uuid PRIMARY KEY,
    capture_id uuid UNIQUE REFERENCES capture.sessions NOT NULL,
    subject_id text NOT NULL,
    client_upload_id uuid NOT NULL,
    purpose text NOT NULL CHECK (purpose IN ('archive', 'diagnostic')),
    request_hash char(64) NOT NULL,
    inventory_sha256 char(64) NOT NULL,
    state text NOT NULL CHECK (state IN ('pending', 'uploading', 'finalizing', 'received', 'failed', 'canceled', 'expired')),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    lease_token uuid,
    lease_until timestamptz,
    attempts integer NOT NULL DEFAULT 0,
    last_error jsonb,
    validation jsonb,
    receipt jsonb,
    UNIQUE (subject_id, client_upload_id),
    CHECK ((state = 'received') = (receipt IS NOT NULL))
);
CREATE INDEX uploads_state_lease ON capture.uploads (state, lease_until);
CREATE INDEX uploads_expiration ON capture.uploads (expires_at) WHERE state IN ('pending', 'uploading');

CREATE TABLE capture.files (
    file_id uuid PRIMARY KEY,
    capture_id uuid REFERENCES capture.sessions NOT NULL,
    path text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('manifest', 'journal', 'imu', 'image', 'depth', 'confidence')),
    frame_id integer,
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    sha256 char(64) NOT NULL,
    staging_key text UNIQUE,
    verified_at timestamptz,
    object_key text UNIQUE,
    UNIQUE (capture_id, path)
);
CREATE INDEX files_frame ON capture.files (capture_id, kind, frame_id);

CREATE TABLE capture.frames (
    capture_id uuid REFERENCES capture.sessions NOT NULL,
    frame_id integer NOT NULL,
    timestamp_ns bigint NOT NULL,
    rgb_timestamp_ns bigint,
    depth_timestamp_ns bigint,
    width integer NOT NULL,
    height integer NOT NULL,
    PRIMARY KEY (capture_id, frame_id)
);
CREATE TABLE capture.previews (
    capture_id uuid PRIMARY KEY REFERENCES capture.sessions,
    state text NOT NULL CHECK (state IN ('pending', 'ready', 'failed', 'none')),
    cover_key text,
    source_frame_id integer,
    attempts integer NOT NULL DEFAULT 0,
    next_retry_at timestamptz,
    last_error jsonb,
    lease_token uuid,
    lease_until timestamptz
);
COMMIT;
