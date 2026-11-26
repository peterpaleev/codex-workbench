"""Read Radius subscription eligibility over a private systemd socket."""

import os
import re
import socket
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path


TELEGRAM_ID = re.compile(rb"[1-9][0-9]{0,15}\n")


def as_utc(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def active_subscription(database, telegram_id, now=None):
    now = datetime.now(timezone.utc) if now is None else now
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.5)) as db:
        db.execute("PRAGMA query_only = ON")
        db.execute("PRAGMA trusted_schema = OFF")
        db.execute("BEGIN")
        account = db.execute(
            """SELECT id, subscription_plan, subscription_status,
                     subscription_expires_at, subscription_started_at
              FROM users WHERE telegram_id = ?""",
            (telegram_id,),
        ).fetchone()
        if not account:
            return False
        user_id, plan, status, expires_at, started_at = account
        expiry = as_utc(expires_at) if expires_at else None
        if status != "active" or (expiry is not None and expiry <= now):
            return False
        if plan == "unlimited":
            return True
        primary = db.execute(
            """SELECT gb_quota FROM device_accounts WHERE user_id = ? AND device_kind = 'primary'
               ORDER BY id LIMIT 1""",
            (user_id,),
        ).fetchone()
        quota = int(primary[0] or 0) if primary else 0
        if quota <= 0:
            return True
        period_start = as_utc(started_at) if started_at else None
        if period_start is None and expiry is not None:
            period_start = expiry - timedelta(days=30)
        query = """SELECT coalesce(sum(bytes_up + bytes_down), 0) FROM usage_points
                   WHERE device_id IN (
                       SELECT id FROM device_accounts WHERE user_id = ? AND device_kind = 'primary'
                   )"""
        parameters = [user_id]
        if period_start is not None:
            query += " AND sampled_at >= ?"
            parameters.append(period_start.strftime("%Y-%m-%d %H:%M:%S.%f"))
        used_bytes = db.execute(query, parameters).fetchone()[0]
        return used_bytes < quota * 1024**3


def serve_connection(connection, database):
    with connection:
        connection.settimeout(0.75)
        try:
            with connection.makefile("rb") as request:
                raw_id = request.readline(18)
            if not TELEGRAM_ID.fullmatch(raw_id) or int(raw_id) >= 2**52:
                connection.sendall(b"deny\n")
                return
            allowed = active_subscription(database, int(raw_id))
            connection.sendall(b"allow\n" if allowed else b"deny\n")
        except (OSError, ValueError, sqlite3.Error):
            # An empty reply is treated as a failed check by the web service.
            return


def main():
    if os.environ.get("LISTEN_FDS") != "1" or os.environ.get("LISTEN_PID") != str(os.getpid()):
        raise RuntimeError("Run using the workbench-entitlements systemd socket")
    database = Path(os.environ["WORKBENCH_RADIUS_DATABASE"])
    if not database.is_absolute():
        raise RuntimeError("Set WORKBENCH_RADIUS_DATABASE to an absolute database path")
    with socket.socket(fileno=3) as listener:
        while True:
            connection, _ = listener.accept()
            serve_connection(connection, database)


if __name__ == "__main__":
    main()
