"""Local daily accounting attempts, including failures, without broker queries."""
from contextlib import closing

import pandas as pd

import db


class BrokerQueryCounter:
    METHODS = frozenset({'list_positions', 'list_position_detail', 'margin', 'account_balance',
        'list_profit_loss', 'list_profit_loss_detail', 'list_profit_loss_summary',
        'list_settlements', 'settlements', 'trading_limits'})

    def __init__(self, path, mode, *, clock):
        self.path, self.mode, self.clock = path, mode, clock
        self.error = None
        self.unrecorded = 0
        with db.session(path) as conn:
            conn.execute('''CREATE TABLE IF NOT EXISTS broker_accounting_queries (
                day TEXT NOT NULL, mode TEXT NOT NULL, method TEXT NOT NULL,
                attempts INTEGER NOT NULL, last_attempt_at TEXT NOT NULL,
                PRIMARY KEY (day, mode, method))''')
            conn.commit()

    def _now(self):
        stamp = pd.Timestamp(self.clock())
        return stamp.tz_localize('Asia/Taipei') if stamp.tzinfo is None else stamp.tz_convert('Asia/Taipei')

    def record(self, method):
        stamp = self._now()
        try:
            # Count attempts before I/O, including timeouts. No args, account
            # identifiers, credentials, or arbitrary exception text are stored.
            with closing(db.connect(self.path, timeout=.05)) as conn:
                conn.execute('''INSERT INTO broker_accounting_queries VALUES (?,?,?,1,?)
                    ON CONFLICT(day,mode,method) DO UPDATE SET
                    attempts=attempts+1,last_attempt_at=excluded.last_attempt_at''',
                    (stamp.date().isoformat(), self.mode, method, stamp.isoformat()))
                conn.commit()
        except Exception as error:
            self.error = type(error).__name__
            self.unrecorded += 1

    def snapshot(self):
        day = self._now().date().isoformat()
        with db.read_session(self.path) as conn:
            rows = conn.execute('SELECT method,attempts,last_attempt_at FROM broker_accounting_queries '
                'WHERE day=? AND mode=? ORDER BY method', (day, self.mode)).fetchall()
        return dict(day=day, timezone='Asia/Taipei', scope='local_database', mode=self.mode,
            total=sum(row['attempts'] for row in rows), by_method={row['method']: row['attempts'] for row in rows},
            last_attempt_at=max((row['last_attempt_at'] for row in rows), default=None),
            error=self.error, unrecorded_attempts=self.unrecorded)
