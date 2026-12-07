"""FastAPI application factory + lifespan."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from middleware_monitor.api import (
    auth as api_auth,
)
from middleware_monitor.api import (
    backup as api_backup,
)
from middleware_monitor.api import (
    branding as api_branding,
)
from middleware_monitor.api import (
    collections as api_collections,
)
from middleware_monitor.api import (
    config as api_config,
)
from middleware_monitor.api import (
    dashboard as api_dashboard,
)
from middleware_monitor.api import (
    devices as api_devices,
)
from middleware_monitor.api import (
    equipamentos as api_equipamentos,
)
from middleware_monitor.api import (
    extension_configurator as api_extension_configurator,
)
from middleware_monitor.api import (
    logs as api_logs,
)
from middleware_monitor.api import (
    mqtt as api_mqtt,
)
from middleware_monitor.api import (
    noc as api_noc,
)
from middleware_monitor.api import (
    system as api_system,
)
from middleware_monitor.api import (
    uscdiag as api_uscdiag,
)
from middleware_monitor.core import resources
from middleware_monitor.core.db import init_engine
from middleware_monitor.core.logging import configure_logging, get_logger
from middleware_monitor.core.scheduler import (
    get_scheduler,
)
from middleware_monitor.core.scheduler import (
    shutdown as scheduler_shutdown,
)
from middleware_monitor.core.scheduler import (
    start as scheduler_start,
)
from middleware_monitor.domain.mqtt.service import get_ingestor
from middleware_monitor.integrations.extension_configurator.vendors import (
    VendorConfigError,
)
from middleware_monitor.jobs import register_all
from middleware_monitor.settings import get_settings
from middleware_monitor.version import __version__
from middleware_monitor.web import pages as web_pages
from middleware_monitor.web.static_files import ResilientStaticFiles

log = get_logger("app")


# CSP em modo *Report-Only*: o navegador NÃO bloqueia nada — apenas reporta
# violações no console. Serve para medir a superfície atual (Tailwind Play CDN
# inline, jsdelivr, estilos inline) antes de, no futuro, endurecer e impor uma
# CSP real. A política reflete o uso atual para não gerar ruído, mas já fixa
# object-src/base-uri/frame-ancestors (não usados → seguro).
_CSP_REPORT_ONLY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "img-src 'self' data:; "
    "font-src 'self' data: https://cdn.jsdelivr.net; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'"
)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        path = request.url.path
        if path.startswith("/api"):
            response.headers.setdefault("Cache-Control", "no-store")
        elif path.startswith("/static"):
            # Assets revalidam a cada load (ETag/Last-Modified → 304 quando não
            # mudou, refetch quando muda). Evita servir JS/CSS/módulos antigos
            # do cache do navegador após um deploy/reinício.
            response.headers.setdefault("Cache-Control", "no-cache")
        else:
            # Só nos documentos HTML (não /api, não /static).
            response.headers.setdefault(
                "Content-Security-Policy-Report-Only", _CSP_REPORT_ONLY,
            )
        return response


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)

    # Segurança: o default 'change-me' assina as sessões com chave conhecida.
    # No modo desktop o secret.key é gerado automaticamente; em modo servidor/
    # headless avisa alto. Hard-fail só quando APP_REQUIRE_SECRET_KEY=1, para
    # não quebrar quem hoje sobe com o default.
    if settings.secret_key == "change-me":
        if settings.require_secret_key:
            raise RuntimeError(
                "APP_SECRET_KEY nao configurado (valor default 'change-me'). "
                "Defina APP_SECRET_KEY ou remova APP_REQUIRE_SECRET_KEY."
            )
        log.warning(
            "insecure_secret_key",
            detail=(
                "APP_SECRET_KEY usando default 'change-me' — sessoes assinadas com "
                "chave conhecida. Defina APP_SECRET_KEY em producao."
            ),
        )

    def _compactar_banco_se_pendente() -> None:
        """`VACUUM` depois de uma migration que reescreveu segredo.

        Cifrar a coluna não apaga o que já estava gravado: o SQLite marca a
        página antiga como livre, e a senha em claro continua legível com um
        `grep` no arquivo até ele ser reescrito. A migration 0013 não consegue
        fazer isso sozinha — `VACUUM` não roda dentro da transação em que o
        alembic a executa —, então ela deixa a marca e o próximo boot compacta.

        Falhar aqui não derruba a aplicação: a marca fica e o boot seguinte
        tenta de novo. Um banco que não compacta é um resíduo; um serviço que
        não sobe é o cliente sem monitoramento.
        """
        from sqlalchemy import text

        from middleware_monitor.core.db import get_engine

        chave = "db.compactar_pendente"
        engine = get_engine()
        try:
            with engine.connect() as conn:
                pendente = conn.execute(
                    text("SELECT value FROM app_config WHERE key = :k"), {"k": chave}
                ).scalar_one_or_none()
            if pendente != "1":
                return

            log.info("db_compactando", motivo="segredos recifrados pela migration")
            # `VACUUM` não roda dentro de transação, e a conexão normal do
            # SQLAlchemy abre uma sozinha na primeira instrução. AUTOCOMMIT é o
            # jeito de pedir uma conexão que não abre.
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.exec_driver_sql("VACUUM")
            # A marca só sai depois de o VACUUM ter terminado: se ele falhar no
            # meio, o boot seguinte tenta de novo em vez de dar por feito.
            with engine.begin() as conn:
                conn.execute(text("DELETE FROM app_config WHERE key = :k"), {"k": chave})
            log.info("db_compactado")
        except Exception as exc:
            log.warning(
                "db_compactar_falhou", error=type(exc).__name__, message=str(exc),
            )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        log.info("app_starting", version=__version__, host=settings.host, port=settings.port)
        init_engine()
        _compactar_banco_se_pendente()
        register_all(get_scheduler())
        scheduler_start()
        # Coletor MQTT: conexao persistente, entao vive no lifespan e nao no
        # scheduler (que serve para trabalho periodico). Falha ao subir nao
        # pode derrubar a aplicacao inteira.
        ingestor = get_ingestor()
        try:
            await ingestor.start()
        except Exception as exc:
            log.error("mqtt_ingest_start_failed", error=type(exc).__name__, message=str(exc))
        yield
        await ingestor.stop()
        scheduler_shutdown(wait=False)
        log.info("app_stopped")

    # Swagger UI + raw OpenAPI ship disabled by default. Since v2.1.4 the app
    # binds on 0.0.0.0 so anybody on the LAN could otherwise enumerate every
    # endpoint without authenticating. Operators that need them during local
    # development can re-enable with APP_EXPOSE_DOCS=1.
    docs_enabled = os.environ.get("APP_EXPOSE_DOCS", "0").lower() in ("1", "true", "yes")
    app = FastAPI(
        title="Middleware USCall Monitor",
        version=__version__,
        lifespan=lifespan,
        docs_url="/api/docs" if docs_enabled else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if docs_enabled else None,
    )
    app.add_middleware(SecurityHeadersMiddleware)

    # Lê templates e estáticos para memória antes de montar as rotas. Só faz
    # algo no .exe empacotado — é a rede de segurança contra o diretório de
    # extração ser esvaziado com o app no ar (ver core/resources.py).
    resources.preload()

    static_dir = Path(__file__).parent / "web" / "static"
    if static_dir.exists():
        app.mount("/static", ResilientStaticFiles(directory=str(static_dir)), name="static")

    # API routers
    for r in (
        api_auth.router,
        api_config.router,
        api_devices.router,
        api_collections.router,
        api_logs.router,
        api_dashboard.router,
        api_system.router,
        api_extension_configurator.router,
        api_branding.router,
        api_mqtt.router,
        api_backup.router,
        api_noc.router,
        api_equipamentos.router,
        # Rotas do uscdiag (item 29): sem sessão de UI, autenticadas pela chave da fonte.
        api_uscdiag.router,
    ):
        app.include_router(r)

    # Web routers (HTML)
    app.include_router(web_pages.router)

    @app.exception_handler(VendorConfigError)
    async def _config_invalida(_request: Request, exc: VendorConfigError) -> JSONResponse:
        # Valor que o aparelho nao recebe e erro do dado, nao do servidor: a
        # mensagem do adapter e para o operador ler na tela (422), em vez do
        # "internal_error" generico que escondia a causa.
        return JSONResponse({"detail": str(exc)}, status_code=422)

    @app.exception_handler(Exception)
    async def _unhandled(_request: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_exception", error=type(exc).__name__, message=str(exc))
        return JSONResponse({"detail": "internal_error"}, status_code=500)

    return app


_app: FastAPI | None = None


def get_app() -> FastAPI:
    global _app
    if _app is None:
        _app = create_app()
    return _app


asgi: ASGIApp = get_app()
