import os
import threading

import psycopg2
from psycopg2 import extras, pool
from dotenv import load_dotenv

# Carregar variáveis do arquivo .env
load_dotenv()

_POOL_LOCK = threading.Lock()
_POOL = None


class ConnectionWrapper:
    def __init__(self, conn, pool_obj):
        self._conn = conn
        self._pool = pool_obj

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def close(self, *, discard=False):
        if self._conn is None:
            return
        try:
            if not discard and not self._conn.closed:
                self._conn.rollback()
        except psycopg2.Error:
            discard = True
        finally:
            self._pool.putconn(self._conn, close=discard)
            self._conn = None


def limites_pool(portal_producao):
    piso = 2 if portal_producao else 1
    minimo = max(piso, int(os.getenv("DB_POOL_MIN", str(piso))))
    maximo = max(minimo, int(os.getenv("DB_POOL_MAX", "5")))
    return minimo, maximo


def minimo_pool_ativo():
    return _POOL.minconn if _POOL is not None else None


def _init_pool():
    global _POOL
    if _POOL is not None:
        return _POOL

    with _POOL_LOCK:
        if _POOL is None:
            portal_producao = (
                os.getenv("APP_ENV") == "production"
                and os.getenv("ENABLE_SQL_ENDPOINT", "").lower() == "false"
            )
            min_conn, max_conn = limites_pool(portal_producao)

            conn_params = {
                "host": os.getenv("DB_HOST"),
                "database": os.getenv("DB_NAME"),
                "user": os.getenv("DB_USER"),
                "password": os.getenv("DB_PASSWORD"),
                "port": os.getenv("DB_PORT", "5432"),
            }

            if portal_producao:
                conn_params.update(
                    connect_timeout=5, keepalives=1, keepalives_idle=30,
                    keepalives_interval=10, keepalives_count=3,
                )
            _POOL = pool.ThreadedConnectionPool(min_conn, max_conn, **conn_params)
    return _POOL


def conectar(*, autocommit=False):
    """Obtém conexão (pooling) com cursor DictCursor."""
    pool_obj = _init_pool()
    conn = pool_obj.getconn()
    try:
        conn.autocommit = autocommit
        cursor = conn.cursor(cursor_factory=extras.DictCursor)
    except psycopg2.Error:
        pool_obj.putconn(conn, close=True)
        raise
    return ConnectionWrapper(conn, pool_obj), cursor
