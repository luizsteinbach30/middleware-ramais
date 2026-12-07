"""O uscdiag fala com o middleware (AGENTE-NOC item 29, ADR 0012, CONTRATO §16.2 e §16.3).

Duas rotas **sem sessão de UI**, que não leem, não listam e não executam nada:

- ``POST /api/uscdiag/v1/enrolar`` — troca o código curto pela chave da fonte.
  ``201`` · ``404`` (não existe, usado ou vencido) · ``429`` (5 por minuto por IP) ·
  ``400`` (forma) · ``413`` (> 64 KB).
- ``POST /api/uscdiag/v1/resumo`` — Bearer = chave da fonte. ``202`` · ``400 {erro,
  campo}`` sem guardar · ``401`` · ``413`` · ``429`` (1 resumo por fonte a cada 10 s,
  salvo quando traz eventos; só evento não conta).

E as da tela (sessão, admin e CSRF para gerar):

- ``GET  /api/equipamentos/{id}/uscdiag`` — situação, interfaces IPv4 e porta;
- ``POST /api/equipamentos/{id}/uscdiag/url`` — gera o código e devolve a URL inteira
  (em claro: regra do middleware, tudo visível na UI);
- ``GET  /uscdiag/{codigo}`` — página curta para quem abriu a URL no navegador.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import shutil
import socket
import subprocess
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session as DBSession
from starlette.concurrency import run_in_threadpool

from middleware_monitor.api.deps import get_current_user, get_session, require_admin, require_csrf
from middleware_monitor.core.db import session_factory
from middleware_monitor.core.logging import get_logger
from middleware_monitor.core.models import Equipamento, User
from middleware_monitor.domain.equipamentos import modulos, uscdiag
from middleware_monitor.settings import get_settings

log = get_logger("api.uscdiag")

router = APIRouter(tags=["uscdiag"])


def _erro(status: int, erro: str, campo: str | None = None) -> JSONResponse:
    corpo: dict[str, Any] = {"erro": erro}
    if campo is not None:
        corpo["campo"] = campo
    return JSONResponse(corpo, status_code=status)


async def _corpo(request: Request) -> bytes | None:
    """O corpo, ou ``None`` se passa de 64 KB (sem ler além do limite)."""
    declarado = request.headers.get("content-length")
    if declarado is not None:
        with contextlib.suppress(ValueError):
            if int(declarado) > uscdiag.LIMITE_DO_CORPO:
                return None
    partes: list[bytes] = []
    total = 0
    async for pedaco in request.stream():
        total += len(pedaco)
        if total > uscdiag.LIMITE_DO_CORPO:
            return None
        partes.append(pedaco)
    return b"".join(partes)


def _json(bruto: bytes) -> Any:
    try:
        return json.loads(bruto.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise uscdiag.ForaDeForma("o corpo não é JSON em UTF-8.", "corpo") from exc


def _ip(request: Request) -> str:
    return (request.client.host if request.client else "") or "desconhecido"


# --- uscdiag → middleware ----------------------------------------------------------------


@router.post("/api/uscdiag/v1/enrolar")
async def enrolar(request: Request) -> Response:
    ip = _ip(request)
    if not uscdiag.tentativas_de_enrolar.permite(ip):
        log.warning("uscdiag_enrolar_429", ip=ip)
        return _erro(429, "tentativas demais: no máximo 5 por minuto.")
    bruto = await _corpo(request)
    if bruto is None:
        return _erro(413, "corpo maior que 64 KB.")
    try:
        pedido = uscdiag.validar_enrolamento(_json(bruto))
    except LookupError:
        return _erro(404, "código não existe, já foi usado ou venceu.")
    except uscdiag.ForaDeForma as exc:
        return JSONResponse(exc.como_dict(), status_code=400)

    def _gravar() -> dict[str, str] | None:
        with session_factory() as db:
            feito = uscdiag.enrolar(db, pedido)
            if feito is not None:
                db.commit()
            return feito

    feito = await run_in_threadpool(_gravar)
    if feito is None:
        log.warning("uscdiag_enrolar_404", ip=ip, fonte=pedido.fonte)
        return _erro(404, "código não existe, já foi usado ou venceu.")
    log.info(
        "uscdiag_enrolado", ip=ip, fonte=pedido.fonte, hostname=pedido.hostname, versao=pedido.versao, **feito
    )
    return JSONResponse(feito, status_code=201)


@router.post("/api/uscdiag/v1/resumo")
async def receber_resumo(request: Request) -> Response:  # noqa: PLR0911 - uma saída por resposta do contrato
    bruto = await _corpo(request)
    if bruto is None:
        return _erro(413, "corpo maior que 64 KB.")
    autorizacao = request.headers.get("authorization", "")
    esquema, _, chave = autorizacao.partition(" ")
    if esquema.lower() != "bearer" or not chave.strip():
        return _erro(401, "falta Authorization: Bearer <chave da fonte>.")

    def _fonte() -> tuple[str, str] | None:
        with session_factory() as db:
            f = uscdiag.fonte_da_chave(db, chave)
            return (f.fonte, f.verificacao_id) if f else None

    achada = await run_in_threadpool(_fonte)
    if achada is None:
        return _erro(401, "fonte desconhecida ou chave não confere: enrole de novo.")
    fonte, _verificacao = achada
    try:
        resumo = uscdiag.validar_resumo(_json(bruto))
    except uscdiag.ForaDeForma as exc:
        log.warning("uscdiag_resumo_400", fonte=fonte, campo=exc.campo, erro=exc.erro)
        return JSONResponse(exc.como_dict(), status_code=400)
    if resumo.fonte != fonte:
        return _erro(401, "a chave não é desta fonte.")
    # Só evento (o aviso imediato de gatilho) não passa pelo limite nem conta nele.
    if not resumo.so_eventos and not uscdiag.resumo_permitido(fonte, tem_eventos=bool(resumo.eventos)):
        return _erro(429, "no máximo 1 resumo a cada 10 s por fonte.")

    def _guardar() -> uscdiag.Recebido | None:
        with session_factory() as db:
            f = uscdiag.fonte_da_chave(db, chave)
            if f is None or f.fonte != fonte:  # substituída no meio do caminho
                return None
            recebido = uscdiag.receber(db, f, resumo)
            db.commit()
            return recebido

    recebido = await run_in_threadpool(_guardar)
    if recebido is None:
        return _erro(401, "fonte desconhecida ou chave não confere: enrole de novo.")
    if not recebido.pausada:
        from middleware_monitor.jobs.monitor_equipamentos import avaliar_uscdiag_agora

        await run_in_threadpool(avaliar_uscdiag_agora, recebido.verificacao)
    return JSONResponse(
        {
            "aceito": True,
            "resumoGuardado": recebido.resumo_guardado,
            "eventosNovos": recebido.eventos_novos,
            # Módulo uscall.saude desligado neste agente: aceito e descartado.
            "pausada": recebido.pausada,
        },
        status_code=202,
    )


# --- A tela ------------------------------------------------------------------------------


def ip_da_rota_padrao() -> str | None:
    """O IPv4 da interface da rota padrão ("UDP connect": nenhum pacote sai)."""
    with contextlib.suppress(OSError):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.settimeout(0.5)
            s.connect(("10.255.255.255", 9))
            return str(s.getsockname()[0])
        finally:
            s.close()
    return None


def interfaces_ipv4(preferido: str | None = None) -> list[str]:
    """Os IPv4 desta máquina, sem loopback nem link-local. Junta três fontes, porque
    nenhuma sozinha basta nos dois sistemas: o nome da máquina (Windows dá todos), a
    rota padrão (o "UDP connect": nenhum pacote sai) e, no Linux, o ``ip -4 addr``."""
    achados: set[str] = set()
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            achados.add(str(info[4][0]))
    rota = ip_da_rota_padrao()
    if rota:
        achados.add(rota)
    ip_cmd = shutil.which("ip")
    if ip_cmd:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            saida = subprocess.run(
                [ip_cmd, "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=2, check=False
            ).stdout
            for linha in saida.splitlines():
                partes = linha.split()
                if "inet" in partes:
                    achados.add(partes[partes.index("inet") + 1].split("/")[0])
    if preferido:
        achados.add(preferido)
    validos = []
    for ip in achados:
        try:
            endereco = ipaddress.IPv4Address(ip)
        except ValueError:
            continue
        if endereco.is_loopback or endereco.is_link_local or endereco.is_unspecified:
            continue
        validos.append(str(endereco))
    return sorted(validos, key=lambda x: tuple(int(p) for p in x.split(".")))


def _host_do_pedido(request: Request) -> str | None:
    """O IPv4 pelo qual a pessoa abriu a tela, se for um — o melhor palpite da rede certa."""
    host = request.url.hostname or ""
    try:
        endereco = ipaddress.IPv4Address(host)
    except ValueError:
        return None
    return None if endereco.is_loopback else str(endereco)


def _verificacao_uscdiag(db: DBSession, equipamento_id: str) -> tuple[Equipamento, str]:
    eq = db.get(Equipamento, equipamento_id) if len(equipamento_id) <= 24 else None
    if eq is None:
        raise HTTPException(404, "Equipamento não cadastrado neste agente.")
    vf = next((v for v in eq.verificacoes if v.tipo == uscdiag.TIPO), None)
    if eq.tipo != "servidor" or vf is None:
        raise HTTPException(404, "Este equipamento não tem a verificação uscdiag (só em servidor, pelo NOC).")
    return eq, vf.id


@router.get("/api/equipamentos/{equipamento_id}/uscdiag")
def ver_uscdiag(
    equipamento_id: str,
    request: Request,
    user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    _eq, vid = _verificacao_uscdiag(db, equipamento_id)
    do_pedido = _host_do_pedido(request)
    interfaces = interfaces_ipv4()
    # O IP pelo qual a pessoa abriu a tela; senão o da rota padrão (não o primeiro da
    # lista, que costuma ser a ponte do Docker/WSL); senão o primeiro.
    rota = ip_da_rota_padrao()
    if do_pedido in interfaces:
        padrao: str | None = do_pedido
    elif rota in interfaces:
        padrao = rota
    else:
        padrao = interfaces[0] if interfaces else None
    return {
        "verificacao": vid,
        **uscdiag.situacao(db, vid),
        "interfaces": interfaces,
        "ipPadrao": padrao,
        "porta": get_settings().port,
        "moduloAceito": uscdiag.MODULO in modulos.aceitos(db),
        "podeGerar": user.role == "admin",
    }


class PedidoDeUrl(BaseModel):
    ip: str


@router.post(
    "/api/equipamentos/{equipamento_id}/uscdiag/url",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def gerar_url(
    equipamento_id: str,
    pedido: PedidoDeUrl,
    user: User = Depends(require_admin),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """Gera o código (o anterior desta verificação deixa de valer) e devolve a URL inteira."""
    eq, vid = _verificacao_uscdiag(db, equipamento_id)
    try:
        ip = ipaddress.IPv4Address(pedido.ip.strip())
    except ValueError as exc:
        raise HTTPException(400, "ip: um IPv4 desta máquina.") from exc
    if ip.is_loopback or ip.is_unspecified:
        raise HTTPException(
            400, "ip: o servidor USCall não alcança o loopback; escolha a interface da rede dele."
        )
    codigo, vence = uscdiag.gerar_codigo(db, vid)
    db.commit()
    porta = get_settings().port
    url = f"http://{ip}:{porta}/uscdiag/{codigo}"
    log.info("uscdiag_url_gerada", equipamento=eq.id, verificacao=vid, ip=str(ip), operador=user.username)
    return {
        "url": url,
        "codigo": codigo,
        "venceEm": vence.isoformat(timespec="seconds") + "Z",
        "verificacao": vid,
    }


@router.get("/uscdiag/{codigo}", response_class=HTMLResponse)
def pagina_do_codigo(codigo: str, request: Request) -> Response:
    """Quem abre a URL no navegador lê onde ela vai. Não diz se o código vale."""
    from middleware_monitor.web.pages import _render, get_templates

    normal = uscdiag.normalizar_codigo(codigo)
    formatado = uscdiag.formatar_codigo(normal) if normal else None
    url = str(request.url).split("?")[0] if formatado else "http://<ip>:<porta>/uscdiag/XXXX-XXXX"
    return _render(
        get_templates(), request, "uscdiag_codigo.html", user=None, extra={"url": url, "codigo": formatado}
    )
