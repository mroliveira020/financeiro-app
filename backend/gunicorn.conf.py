"""Concorrência limitada para o backend web do portal."""

import os

portal = (
    os.environ.get("APP_ENV") == "production"
    and os.environ.get("ENABLE_SQL_ENDPOINT", "").lower() == "false"
)
worker_class = "gthread" if portal else "sync"
threads = 2 if portal else 1
