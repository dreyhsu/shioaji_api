"""Persistent observation boxes, independent of order risk and computed S/R."""
ALERT_DEFAULTS = dict(enabled=True, top_enabled=True, bottom_enabled=True,
                      reverse_points=150., reentry_points=50.,
                      strength_window_minutes=15, strength_points=300., cooldown_minutes=0.)

SCHEMA = """
CREATE TABLE IF NOT EXISTS custom_notification_boxes (
    id TEXT PRIMARY KEY, mode TEXT NOT NULL, code TEXT NOT NULL,
    label TEXT NOT NULL, top REAL NOT NULL, bottom REAL NOT NULL,
    start_time INTEGER NOT NULL, end_time INTEGER NOT NULL,
    timeframe TEXT NOT NULL, enabled INTEGER NOT NULL,
    revision INTEGER NOT NULL, activated_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    CHECK(top > bottom AND bottom > 0), CHECK(end_time > start_time)
);
CREATE INDEX IF NOT EXISTS idx_custom_notification_boxes
    ON custom_notification_boxes(mode,code,enabled);
CREATE TABLE IF NOT EXISTS custom_box_alert_cursors (
    mode TEXT NOT NULL, code TEXT NOT NULL, box_id TEXT NOT NULL,
    revision INTEGER NOT NULL, last_bar TEXT NOT NULL,
    PRIMARY KEY(mode,code,box_id,revision)
);
"""


def load(conn, mode, code, *, enabled_only=False):
    # Reads remain compatible with an existing, not-yet-migrated DB.
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='custom_notification_boxes'").fetchone():
        return []
    sql = 'SELECT * FROM custom_notification_boxes WHERE mode=? AND code=?'
    if enabled_only:
        sql += ' AND enabled=1'
    return [dict(row) for row in conn.execute(sql + ' ORDER BY updated_at,id', (mode, code))]
