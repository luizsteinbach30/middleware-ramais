"""Endpoints do Configurador de Ramais.

Padroes do projeto:
  - auth obrigatoria em GET (`get_current_user`)
  - CSRF + admin em mutacoes (`require_csrf`, `require_admin`)
  - Pydantic in/out, structlog, sem logica de dominio aqui (so orquestracao)
"""

from __future__ import annotations

import asyncio
import json
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session as DBSession

from middleware_monitor.api.autoria import autoria_do_pedido
from middleware_monitor.api.deps import (
    get_current_user,
    get_session,
    require_admin,
    require_csrf,
)
from middleware_monitor.core.export_crypto import (
    ExportDecryptError,
    decrypt_export,
    encrypt_export,
)
from middleware_monitor.core.logging import get_logger
from middleware_monitor.core.models import (
    DeviceActionEvent,
    ExtensionApplyRun,
    ExtensionEnvironment,
    ExtensionLine,
    User,
)
from middleware_monitor.core.time import iso_utc
from middleware_monitor.domain.backup import bundle as bundle_mod
from middleware_monitor.domain.equipamentos import planilha_cftv
from middleware_monitor.domain.extension_configurator import (
    action_state,
    run_state,
)
from middleware_monitor.domain.extension_configurator import (
    actions as actions_mod,
)
from middleware_monitor.domain.extension_configurator import (
    apply as apply_mod,
)
from middleware_monitor.domain.extension_configurator import (
    export as export_mod,
)
from middleware_monitor.domain.extension_configurator import (
    repository as repo,
)
from middleware_monitor.domain.extension_configurator import (
    servicos as servicos_mod,
)
from middleware_monitor.domain.extension_configurator.defaults import (
    CHAVES_SECRETAS,
    PHONE_MODELS,
)
from middleware_monitor.domain.extension_configurator.service import (
    adapter_for,
    build_row,
    build_template,
    compute_line_hash,
    compute_statuses,
    line_status,
    status_resumo,
    validate_config_padrao,
)
from middleware_monitor.domain.extension_configurator.softkeys import softkey_catalog_for
from middleware_monitor.integrations.extension_configurator.vendors import (
    VendorActionUnsupported,
    VendorConfigError,
)
from middleware_monitor.integrations.network import make_arp_probe, make_ping_probe
from middleware_monitor.integrations.network.base import is_valid_ip

router = APIRouter(prefix="/api/extension-configurator", tags=["extension-configurator"])
log = get_logger("api.extension_configurator")

# Placeholder ASCII para mascarar senhas no preview do XML (gera XML válido em
# todos os vendors). A planilha NÃO usa: no middleware a senha SIP fica visível;
# quem mascara é a tela do NOC.
_MASK_PLAIN = "********"


def _searchable_text(env: ExtensionEnvironment) -> str:
    """Texto de busca client-side (lowercase) — APENAS o nome do ambiente.

    Até a v2.6.0 concatenava também os dados internos da planilha (ramal, IP,
    MAC, user auth...), então buscar "3660" trazia qualquer ambiente que
    tivesse esse ramal — comportamento reportado como bug. O modelo do
    telefone tem filtro dedicado (dropdown) e também fica fora."""
    return (env.nome or "").lower()


def _env_summary(
    env: ExtensionEnvironment, lines: list[ExtensionLine],
    equipamentos: dict[str, int] | None = None,
) -> dict[str, Any]:
    runs = sorted(env.runs, key=lambda r: r.started_at, reverse=True)
    last = runs[0] if runs else None
    devices_vinculados = sum(1 for ln in lines if ln.device_id is not None)
    contagem = equipamentos or {}
    return {
        "id": env.id,
        "nome": env.nome,
        "modelo_telefone": env.modelo_telefone,
        "servicos": servicos_mod.servicos_de(env),
        "dvrs": contagem.get("dvr", 0),
        "cameras": contagem.get("camera", 0),
        "rede": contagem.get("rede", 0),
        "telefones": len(lines),
        "devices_vinculados": devices_vinculados,
        "atualizado_em": iso_utc(env.updated_at),
        "ultima_execucao": _run_dict(last) if last else None,
        "status_resumo": status_resumo(lines),
        "searchable": _searchable_text(env),
    }


