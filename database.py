import os
import datetime
import psycopg2
import psycopg2.pool
import psycopg2.extras

_db_pool = None


def get_connection_pool():
    global _db_pool
    if _db_pool is None:
        raw_url = os.environ.get("DB_URL") or os.environ.get("DATABASE_URL") or ""
        clean_url = raw_url.strip().strip('"').strip("'").strip()
        if not clean_url:
            raise RuntimeError("DB_URL veya DATABASE_URL ortam değişkeni tanımlı değil.")
        _db_pool = psycopg2.pool.ThreadedConnectionPool(
            1,
            15,
            clean_url,
            connect_timeout=5,
            options="-c client_encoding=UTF8",
        )
    return _db_pool


def get_db():
    pool = get_connection_pool()
    return pool.getconn()


def release_db(conn):
    if conn is None:
        return
    try:
        pool = get_connection_pool()
        pool.putconn(conn)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def init_db():
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                        uid BIGINT PRIMARY KEY,
                        username TEXT,
                        interval_seconds INTEGER DEFAULT 15,
                        loop_interval_seconds INTEGER DEFAULT 240,
                        is_running INTEGER DEFAULT 0,
                        custom_ad_text TEXT DEFAULT ''
                    )"""
        )

        c.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                        session_name TEXT PRIMARY KEY,
                        uid BIGINT,
                        phone TEXT,
                        session_string TEXT,
                        username TEXT DEFAULT '',
                        custom_text TEXT DEFAULT '',
                        custom_entities TEXT DEFAULT '',
                        delay_seconds INTEGER DEFAULT 15,
                        loop_seconds INTEGER DEFAULT 240,
                        is_running INTEGER DEFAULT 0
                    )"""
        )

        try:
            c.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS is_running INTEGER DEFAULT 0;")
            c.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS custom_entities TEXT DEFAULT '';")
            c.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS delay_seconds INTEGER DEFAULT 15;")
            c.execute("ALTER TABLE sessions ADD COLUMN IF NOT EXISTS loop_seconds INTEGER DEFAULT 240;")
            conn.commit()
        except Exception:
            conn.rollback()

        c.execute(
            """CREATE TABLE IF NOT EXISTS licenses (
                        code TEXT PRIMARY KEY,
                        duration_days INTEGER,
                        is_used INTEGER DEFAULT 0,
                        used_by BIGINT DEFAULT 0,
                        status TEXT DEFAULT 'active',
                        note TEXT DEFAULT 'İsimsiz'
                    )"""
        )

        c.execute(
            """CREATE TABLE IF NOT EXISTS user_licenses (
                        uid BIGINT PRIMARY KEY,
                        expires_at TIMESTAMP
                    )"""
        )

        c.execute(
            """CREATE TABLE IF NOT EXISTS account_blacklist (
                        session_name TEXT,
                        group_id TEXT,
                        PRIMARY KEY (session_name, group_id)
                    )"""
        )
        conn.commit()
        c.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db(conn)


def ensure_user(uid, username):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("SELECT uid FROM users WHERE uid = %s", (uid,))
        if not c.fetchone():
            c.execute("INSERT INTO users (uid, username) VALUES (%s, %s)", (uid, username))
            conn.commit()
        c.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db(conn)


def get_user(uid):
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        c.execute("SELECT * FROM users WHERE uid = %s", (uid,))
        row = c.fetchone()
        c.close()
        return dict(row) if row else {}
    finally:
        release_db(conn)


def set_user(uid, **kwargs):
    conn = get_db()
    try:
        c = conn.cursor()
        for key, val in kwargs.items():
            c.execute(f"UPDATE users SET {key} = %s WHERE uid = %s", (val, uid))
        conn.commit()
        c.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db(conn)


def save_session_db(uid, session_name, phone, session_string, username=""):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            """
            INSERT INTO sessions (session_name, uid, phone, session_string, username) 
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (session_name) 
            DO UPDATE SET uid = EXCLUDED.uid, phone = EXCLUDED.phone, session_string = EXCLUDED.session_string, username = EXCLUDED.username
        """,
            (session_name, uid, phone, session_string, username),
        )
        conn.commit()
        c.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db(conn)


def get_user_sessions_db(uid):
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        c.execute(
            "SELECT session_name, phone, session_string FROM sessions WHERE uid = %s", (uid,)
        )
        rows = c.fetchall()
        c.close()
        return [(row["session_name"], row["phone"], row["session_string"]) for row in rows]
    finally:
        release_db(conn)


def get_account_username(session_name):
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        c.execute("SELECT username FROM sessions WHERE session_name = %s", (session_name,))
        row = c.fetchone()
        c.close()
        return row["username"] if row and row["username"] else ""
    finally:
        release_db(conn)


def delete_session_db(session_name):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("DELETE FROM sessions WHERE session_name = %s", (session_name,))
        c.execute("DELETE FROM account_blacklist WHERE session_name = %s", (session_name,))
        conn.commit()
        c.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db(conn)


def set_account_custom_text(session_name, text):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute("UPDATE sessions SET custom_text = %s WHERE session_name = %s", (text, session_name))
        conn.commit()
        c.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db(conn)


def get_account_custom_text(session_name):
    conn = get_db()
    try:
        c = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        c.execute("SELECT custom_text FROM sessions WHERE session_name = %s", (session_name,))
        row = c.fetchone()
        c.close()
        return row["custom_text"] if row and row["custom_text"] else ""
    finally:
        release_db(conn)


def set_account_custom_entities(session_name, entities):
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute(
            "UPDATE sessions SET custom_entities = %s WHERE session_name = %s",
            (entities, session_name),
        )
        conn.commit()
        c.close()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        release_db(conn)


def
