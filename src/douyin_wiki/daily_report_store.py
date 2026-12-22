"""SQLite ownership and retained sources for daily creator reports."""

DAILY_REPORT_SCHEMA = """
CREATE TABLE IF NOT EXISTS creator_daily_index_pending (id INTEGER PRIMARY KEY CHECK(id=1));
CREATE TABLE IF NOT EXISTS creator_daily_profile_pending (
    creator_id TEXT PRIMARY KEY REFERENCES creators(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS creator_daily_schedule (
    id INTEGER PRIMARY KEY CHECK(id=1),
    sources TEXT NOT NULL,
    daily_time TEXT NOT NULL,
    timezone TEXT NOT NULL,
    gateway_context TEXT,
    window_start TEXT,
    next_run_at TEXT
);
CREATE TABLE IF NOT EXISTS creator_daily_reports (
    day TEXT PRIMARY KEY,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    timezone TEXT NOT NULL,
    dirty INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'queued',
    markdown TEXT NOT NULL DEFAULT '',
    file_index INTEGER NOT NULL DEFAULT 0,
    detached_markdown TEXT
);
CREATE TABLE IF NOT EXISTS creator_daily_sources (
    day TEXT NOT NULL REFERENCES creator_daily_reports(day),
    position INTEGER NOT NULL,
    source TEXT NOT NULL,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs_v17(id),
    PRIMARY KEY(day, position)
);
CREATE INDEX IF NOT EXISTS idx_daily_sources_url ON creator_daily_sources(source,day);
CREATE TABLE IF NOT EXISTS creator_daily_reused_entries (
    job_id TEXT NOT NULL REFERENCES creator_daily_sources(job_id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    PRIMARY KEY(job_id,work_id)
);
CREATE TABLE IF NOT EXISTS creator_daily_deliveries (
    day TEXT PRIMARY KEY REFERENCES creator_daily_reports(day),
    gateway_context TEXT NOT NULL,
    job_id TEXT UNIQUE REFERENCES jobs_v17(id)
);
CREATE INDEX IF NOT EXISTS idx_creator_run_child ON creator_run_items(child_job_id);
CREATE INDEX IF NOT EXISTS idx_creator_run_work ON creator_run_items(work_id,job_id);
CREATE INDEX IF NOT EXISTS idx_daily_retryable_job ON jobs_v17(status)
WHERE kind='creator_import' AND json_extract(artifacts_json,'$.creator_action')='daily_report'
  AND json_extract(artifacts_json,'$.inventory_partial')=1;
CREATE VIEW IF NOT EXISTS creator_daily_pending_retries AS
    SELECT s.day,s.job_id,
           CASE WHEN json_type(j.artifacts_json,'$.daily_retry_at') IS NULL
                THEN strftime('%Y-%m-%dT%H:%M:%S+00:00',
                              json_extract(j.artifacts_json,'$.window_end'),'+15 minutes')
                ELSE json_extract(j.artifacts_json,'$.daily_retry_at') END AS retry_at
    FROM jobs_v17 j JOIN creator_daily_sources s ON s.job_id=j.id
    WHERE j.kind='creator_import'
      AND json_extract(j.artifacts_json,'$.creator_action')='daily_report'
      AND json_extract(j.artifacts_json,'$.inventory_partial')=1
      AND j.status IN ('monitoring','completed_with_warnings','failed')
      AND NOT coalesce(json_extract(j.artifacts_json,'$.user_deleted'),0)
      AND NOT coalesce(json_extract(j.artifacts_json,'$.cancel_requested'),0)
      AND EXISTS (SELECT 1 FROM creator_daily_schedule WHERE next_run_at IS NOT NULL);
CREATE TABLE IF NOT EXISTS creator_daily_history (
    job_id TEXT PRIMARY KEY,
    day TEXT NOT NULL REFERENCES creator_daily_reports(day),
    position INTEGER NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    error_message TEXT,
    result_json TEXT NOT NULL,
    creator_id TEXT,
    nickname TEXT,
    canonical_url TEXT,
    UNIQUE(day,position)
);
CREATE TABLE IF NOT EXISTS creator_daily_history_works (
    job_id TEXT NOT NULL REFERENCES creator_daily_history(job_id) ON DELETE CASCADE,
    work_id TEXT NOT NULL,
    title TEXT NOT NULL,
    published_at TEXT NOT NULL,
    child_job_id TEXT,
    PRIMARY KEY(job_id,work_id)
);
CREATE INDEX IF NOT EXISTS idx_daily_history_work ON creator_daily_history_works(work_id);
CREATE INDEX IF NOT EXISTS idx_daily_history_child ON creator_daily_history_works(child_job_id);
CREATE VIEW IF NOT EXISTS creator_daily_scans AS
    SELECT s.job_id,s.day,s.position,s.source,j.status,j.error_message,j.result_json,
           c.id AS creator_id,c.nickname,c.canonical_url,0 AS archived
    FROM creator_daily_sources s JOIN jobs_v17 j ON j.id=s.job_id
    LEFT JOIN creators c ON c.id=json_extract(j.artifacts_json,'$.creator_id')
    UNION ALL
    SELECT job_id,day,position,source,status,error_message,result_json,
           creator_id,nickname,canonical_url,1 AS archived FROM creator_daily_history;
CREATE VIEW IF NOT EXISTS creator_daily_work_refs AS
    SELECT s.day,r.job_id,r.work_id,w.title,w.published_at,r.child_job_id
    FROM creator_daily_sources s JOIN creator_run_items r ON r.job_id=s.job_id
    JOIN creator_works w ON w.creator_id=r.creator_id AND w.work_id=r.work_id
    UNION ALL
    SELECT h.day,w.job_id,w.work_id,w.title,w.published_at,w.child_job_id
    FROM creator_daily_history h JOIN creator_daily_history_works w ON w.job_id=h.job_id;
CREATE VIEW IF NOT EXISTS creator_run_inventory AS
    SELECT r.job_id,r.ordinal,r.is_new,w.*,
           CASE WHEN s.job_id IS NULL THEN w.decision
                WHEN w.entry_id IS NOT NULL THEN 'imported' ELSE 'selected' END AS run_decision
    FROM creator_run_items r JOIN creator_works w
      ON w.creator_id=r.creator_id AND w.work_id=r.work_id
    LEFT JOIN creator_daily_sources s ON s.job_id=r.job_id;
CREATE TRIGGER IF NOT EXISTS refresh_creator_daily_report AFTER UPDATE OF status ON jobs_v17
WHEN NEW.status != OLD.status
BEGIN
    UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
        SELECT day FROM creator_daily_sources WHERE job_id=NEW.id
        UNION
        SELECT s.day FROM creator_daily_sources s JOIN creator_run_items r ON r.job_id=s.job_id
        WHERE r.child_job_id=NEW.id
    );
END;
CREATE TRIGGER IF NOT EXISTS refresh_archived_daily_child AFTER UPDATE OF status ON jobs_v17
WHEN NEW.status != OLD.status
BEGIN
    UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
        SELECT h.day FROM creator_daily_history_works w JOIN creator_daily_history h
        ON h.job_id=w.job_id WHERE w.child_job_id=NEW.id
    );
END;
CREATE TRIGGER IF NOT EXISTS refresh_daily_removed_entry AFTER DELETE ON entries
BEGIN
    UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
        SELECT day FROM creator_daily_work_refs WHERE work_id=OLD.video_id
    );
END;
CREATE TRIGGER IF NOT EXISTS refresh_daily_added_entry AFTER INSERT ON entries
BEGIN
    UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
        SELECT day FROM creator_daily_work_refs WHERE work_id=NEW.video_id
    );
END;
CREATE TRIGGER IF NOT EXISTS refresh_daily_scan_flags AFTER UPDATE OF artifacts_json ON jobs_v17
WHEN json_extract(NEW.artifacts_json,'$.user_deleted') IS NOT
     json_extract(OLD.artifacts_json,'$.user_deleted')
  OR json_extract(NEW.artifacts_json,'$.cancel_requested') IS NOT
     json_extract(OLD.artifacts_json,'$.cancel_requested')
BEGIN
    UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
        SELECT day FROM creator_daily_sources WHERE job_id=NEW.id
    );
END;
CREATE TRIGGER IF NOT EXISTS refresh_daily_corrected_transcript
AFTER UPDATE OF artifacts_json ON jobs_v17
WHEN NEW.status='awaiting_agent_analysis' AND
     json_extract(NEW.artifacts_json,'$.transcript_corrected') IS NOT
     json_extract(OLD.artifacts_json,'$.transcript_corrected')
BEGIN
    UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
        SELECT day FROM creator_daily_work_refs WHERE child_job_id=NEW.id
    );
END;
CREATE TRIGGER IF NOT EXISTS refresh_daily_entry_analysis
AFTER UPDATE OF data_json,summary,source_path,title ON entries
WHEN NEW.title IS NOT OLD.title OR NEW.source_path IS NOT OLD.source_path OR
     NEW.summary IS NOT OLD.summary OR
     json_extract(NEW.data_json,'$.analysis') IS NOT json_extract(OLD.data_json,'$.analysis')
BEGIN
    UPDATE creator_daily_reports SET dirty=1 WHERE day IN (
        SELECT day FROM creator_daily_work_refs WHERE work_id=NEW.video_id
    );
END;
"""