def _line_dict(
    line: ExtensionLine,
    status: dict[str, str],
    device_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": line.id,
        "ip": line.ip,
        "numero_ramal": line.numero_ramal,
        "user_auth": line.user_auth,
        # Decifrada e visível: no middleware o operador vê e edita a senha SIP
        # na planilha. A cifra é só em repouso (banco); mascarar é papel do NOC.
        "senha_sip": repo.senha_sip_de(line),
        "servidor_sip": line.servidor_sip,
        "numero_abreviado": line.numero_abreviado,
        "nome_visivel": line.nome_visivel,
        "ultimo_hash_aplicado": line.ultimo_hash_aplicado,
        "ultimo_status": line.ultimo_status,
        "ultima_aplicacao": iso_utc(line.ultima_aplicacao),
        "ultimo_erro": line.ultimo_erro,
        "ultimo_modelo": line.ultimo_modelo,
        "ultimo_mac": line.ultimo_mac,
        "status": status.get("status", "pending"),
        "hash_atual": status.get("hash_atual", ""),
        # Preenchido so em `invalid`: o motivo pelo qual o aparelho nao
        # receberia esta linha (mensagem do adapter, para o operador).
        "erro_config": status.get("erro_config"),
        "device_id": (device_info or {}).get("device_id"),
        "device_name": (device_info or {}).get("device_name"),
        "device_ip": (device_info or {}).get("device_ip"),
        "device_network_status": (device_info or {}).get("network_status"),
    }


def _run_dict(run: ExtensionApplyRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "environment_id": run.environment_id,
        "started_at": iso_utc(run.started_at),
        "finished_at": iso_utc(run.finished_at),
        "total": run.total,
        "ok": run.ok,
        "falha": run.falha,
        "forcado": run.forcado,
        "operador": run.operador,
    }


# --------------------------------------------------------------------- Models


class EnvironmentCreateIn(BaseModel):
    nome: str
    modelo_telefone: str = "HTEK UC902G"
    # Ausente = só telefone (o ambiente de sempre).
    servicos: list[str] | None = None


class EnvironmentUpdateIn(BaseModel):
    nome: str | None = None
    config_padrao: dict[str, Any] | None = None


class ServicosIn(BaseModel):
    servicos: list[str]
    # Só quando liga o telefone num ambiente que não tinha.
    modelo_telefone: str | None = None


class EquipamentosIn(BaseModel):
    # Aba ausente (``None``) não mexe nos equipamentos daquele tipo.
    dvr: list[dict[str, Any]] | None = None
    camera: list[dict[str, Any]] | None = None


class EnvironmentDuplicateIn(BaseModel):
    nome: str | None = None  # nome do novo ambiente; vazio = "Cópia de {nome}"


class LinesIn(BaseModel):
    linhas: list[dict[str, Any]]


class ApplyIn(BaseModel):
    selected_ids: list[str] | None = None


class PingBatchIn(BaseModel):
    ips: list[str]
    # Quando informado, o MAC coletado via ARP é persistido nas linhas do ambiente
    # (casado por IP). Sem ele, o ping só reporta — não grava nada.
    environment_id: str | None = None


class PingResult(BaseModel):
    online: bool
    latency_ms: int | None = None
    mac: str | None = None


# Monitor ao vivo: 1 pacote ICMP por IP, timeout curto e concorrencia limitada
# para manter o impacto de rede baixo. Stateless — o front controla o intervalo
# entre rodadas e para o monitor quando a tela muda.
_PING_TIMEOUT_MS = 1000
_PING_CONCURRENCY = 16
_PING_MAX_IPS = 512


class ExportIn(BaseModel):
    passphrase: str


class ImportIn(BaseModel):
    passphrase: str
    blob: str  # envelope JSON (texto) gerado pelo export
    nome: str | None = None  # nome opcional para o ambiente importado


# Campos da linha que entram no export (sem ids/histórico — portável entre instalações).
_EXPORT_LINE_FIELDS = (
    "ip", "numero_ramal", "user_auth", "senha_sip",
    "servidor_sip", "numero_abreviado", "nome_visivel",
)
_EXPORT_SCHEMA_VERSION = 1


# --------------------------------------------------------------------- Routes


@router.get("/phone-models")
def phone_models(_user: User = Depends(get_current_user)) -> dict[str, list[str]]:
    return {"models": PHONE_MODELS}


