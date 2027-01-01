"""Monitor-owned tick delivery. No indicator calculation or broker calls."""
from contextlib import closing
from pathlib import Path
import sqlite3
import threading
import time

import pandas as pd

import db
import market_health as mh


class TickTransfer:
    def __init__(self, conn, config, settings):
        self.conn, self.config, self.settings = conn, config, settings
        self.path = Path(config.fetcher_db).resolve()

    def read(self, source, now):
        path = self.path
        self.advanced = False
        self._risk_ticks = []
        self._risk_tick_offset = None
        if source.execute("SELECT 1 FROM sqlite_master WHERE name='market_risk_ticks'").fetchone():
            identity = source.execute('SELECT identity FROM market_storage_identity WHERE singleton=1').fetchone()[0]
            key = (str(path) + ':' + identity, self.config.code, self.config.mode)
            offset = self.conn.execute('SELECT seq FROM monitor_tick_offsets WHERE source=? AND code=? AND mode=?', key).fetchone()
            # Recovery must not replay obsolete ticks as live exits, or
            # let an old backlog delay the current tape and latest quote.
            high = source.execute('SELECT MAX(seq) FROM market_risk_ticks WHERE code=? AND mode=?',
                                  (self.config.code, self.config.mode)).fetchone()[0]
            if high is not None:
                self._risk_tick_offset = (*key, high)
                self.advanced = not offset or offset[0] != high
                if self.advanced:
                    self._risk_ticks = source.execute('''SELECT * FROM market_risk_ticks
                        WHERE code=? AND mode=? AND seq>? AND received_at>=? ORDER BY seq''',
                        (self.config.code, self.config.mode, offset[0] if offset else 0,
                         mh.iso(now - pd.Timedelta(seconds=self.settings.tick_stale_seconds)))).fetchall()

    def insert(self, ticks):
        columns = ('tick_id','code','mode','price','quote_at','received_at','instance','generation')
        self.conn.executemany('''INSERT OR IGNORE INTO market_risk_ticks
            (tick_id,code,mode,price,quote_at,received_at,instance,generation)
            VALUES (?,?,?,?,?,?,?,?)''', (tuple(row[key] for key in columns) for row in ticks))

    def stage(self):
        """Release the shared DB writer between small tick batches.

        Consumers use the head committed with the quote below, so partially
        staged ticks stay invisible to protection even across a failed import.
        """
        if not self._risk_ticks:
            return
        pair = (self.config.code, self.config.mode)
        with self.conn:
            self.conn.execute('''INSERT OR IGNORE INTO market_risk_tick_heads
                SELECT ?,?,COALESCE(MAX(seq),0) FROM market_risk_ticks WHERE code=? AND mode=?''', (*pair, *pair))
        for start in range(0, len(self._risk_ticks), 256):
            with self.conn:
                self.insert(self._risk_ticks[start:start + 256])

    def publish(self, quotes):
        self.conn.executemany('''INSERT OR REPLACE INTO market_latest_quotes
            VALUES (?,?,?,?,?,?,?,?)''', [tuple(row) for row in quotes if row['code'] == self.config.code])
        if self._risk_tick_offset:
            self.conn.execute('INSERT OR REPLACE INTO monitor_tick_offsets VALUES (?,?,?,?)', self._risk_tick_offset)
            self.conn.execute('''INSERT OR REPLACE INTO market_risk_tick_heads
                SELECT ?,?,MAX(seq) FROM market_risk_ticks WHERE code=? AND mode=?''',
                (self.config.code, self.config.mode, self.config.code, self.config.mode))

    def copy_latest(self, source, now):
        pair = self.config.code, self.config.mode
        # Release the acquisition snapshot before taking any shared writer.
        with source:
            source.execute('BEGIN')
            quotes = source.execute('SELECT * FROM market_latest_quotes WHERE code=? AND mode=?', pair).fetchall()
            self.read(source, now)
        if not self._risk_ticks:
            old = self.conn.execute('SELECT * FROM market_latest_quotes WHERE code=? AND mode=?', pair).fetchone()
            if (not quotes or old and tuple(old) == tuple(quotes[0])) and not self.advanced:
                return
        if len(self._risk_ticks) > 256:
            self.stage()
        with self.conn:
            if 0 < len(self._risk_ticks) <= 256:
                self.insert(self._risk_ticks)
            self.publish(quotes)


class MonitorTickWorker:
    """Separate connections and cursor, bounded retries, no ownership beyond monitor shutdown."""
    def __init__(self, config, settings, clock):
        self.config, self.settings, self.clock = config, settings, clock
        self.stop = threading.Event()
        self.last_ok = float('-inf')
        self.error = None
        self.thread = threading.Thread(target=self.run, name='monitor-ticks-' + config.code, daemon=True)

    def start(self):
        self.thread.start()

    def healthy(self):
        return (self.thread.is_alive() and self.error is None
                and time.monotonic() - self.last_ok < self.settings.tick_stale_seconds)

    def run(self):
        while not self.stop.is_set():
            try:
                with closing(db.connect(self.config.db_path, timeout=.5)) as conn:
                    transfer = TickTransfer(conn, self.config, self.settings)
                    with db.read_session(transfer.path) as source:
                        original = transfer.path.stat()
                        while not self.stop.is_set():
                            current = transfer.path.stat()
                            if (original.st_dev, original.st_ino) != (current.st_dev, current.st_ino):
                                break
                            transfer.copy_latest(source, pd.Timestamp(self.clock()))
                            self.last_ok = time.monotonic()
                            self.error = None
                            self.stop.wait(.025)
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
                self.error = type(error).__name__
                self.stop.wait(.2)

    def close(self):
        self.stop.set()
        self.thread.join()
