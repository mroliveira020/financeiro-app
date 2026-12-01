"""Concorrência limitada para o backend web do portal."""

import os

portal = (
    os.environ.get("APP_ENV") == "production"
    and os.environ.get("ENABLE_SQL_ENDPOINT", "").lower() == "false"
)
worker_class = "gthread" if portal else "sync"
threads = 2 if portal else 1


def post_worker_init(worker):
    if not portal:
        return

    from time import perf_counter

    from psycopg2 import Error
    from models import verificar_schema_lista_prospeccao

    inicio = perf_counter()
    flask_app = worker.app.wsgi()
    flask_app.config["PROSPECCAO_INICIO_WORKER"] = inicio
    try:
        pronto = verificar_schema_lista_prospeccao()
    except Error:
        worker.log.warning("prospeccao_preparo_banco_indisponivel")
        return

    flask_app.config["PROSPECCAO_PREPARO_MS"] = round((perf_counter() - inicio) * 1000, 1)
    worker.log.info("prospeccao_preparo schema_pronto=%s ms=%s", pronto, flask_app.config["PROSPECCAO_PREPARO_MS"])