@router.get("/softkey-catalog")
def softkey_catalog(
    modelo: str = Query(..., description="modelo do telefone do ambiente"),
    _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    """Opções de tecla programável (slots + tipos) do fabricante do modelo.

    A UI da config padrão usa isto para mostrar as opções nativas de cada
    fabricante. Lista só os tipos com encoding confirmado (aplicáveis com
    segurança).
    """
    return softkey_catalog_for(modelo)


@router.post("/ping")
async def ping_batch(
    payload: PingBatchIn = Body(...),
    _user: User = Depends(get_current_user),
    _csrf: None = Depends(require_csrf),
    db: DBSession = Depends(get_session),
) -> dict[str, PingResult]:
    """Pinga um lote de IPs para o monitor ao vivo do ambiente.

    Dedup + valida IPv4, limita a quantidade e dispara os pings em paralelo
    com um semaforo. Cada IP recebe 1 echo ICMP (via ``make_ping_probe``, que
    no Windows roda ``ping`` sem abrir janela de console no ``.exe``).

    Para cada host que responde, tenta resolver o **MAC** via ARP
    (``arp -a <ip>``): isso lê o cache ARP local do SO — que o proprio ping
    acabou de popular — **sem gerar pacotes extras na rede**. Hosts em outra
    sub-rede/L2 nao aparecem no cache e voltam sem MAC ("nao foi possivel
    coletar"). Se ``environment_id`` vier, persiste os MACs novos nas linhas.

    Reporta ``{ip: {online, latency_ms, mac}}``.
    """
    seen: list[str] = []
    for raw in payload.ips:
        ip = (raw or "").strip()
        if ip and is_valid_ip(ip) and ip not in seen:
            seen.append(ip)
        if len(seen) >= _PING_MAX_IPS:
            break

    probe = make_ping_probe()
    arp = make_arp_probe()
    sem = asyncio.Semaphore(_PING_CONCURRENCY)

    async def _one(ip: str) -> tuple[str, int | None, str | None]:
        async with sem:
            latency = await probe.ping(ip, _PING_TIMEOUT_MS)
            mac = await arp.lookup(ip) if latency is not None else None
        return ip, latency, mac

    triples = await asyncio.gather(*(_one(ip) for ip in seen))

    result = {
        ip: PingResult(online=latency is not None, latency_ms=latency, mac=mac)
        for ip, latency, mac in triples
    }

    if payload.environment_id:
        mac_by_ip = {ip: mac for ip, _lat, mac in triples if mac}
        if repo.update_line_macs(db, payload.environment_id, mac_by_ip):
            db.commit()

    return result


def _xml_to_campos(xml_bytes: bytes, *, url_decode: bool) -> list[dict[str, str]]:
    """Converte o XML em pares legíveis {label, valor} para o preview.

    HTEK usa ``<Pnnn para="Label">valor</Pnnn>`` → usa o atributo ``para`` como
    rótulo; demais vendors caem no nome da tag. ``url_decode`` desfaz o
    URL-encode que o HTEK aplica aos valores, deixando o preview legível.
    """
    try:
        # XML gerado pelo nosso próprio adapter (generate_config), não entrada
        # externa não-confiável — sem risco de XXE/billion-laughs.
        root = ET.fromstring(xml_bytes)  # noqa: S314
    except ET.ParseError:
        return []
    campos: list[dict[str, str]] = []
    for el in root.iter():
        text = (el.text or "").strip()
        if not text:
            continue
        valor = urllib.parse.unquote(text) if url_decode else text
        campos.append({"label": el.get("para") or el.tag, "valor": valor})
    return campos


@router.get("/environments/{env_id}/lines/{line_id}/preview")
def preview_line(
    env_id: str,
    line_id: str,
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """Dry-run: mostra o que SERÁ escrito no aparelho, sem tocar nele e sem gravar.

    Reusa o mesmo caminho de geração do apply (`generate_config`). O status/`vai_mudar`
    usa a config REAL (hash fiel); o XML exibido é gerado com as senhas trocadas por um
    placeholder — a senha real nunca chega ao navegador.
    """
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(status_code=404, detail="environment_not_found")
    line = repo.get_line(db, line_id)
    if line is None or line.environment_id != env_id:
        raise HTTPException(status_code=404, detail="line_not_found")

    cfg = repo.merged_config_padrao(env)
    adapter = adapter_for(env.modelo_telefone)

    # status fiel usa a config real (sem máscara)
    status = line_status(line, compute_line_hash(env, line))

    # XML de EXIBIÇÃO: senhas trocadas por placeholder antes de gerar
    disp_cfg = dict(cfg)
    for k in CHAVES_SECRETAS:
        if disp_cfg.get(k):
            disp_cfg[k] = _MASK_PLAIN
    disp_row = build_row(line, disp_cfg)
    if line.senha_sip:
        disp_row["senha_sip"] = _MASK_PLAIN
    xml_display = adapter.generate_config(build_template(disp_cfg), disp_row)

    # HTEK URL-encoda os valores no XML → desfaz só na lista legível de campos
    is_htek = env.modelo_telefone.lower().startswith("htek")
    return {
        "line_id": line.id,
        "ip": line.ip,
        "numero_ramal": line.numero_ramal,
        "modelo_telefone": env.modelo_telefone,
        "status": status,
        "vai_mudar": status != "applied",
        "campos": _xml_to_campos(xml_display, url_decode=is_htek),
        "xml": xml_display.decode("utf-8", errors="replace"),
    }


@router.post(
    "/environments/{env_id}/export",
    dependencies=[Depends(require_csrf)],
)
def export_environment(
    env_id: str,
    payload: ExportIn = Body(...),
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> Response:
    """Exporta o ambiente (config padrão + linhas) cifrado com uma passphrase.

    O arquivo carrega as senhas (SIP/web) para que, ao importar noutra
    instalação, o aparelho receba a credencial correta — por isso é cifrado.
    """
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(status_code=404, detail="environment_not_found")
    if not payload.passphrase:
        raise HTTPException(status_code=400, detail="passphrase_required")
    lines = repo.list_lines(db, env_id)
    data = {
        "schema_version": _EXPORT_SCHEMA_VERSION,
        "environment": {
            "nome": env.nome,
            "modelo_telefone": env.modelo_telefone,
            "servicos": servicos_mod.servicos_de(env),
            "config_padrao": repo.merged_config_padrao(env),
        },
        "lines": [
            repo.campos_da_linha(ln, _EXPORT_LINE_FIELDS)
            # Histórico de aplicação: sem ele o ambiente importado nasce inteiro
            # como "pendente" e o operador reaplica ramal já provisionado.
            | bundle_mod.estado_da_linha(ln)
            for ln in lines
        ],
    }
    blob = encrypt_export(json.dumps(data, ensure_ascii=False).encode("utf-8"), payload.passphrase)
    log.info("ec_environment_exported", env_id=env_id, lines=len(lines))
    return Response(
        content=blob,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{env_id}.mwrenv"'},
    )


def _ambientes_do_arquivo(data: object) -> list[dict[str, Any]]:
    """Ambientes contidos no arquivo, nos DOIS formatos que esta tela produz.

    A tela de Ambientes exporta um ambiente como ``.mwrenv`` e uma seleção de
    vários como ``.mwrbak`` (o mesmo pacote portável de Sistema → Backup, com a
    seção ``environments``). Ela precisa reimportar os dois: recusar o
    ``.mwrbak`` fazia a própria tela gerar um arquivo que ela não abre — foi o
    que o dono encontrou ao exportar dois ambientes e tentar trazê-los de volta.

    A diferença de papel continua: **aqui só se cria ambiente novo**. Quem quer
    atualizar o que já existe, decidindo item a item, vai a Sistema → Backup,
    que compara antes de aplicar. Por isso o pacote entra por este caminho sem
    as outras seções: config, usuários e devices são ignorados de propósito.
    """
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="conteudo_invalido")

    # .mwrbak — pacote portável (pode trazer N ambientes).
    if data.get("format") == bundle_mod.FORMAT:
        try:
            pacote = bundle_mod.parse(json.dumps(data).encode("utf-8"))
        except bundle_mod.BundleError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        ambientes = pacote["sections"].get("environments")
        if not isinstance(ambientes, list) or not ambientes:
            raise HTTPException(
                status_code=400,
                detail="o pacote não tem ambientes (só as outras seções)",
            )
        return [a for a in ambientes if isinstance(a, dict)]

    # .mwrenv — um ambiente só.
    if data.get("schema_version") != _EXPORT_SCHEMA_VERSION:
        raise HTTPException(status_code=400, detail="schema_nao_suportado")
    envd = data.get("environment")
    if not isinstance(envd, dict):
        raise HTTPException(status_code=400, detail="ambiente_incompleto")
    return [{**envd, "lines": data.get("lines") or []}]


@router.post(
    "/environments/import",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def import_environment(
    request: Request,
    payload: ImportIn = Body(...),
    user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """Importa ambientes de um arquivo cifrado, criando NOVOS ambientes.

    Aceita o `.mwrenv` (um ambiente) e o `.mwrbak` (seleção de vários) — os dois
    arquivos que esta mesma tela exporta.

    Não sobrescreve nada: em colisão de nome, gera um slug novo
    (``create_environment``). As senhas decifradas vão para o banco como hoje,
    de modo que o ``send`` use o valor correto no aparelho.
    """
    if not payload.passphrase:
        raise HTTPException(status_code=400, detail="passphrase_required")
    try:
        raw = decrypt_export(payload.blob.encode("utf-8"), payload.passphrase)
        data = json.loads(raw)
    except ExportDecryptError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="conteudo_invalido") from exc

    ambientes = _ambientes_do_arquivo(data)
    # Renomear na importação só faz sentido com UM ambiente no arquivo; com
    # vários, cada um mantém o próprio nome (renomear todos para o mesmo valor
    # criaria "Nome", "Nome (2)"... sem dizer qual é qual).
    renomear = (payload.nome or "").strip() if len(ambientes) == 1 else ""
    criado_por, criado_via = autoria_do_pedido(request, user)

    criados: list[dict[str, Any]] = []
    for envd in ambientes:
        nome = (renomear or str(envd.get("nome") or "")).strip()
        modelo = str(envd.get("modelo_telefone") or "").strip()
        servicos = envd.get("servicos")
        sem_telefone = isinstance(servicos, list) and "telefone" not in servicos
        if not nome or (not modelo and not sem_telefone):
            raise HTTPException(status_code=400, detail="ambiente_incompleto")

        try:
            new_env = repo.create_environment(
                db, nome=nome, modelo_telefone=modelo,
                servicos=servicos if isinstance(servicos, list) else None,
                criado_por=criado_por, criado_via=criado_via,
            )
        except servicos_mod.ServicosInvalidos as exc:
            raise HTTPException(status_code=400, detail="ambiente_incompleto") from exc
        cfg = envd.get("config_padrao")
        if isinstance(cfg, dict):
            repo.update_environment(db, new_env, config_padrao=cfg)
        do_arquivo = [ln for ln in (envd.get("lines") or []) if isinstance(ln, dict)]
        do_arquivo.sort(key=lambda ln: int(ln.get("posicao") or 0))
        rows = [
            {f: str(ln.get(f, "") or "") for f in _EXPORT_LINE_FIELDS}
            for ln in do_arquivo
        ]
        salvas = repo.save_lines(db, new_env, rows)
        # O ambiente é novo (id próprio), mas os telefones podem já estar
        # provisionados: o estado da aplicação vem junto para a tela não mostrar
        # tudo como pendente. `compute_statuses` corrige sozinho se a config
        # daqui for outra (a linha aparece como desatualizada).
        bundle_mod.restaurar_estado(salvas, do_arquivo)
        criados.append({"id": new_env.id, "nome": new_env.nome, "linhas": len(rows)})

    # Uma transação só: um arquivo com dois ambientes não pode gravar o primeiro
    # e falhar no segundo, deixando metade importada.
    db.commit()
    log.info(
        "ec_environment_imported",
        ambientes=len(criados),
        env_ids=[c["id"] for c in criados],
        lines=sum(c["linhas"] for c in criados),
    )
    # Formato de resposta compatível com o de antes (um ambiente = os mesmos
    # campos no topo), mais a lista para o caso de vários.
    return {**criados[0], "ambientes": criados}


@router.get("/environments")
def list_environments(
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, list[dict[str, Any]]]:
    envs = repo.list_environments(db)
    contagens = planilha_cftv.contagens(db)
    out = [_env_summary(e, repo.list_lines(db, e.id), contagens.get(e.id)) for e in envs]
    return {"environments": out}


@router.get("/export")
def export_environments(
    format: str = Query("xlsx"),
    ids: str = Query("", description="ids separados por vírgula; vazio = todos"),
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> Response:
    """Exporta um ou mais ambientes (modelo, configurações e ramais) em XLSX/PDF.

    GET com auth por sessão (sem CSRF) para permitir download direto via link.
    """
    env_ids = [x.strip() for x in ids.split(",") if x.strip()]
    if not env_ids:
        env_ids = [e.id for e in repo.list_environments(db)]
    reports = export_mod.build_reports(db, env_ids)
    if not reports:
        raise HTTPException(404, "nenhum ambiente para exportar")
    fmt = format.lower()
    if fmt == "xlsx":
        data = export_mod.to_xlsx(reports)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"
    elif fmt == "pdf":
        data = export_mod.to_pdf(reports)
        media = "application/pdf"
        ext = "pdf"
    else:
        raise HTTPException(400, "formato deve ser 'xlsx' ou 'pdf'")
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    fname = f"{reports[0].id}.{ext}" if len(reports) == 1 else f"ambientes_{stamp}.{ext}"
    log.info("environments_exported", count=len(reports), format=fmt)
    return Response(
        content=data,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.post(
    "/environments",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def create_environment(
    request: Request,
    payload: EnvironmentCreateIn,
    user: User = Depends(require_admin),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    nome = payload.nome.strip()
    modelo = payload.modelo_telefone.strip() or "HTEK UC902G"
    if not nome:
        raise HTTPException(400, "nome obrigatorio")
    criado_por, criado_via = autoria_do_pedido(request, user)
    try:
        env = repo.create_environment(
            db, nome=nome, modelo_telefone=modelo, servicos=payload.servicos,
            criado_por=criado_por, criado_via=criado_via,
        )
    except servicos_mod.ServicosInvalidos as exc:
        raise HTTPException(422, str(exc)) from exc
    db.commit()
    log.info(
        "environment_created", env_id=env.id, modelo=modelo, criado_por=criado_por, criado_via=criado_via,
    )
    return _env_summary(env, [])


@router.post(
    "/environments/{env_id}/duplicate",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def duplicate_environment(
    env_id: str,
    request: Request,
    payload: EnvironmentDuplicateIn = Body(default_factory=EnvironmentDuplicateIn),
    user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """Cria um novo ambiente copiando modelo + config padrão (sem ramais)."""
    src = repo.get_environment(db, env_id)
    if src is None:
        raise HTTPException(404, "ambiente nao encontrado")
    nome = (payload.nome or "").strip() or None
    criado_por, criado_via = autoria_do_pedido(request, user)
    new_env = repo.clone_environment(db, src, nome=nome, criado_por=criado_por, criado_via=criado_via)
    db.commit()
    log.info("environment_duplicated", src_id=env_id, env_id=new_env.id)
    return _env_summary(new_env, [])


@router.get("/environments/{env_id}")
def environment_detail(
    env_id: str,
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(404, "ambiente nao encontrado")
    lines = repo.list_lines(db, env_id)
    statuses = {s["id"]: s for s in compute_statuses(env, lines)}
    devices = repo.get_device_info_for_lines(db, lines)
    return {
        "id": env.id,
        "nome": env.nome,
        "modelo_telefone": env.modelo_telefone,
        "servicos": servicos_mod.servicos_de(env),
        "config_padrao": repo.merged_config_padrao(env),
        "criado_em": iso_utc(env.created_at),
        "atualizado_em": iso_utc(env.updated_at),
        "linhas": [
            _line_dict(ln, statuses.get(ln.id, {}), devices.get(ln.id))
            for ln in lines
        ],
    }


@router.put(
    "/environments/{env_id}",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def update_environment(
    env_id: str,
    payload: EnvironmentUpdateIn,
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(404, "ambiente nao encontrado")
    repo.update_environment(
        db, env, nome=payload.nome, config_padrao=payload.config_padrao,
    )
    if payload.config_padrao is not None and servicos_mod.tem_telefone(env):
        # Recusa aqui, com a mensagem, o que quebraria a planilha depois
        # (hotline ligada sem numero, `;` no NTP...). Nada foi commitado ainda.
        try:
            validate_config_padrao(env.modelo_telefone, repo.merged_config_padrao(env))
        except VendorConfigError as exc:
            db.rollback()
            raise HTTPException(422, str(exc)) from exc
    db.commit()
    return _env_summary(env, repo.list_lines(db, env_id))


@router.delete(
    "/environments/{env_id}",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def delete_environment(
    env_id: str, db: DBSession = Depends(get_session),
) -> dict[str, str]:
    if not repo.delete_environment(db, env_id):
        raise HTTPException(404, "ambiente nao encontrado")
    db.commit()
    log.info("environment_deleted", env_id=env_id)
    return {"deleted": env_id}


@router.put(
    "/environments/{env_id}/lines",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def save_lines(
    env_id: str,
    payload: LinesIn,
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(404, "ambiente nao encontrado")
    if not servicos_mod.tem_telefone(env):
        raise HTTPException(409, "o ambiente não tem o serviço telefone ligado")
    repo.save_lines(db, env, payload.linhas)
    db.commit()
    return environment_detail(env_id, _user=_user, db=db)


@router.put(
    "/environments/{env_id}/servicos",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def update_servicos(
    env_id: str,
    payload: ServicosIn,
    user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """Liga/desliga telefone, DVR e câmera no ambiente. Desligar DVR/câmera só esconde
    e pausa; desligar telefone com ramal é recusado (409)."""
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(404, "ambiente nao encontrado")
    modelo = (payload.modelo_telefone or "").strip() or None
    try:
        repo.definir_servicos(db, env, payload.servicos, modelo_telefone=modelo)
    except servicos_mod.ServicosInvalidos as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    except repo.ServicoRecusado as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    db.commit()
    log.info(
        "environment_servicos",
        env_id=env_id, servicos=servicos_mod.servicos_de(env), operador=user.username,
    )
    return _env_summary(env, repo.list_lines(db, env_id), planilha_cftv.contagens(db).get(env_id))


def _equipamentos_do_ambiente(db: DBSession, env: ExtensionEnvironment) -> dict[str, Any]:
    return {
        **planilha_cftv.linhas(db, env.id),
        "rede": planilha_cftv.rede(db, env.id),
        "servicos": servicos_mod.servicos_de(env),
        "adaptadores": planilha_cftv.adaptadores_aceitos(db),
    }


@router.get("/environments/{env_id}/equipamentos")
def environment_equipamentos(
    env_id: str,
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """As abas DVR, Câmeras e Rede do ambiente. A senha nunca volta (só ``senhaGuardada``)."""
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(404, "ambiente nao encontrado")
    return _equipamentos_do_ambiente(db, env)


@router.put(
    "/environments/{env_id}/equipamentos",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def save_equipamentos(
    env_id: str,
    payload: EquipamentosIn,
    user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """Grava as abas DVR/Câmeras na lista de equipamentos (só o cadastro do agente —
    nada é escrito no DVR nem na câmera). Aba de serviço desligado é recusada."""
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(404, "ambiente nao encontrado")
    ligados = servicos_mod.servicos_de(env)
    pedido = payload.model_dump()
    for aba in ("dvr", "camera"):
        if pedido.get(aba) is not None and aba not in ligados:
            raise HTTPException(409, f"o serviço {aba} não está ligado neste ambiente")
    try:
        gravacao = planilha_cftv.gravar(db, env, pedido, datetime.now(UTC).replace(tzinfo=None))
    except planilha_cftv.LinhaInvalida as exc:
        db.rollback()
        raise HTTPException(422, exc.como_dict()) from exc
    db.commit()
    log.info(
        "environment_equipamentos",
        env_id=env_id,
        criados=gravacao.criados,
        removidos=gravacao.removidos,
        operador=user.username,
    )
    return _equipamentos_do_ambiente(db, env)


@router.post(
    "/environments/{env_id}/apply",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
async def apply_environment(
    env_id: str,
    force: bool = Query(default=False),
    rolling_delay_ms: int = Query(default=1000, ge=0, le=60000),
    payload: ApplyIn = Body(default_factory=ApplyIn),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    selected = payload.selected_ids or None
    try:
        run_id, total = await apply_mod.run_apply(
            env_id,
            force=force,
            selected_ids=selected,
            operador=user.username,
            rolling_delay_ms=rolling_delay_ms,
        )
    except VendorConfigError as exc:
        # Dado que o aparelho nao recebe: erro do operador (422), nao 404.
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"run_id": run_id, "total": total}


# ------------------------------------------------------------- device actions


class DeviceActionIn(BaseModel):
    params: dict[str, Any] = {}
    # set_ip é perigoso (o telefone pode sair da rede): a UI exige confirmar o
    # IP atual da linha, ecoado aqui.
    confirm_ip: str | None = None


@router.get("/environments/{env_id}/capabilities")
def environment_capabilities(
    env_id: str,
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    env = repo.get_environment(db, env_id)
    if env is None:
        raise HTTPException(404, "ambiente nao encontrado")
    return {
        "modelo_telefone": env.modelo_telefone,
        "actions": actions_mod.capabilities_for(env.modelo_telefone),
    }


@router.post(
    "/environments/{env_id}/lines/{line_id}/actions/{action}",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
async def run_line_action(
    env_id: str,
    line_id: str,
    action: str,
    payload: DeviceActionIn = Body(default_factory=DeviceActionIn),
    user: User = Depends(require_admin),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    line = repo.get_line(db, line_id)
    if line is None or line.environment_id != env_id:
        raise HTTPException(404, "linha nao encontrada")
    # ação perigosa: exige confirmação do IP atual
    if action == "set_ip" and (payload.confirm_ip or "").strip() != (line.ip or "").strip():
        raise HTTPException(400, "confirm_ip_mismatch")
    try:
        result = await actions_mod.run_action_on_line(
            line_id, action, params=payload.params, operador=user.username,
        )
    except VendorActionUnsupported as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, f"{type(exc).__name__}: {exc}") from exc
    return {"ok": result.ok, "detail": result.detail, "rebooted": result.rebooted}


@router.post(
    "/environments/{env_id}/actions/normalize",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
async def normalize_environment_phones(
    env_id: str,
    payload: ApplyIn = Body(default_factory=ApplyIn),
    user: User = Depends(require_admin),
) -> dict[str, Any]:
    try:
        run_id, total = await actions_mod.normalize_environment(
            env_id,
            selected_ids=payload.selected_ids or None,
            operador=user.username,
        )
    except VendorActionUnsupported as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from exc
    return {"run_id": run_id, "total": total}


@router.get("/action-runs/{run_id}/live")
def action_run_live_status(
    run_id: str, _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    rs = action_state.get(run_id)
    if rs is None:
        raise HTTPException(404, "run nao encontrado (pode ter expirado da memoria)")
    return {
        "run_id": rs.run_id,
        "env_id": rs.env_id,
        "action": rs.action,
        "started_at": rs.started_at,
        "finished_at": rs.finished_at,
        "summary": rs.summary(),
        "rows": [
            {
                "line_id": r.line_id,
                "ip": r.ip,
                "numero_ramal": r.numero_ramal,
                "stage": r.stage,
                "msg": r.msg,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
            }
            for r in rs.rows
        ],
    }


@router.get("/environments/{env_id}/action-events")
def list_action_events(
    env_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, list[dict[str, Any]]]:
    rows = list(
        db.scalars(
            select(DeviceActionEvent)
            .where(DeviceActionEvent.environment_id == env_id)
            .order_by(DeviceActionEvent.timestamp.desc())
            .limit(limit)
        ).all()
    )
    return {
        "events": [
            {
                "id": r.id,
                "timestamp": iso_utc(r.timestamp),
                "line_id": r.line_id,
                "ip": r.ip,
                "vendor": r.vendor,
                "action": r.action,
                "status": r.status,
                "erro": r.erro,
                "operador": r.operador,
            }
            for r in rows
        ]
    }


@router.get("/environments/{env_id}/runs")
def list_runs(
    env_id: str,
    limit: int = Query(default=50, ge=1, le=200),
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, list[dict[str, Any]]]:
    runs = repo.list_runs(db, env_id=env_id, limit=limit)
    return {"runs": [_run_dict(r) for r in runs]}


@router.get("/runs")
def list_all_runs(
    limit: int = Query(default=100, ge=1, le=500),
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, list[dict[str, Any]]]:
    runs = repo.list_runs(db, limit=limit)
    return {"runs": [_run_dict(r) for r in runs]}


@router.get("/runs/{run_id}/detail")
def run_detail(
    run_id: int,
    _user: User = Depends(get_current_user),
    db: DBSession = Depends(get_session),
) -> dict[str, Any]:
    """Detalhe de um run: somente as linhas que ESTE run impactou, com o status
    de antes e depois (snapshot imutável gravado na execução).

    Runs antigos (anteriores ao snapshot por linha) caem no fallback: estado
    ATUAL das linhas do ambiente, marcado com ``tem_snapshot=False``.
    """
    db_run = db.get(ExtensionApplyRun, run_id)
    if db_run is None:
        raise HTTPException(404, "run nao encontrado")
    env = repo.get_environment(db, db_run.environment_id)
    env_dict = (
        {"id": env.id, "nome": env.nome, "modelo_telefone": env.modelo_telefone}
        if env else None
    )

    run_lines = repo.list_run_lines(db, run_id)
    if run_lines:
        return {
            "run": _run_dict(db_run),
            "environment": env_dict,
            "tem_snapshot": True,
            "impactadas": [
                {
                    "line_id": rl.line_id,
                    "numero_ramal": rl.numero_ramal,
                    "ip": rl.ip,
                    "nome_visivel": rl.nome_visivel,
                    "status_antes": rl.status_antes,
                    "status_depois": rl.status_depois,
                    "erro": rl.erro,
                    "modelo": rl.modelo,
                    "registro_sip": rl.registro_sip,
                }
                for rl in run_lines
            ],
        }

    # Fallback (runs antigos sem snapshot): estado atual do ambiente.
    lines = repo.list_lines(db, db_run.environment_id) if env else []
    statuses = (
        {s["id"]: s for s in compute_statuses(env, lines)} if env else {}
    )
    devices = repo.get_device_info_for_lines(db, lines) if lines else {}
    return {
        "run": _run_dict(db_run),
        "environment": env_dict,
        "tem_snapshot": False,
        "linhas": [
            _line_dict(ln, statuses.get(ln.id, {}), devices.get(ln.id))
            for ln in lines
        ],
    }


@router.get("/runs/{run_id}/live")
def live_status(
    run_id: str, _user: User = Depends(get_current_user),
) -> dict[str, Any]:
    rs = run_state.get(run_id)
    if rs is None:
        raise HTTPException(404, "run nao encontrado (pode ter expirado da memoria)")
    return {
        "run_id": rs.run_id,
        "env_id": rs.env_id,
        "db_run_id": rs.db_run_id,
        "started_at": rs.started_at,
        "finished_at": rs.finished_at,
        "cancelled": rs.cancelled,
        "summary": rs.summary(),
        "rows": [
            {
                "line_id": r.line_id,
                "ip": r.ip,
                "numero_ramal": r.numero_ramal,
                "stage": r.stage,
                "msg": r.msg,
                "started_at": r.started_at,
                "finished_at": r.finished_at,
            }
            for r in rs.rows
        ],
    }


@router.post(
    "/runs/{run_id}/cancel",
    dependencies=[Depends(require_csrf), Depends(require_admin)],
)
def cancel_run(run_id: str) -> dict[str, bool]:
    cancelled = run_state.cancel(run_id)
    if not cancelled:
        raise HTTPException(409, "run ja finalizado ou inexistente")
    return {"cancelled": True}