def migrate_existing_reports(conn) -> None:
    # Before per-work reuse was recorded, a dispatched daily item without a child was
    # either satisfied by an existing entry or explicitly listed as an option conflict.
    conn.execute(
        """INSERT OR IGNORE INTO creator_daily_reused_entries(job_id,work_id)
           SELECT r.job_id,r.work_id FROM creator_daily_sources s JOIN jobs_v17 j ON j.id=s.job_id
           JOIN creator_run_items r ON r.job_id=j.id
           WHERE r.child_job_id IS NULL AND json_type(j.result_json,'$.child_job_ids')='array'
             AND NOT EXISTS (SELECT 1 FROM json_each(j.result_json,'$.capture_conflicts') c
                             WHERE c.value=r.work_id)"""
    )
    conn.execute(
        """INSERT OR IGNORE INTO creator_daily_deliveries(day,gateway_context)
           SELECT s.day,json_extract(j.request_json,'$.gateway_context')
           FROM creator_daily_sources s JOIN jobs_v17 j ON j.id=s.job_id
           JOIN creator_daily_reports d ON d.day=s.day
           WHERE (d.status IN ('queued','monitoring') OR j.status='monitoring')
             AND json_type(j.request_json,'$.gateway_context')='object' ORDER BY s.position"""
    )
    conn.execute("UPDATE creator_daily_reports SET dirty=1")


def archive_daily_source(conn, job_id: str) -> None:
    """Keep the source and video identities when a user removes batch history."""
    if not conn.execute(
        "SELECT 1 FROM creator_daily_sources WHERE job_id=?", (job_id,)
    ).fetchone():
        return
    conn.execute(
        """INSERT INTO creator_daily_history
           (job_id,day,position,source,status,error_message,result_json,
            creator_id,nickname,canonical_url)
           SELECT job_id,day,position,source,status,error_message,result_json,
                  creator_id,nickname,canonical_url
           FROM creator_daily_scans WHERE job_id=? AND archived=0""", (job_id,),
    )
    conn.execute(
        """INSERT INTO creator_daily_history_works(job_id,work_id,title,published_at,child_job_id)
           SELECT job_id,work_id,title,published_at,child_job_id FROM creator_daily_work_refs
           WHERE job_id=?""", (job_id,),
    )
    conn.execute(
        "UPDATE creator_daily_reports SET dirty=1 "
        "WHERE day=(SELECT day FROM creator_daily_sources WHERE job_id=?)", (job_id,),
    )
    conn.execute("DELETE FROM creator_daily_sources WHERE job_id=?", (job_id,))
