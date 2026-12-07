"""Saúde do servidor USCall pelo uscdiag (AGENTE-NOC item 29, ADR 0012, CONTRATO §16).

O uscdiag é um vigia **só leitura** dentro do servidor USCall. Ele manda para cá,
uma vez por minuto, o resumo do minuto (``m``: ``[mín, méd, máx]`` de cada métrica)
e, na hora, os eventos (gatilho abriu/fechou, captura). Aqui se guarda, se calcula
o estado da verificação ``uscdiag`` e se manda ao NOC no lote. **Nada é escrito no
servidor USCall**: o middleware só recebe.

As regras que não se re-derivam lendo o código:

- **Enrolamento por código curto.** A tela gera ``http://<ip>:<porta>/uscdiag/XXXX-XXXX``
  (Crockford, 8 caracteres, ~40 bits): um uso, 7 dias, ligado à verificação; gerar
  outro apaga o anterior. O uscdiag troca o código pela chave dele. Guarda-se **só o
  hash** do código e da chave. O vínculo é explícito, nunca pelo IP de origem.
- **Enrolar de novo a mesma verificação substitui a fonte** (servidor reinstalado):
  a antiga passa a receber 401. Repetir o MESMO enrolamento (mesma fonte, mesma chave,
  mesmo código — a resposta 201 se perdeu) devolve 201 de novo.
- **Forma inválida = 400 sem guardar nada.** O uscdiag registra e descarta; remandar
  igual não muda nada. Chave desconhecida em ``m`` é aceita e repassada (o NOC
  decide); chave conhecida com forma errada (ou nula) é recusada.
- **Só evento** (``amostras: 0`` e ``m: {}``) é o aviso imediato de gatilho: guarda os
  eventos, não guarda resumo e não conta no limite de 1 resumo a cada 10 s.
- **Estado (§16.4):** gatilho aberto = ``falha`` com o gatilho em ``ultimoErro``; 5 min
  sem resumo = ``falha`` ``uscdiag_calado``; resumo nos últimos 3 min e nenhum gatilho
  aberto = ``ok``; entre 3 e 5 min, mantém. Ela nunca derruba o equipamento para
  ``fora`` (``estados.estado_do_equipamento``). ``ultimoValor`` = CPU máxima do último
  minuto, em %.
- **Módulo ``uscall.saude`` desligado** (verificação ``pausada``): o POST é aceito
  (202), o contato é anotado, e nada mais — sem amostra e sem evento, como toda
  verificação pausada (CONTRATO §13.8).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any, cast

from sqlalchemy import Delete, delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session as DBSession

from middleware_monitor.core.models import (
    Equipamento,
    EventoDeEquipamento,
    UscdiagCodigo,
    UscdiagEvento,
    UscdiagFonte,
    UscdiagResumo,
    VerificacaoDeEquipamento,
)
from middleware_monitor.domain.equipamentos import estados
from middleware_monitor.integrations.network.base import ResultadoDaSonda

TIPO = "uscdiag"
MODULO = "uscall.saude"

# Crockford base32: sem I, L, O e U.
ALFABETO = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
TAMANHO_DO_CODIGO = 8
VALIDADE_DO_CODIGO = timedelta(days=7)

LIMITE_DO_CORPO = 64 * 1024
ENROLAR_POR_MINUTO = 5
INTERVALO_MINIMO_DE_RESUMO_S = 10.0

RESUMO_EM_DIA = timedelta(minutes=3)
CALADO = timedelta(minutes=5)
ERRO_CALADO = "uscdiag_calado"

LIMITE_AMOSTRAS_DE_SAUDE = 2000
GUARDA_DO_ENTREGUE = timedelta(hours=48)

MAXIMO_DE_AMOSTRAS = 120  # ciclos de 5 s num minuto são 12; folga para versão nova
MAXIMO_DE_EVENTOS = 200

_FONTE = re.compile(r"^ud_[0-9a-f]{16}$")
_CHAVE = re.compile(r"^[0-9a-f]{64}$")
_HORA_Z = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_TIPO_DE_EVENTO = re.compile(r"^[a-z][a-z0-9_.]{0,23}$")
_GATILHO = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")

# As métricas do §16.2 que têm forma conhecida: ``[mín, méd, máx]``. ``svc`` é
# ``{serviço: [mín, méd, máx]}``. O resto é repassado como veio.
METRICAS = frozenset(
    {
        "cpu",
        "iow",
        "load",
        "fila_esp",
        "fila_maior_s",
        "ag_livre",
        "ag_ocup",
        "ag_toca",
        "ag_pausa",
        "ag_indisp",
        "fila_parada_s",
        "tp_max",
        "tp_soma",
        "tp_qtd",
        "ami_con",
        "ami_tw",
        "ami_txq",
        "ami_rxq",
        "fpm_ativos",
        "fpm_ociosos",
        "fpm_fila",
        "reg_ruim",
        "cont_ok",
        "cont_ruim",
        "udp_err",
        "udp_buf",
        "ping_perda",
        "ast_ms",
        "ast_to",
    }
)


def _agora() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _hash(texto: str) -> str:
    return hashlib.sha256(texto.encode("utf-8")).hexdigest()


def _z(valor: datetime | None) -> str | None:
    return valor.replace(tzinfo=None).isoformat(timespec="seconds") + "Z" if valor else None


def _hora(valor: datetime | None) -> str | None:
    """UTC sem fuso, como o resto do lote (CONTRATO §8)."""
    return valor.replace(tzinfo=None).isoformat(timespec="seconds") if valor else None


# --- O código curto ----------------------------------------------------------------------


def normalizar_codigo(texto: Any) -> str | None:
    """O código como guardado: maiúsculas, sem hífen nem espaço. ``None`` se não é um
    código (tamanho errado ou letra fora do alfabeto — ``I L O U`` inclusive)."""
    if not isinstance(texto, str) or len(texto) > 32:
        return None
    limpo = texto.replace("-", "").replace(" ", "").upper()
    if len(limpo) != TAMANHO_DO_CODIGO or any(c not in ALFABETO for c in limpo):
        return None
    return limpo


def formatar_codigo(codigo: str) -> str:
    return f"{codigo[:4]}-{codigo[4:]}"


def gerar_codigo(db: DBSession, verificacao_id: str, agora: datetime | None = None) -> tuple[str, datetime]:
    """Um código novo para a verificação, já formatado (``XXXX-XXXX``), e quando vence.
    Apaga os códigos anteriores da mesma verificação. Não faz commit."""
    agora = agora or _agora()
    db.execute(delete(UscdiagCodigo).where(UscdiagCodigo.verificacao_id == verificacao_id))
    while True:
        codigo = "".join(secrets.choice(ALFABETO) for _ in range(TAMANHO_DO_CODIGO))
        if db.scalar(select(UscdiagCodigo.id).where(UscdiagCodigo.codigo_hash == _hash(codigo))) is None:
            break
    vence = agora + VALIDADE_DO_CODIGO
    db.add(
        UscdiagCodigo(
            codigo_hash=_hash(codigo), verificacao_id=verificacao_id, criado_em=agora, vence_em=vence
        )
    )
    db.flush()
    return formatar_codigo(codigo), vence


def codigo_pendente(
    db: DBSession, verificacao_id: str, agora: datetime | None = None
) -> UscdiagCodigo | None:
    """O código ainda não usado e não vencido da verificação (só para a tela dizer que existe)."""
    agora = agora or _agora()
    return db.scalar(
        select(UscdiagCodigo)
        .where(
            UscdiagCodigo.verificacao_id == verificacao_id,
            UscdiagCodigo.usado_em.is_(None),
            UscdiagCodigo.vence_em > agora,
        )
        .order_by(UscdiagCodigo.id.desc())
        .limit(1)
    )


# --- Limites por taxa (em memória: o serviço é um processo só, workers=1) ----------------


class _Janela:
    """No máximo ``limite`` tentativas por ``janela_s`` por chave."""

    def __init__(self, limite: int, janela_s: float) -> None:
        self.limite, self.janela_s = limite, janela_s
        self._vistas: dict[str, deque[float]] = {}
        self._trava = Lock()

    def permite(self, chave: str) -> bool:
        agora = time.monotonic()
        with self._trava:
            fila = self._vistas.setdefault(chave, deque())
            while fila and agora - fila[0] >= self.janela_s:
                fila.popleft()
            if len(fila) >= self.limite:
                return False
            fila.append(agora)
            if len(self._vistas) > 4096:  # não cresce sem fim com IP de passagem
                for k in [k for k, v in self._vistas.items() if not v]:
                    del self._vistas[k]
            return True

    def limpar(self) -> None:
        with self._trava:
            self._vistas.clear()


tentativas_de_enrolar = _Janela(ENROLAR_POR_MINUTO, 60.0)
_ultimo_resumo: dict[str, float] = {}
_trava_resumo = Lock()


def resumo_permitido(fonte: str, *, tem_eventos: bool) -> bool:
    """1 resumo por fonte a cada 10 s — salvo quando traz eventos (que passam sempre
    e contam como o resumo da janela)."""
    agora = time.monotonic()
    with _trava_resumo:
        anterior = _ultimo_resumo.get(fonte)
        if not tem_eventos and anterior is not None and agora - anterior < INTERVALO_MINIMO_DE_RESUMO_S:
            return False
        _ultimo_resumo[fonte] = agora
        return True


def limpar_limites() -> None:
    """Para os testes."""
    tentativas_de_enrolar.limpar()
    with _trava_resumo:
        _ultimo_resumo.clear()


# --- A forma (400 sem guardar) -----------------------------------------------------------


class ForaDeForma(ValueError):
    def __init__(self, erro: str, campo: str) -> None:
        super().__init__(erro)
        self.erro, self.campo = erro, campo

    def como_dict(self) -> dict[str, str]:
        return {"erro": self.erro, "campo": self.campo}


def _texto(corpo: dict[str, Any], campo: str, limite: int) -> str:
    valor = corpo.get(campo)
    if not isinstance(valor, str) or not valor.strip() or len(valor) > limite:
        raise ForaDeForma(f"{campo} é texto de 1 a {limite} caracteres.", campo)
    return valor.strip()


def _hora_z(valor: Any, campo: str) -> datetime:
    if not isinstance(valor, str) or not _HORA_Z.match(valor):
        raise ForaDeForma(f"{campo} é hora UTC com Z (AAAA-MM-DDTHH:MM:SSZ).", campo)
    try:
        return datetime.fromisoformat(valor[:-1]).replace(microsecond=0)
    except ValueError as exc:
        raise ForaDeForma(f"{campo} não é uma hora válida.", campo) from exc


def _numero(valor: Any) -> bool:
    return isinstance(valor, int | float) and not isinstance(valor, bool) and valor == valor  # noqa: PLR0124


def _tripla(valor: Any, campo: str) -> None:
    if not isinstance(valor, list) or len(valor) != 3 or not all(_numero(v) for v in valor):
        raise ForaDeForma(f"{campo} é [mín, méd, máx] com três números.", campo)


def validar_m(m: Any) -> dict[str, Any]:
    if not isinstance(m, dict):
        raise ForaDeForma("m é um objeto.", "m")
    for chave, valor in m.items():
        if chave == "svc":
            if not isinstance(valor, dict):
                raise ForaDeForma("m.svc é {serviço: [mín, méd, máx]}.", "m.svc")
            for servico, tripla in valor.items():
                if not isinstance(servico, str) or not servico or len(servico) > 64:
                    raise ForaDeForma("m.svc: nome de serviço é texto de até 64.", "m.svc")
                _tripla(tripla, f"m.svc.{servico}")
        elif chave in METRICAS:
            _tripla(valor, f"m.{chave}")
        elif valor is None:
            # Chave desconhecida vai como veio — mas nulo nunca (§16.2).
            raise ForaDeForma(f"m.{chave} não pode ser nulo (métrica ausente fica fora).", f"m.{chave}")
    return m


def _evento(item: Any, i: int) -> dict[str, Any]:
    onde = f"eventos[{i}]"
    if not isinstance(item, dict):
        raise ForaDeForma(f"{onde} é um objeto.", onde)
    eid = item.get("id")
    if not isinstance(eid, int) or isinstance(eid, bool) or not 0 <= eid < 2**62:
        raise ForaDeForma(f"{onde}.id é um inteiro >= 0.", f"{onde}.id")
    em = _hora_z(item.get("em"), f"{onde}.em")
    tipo = item.get("tipo")
    if not isinstance(tipo, str) or not _TIPO_DE_EVENTO.match(tipo):
        raise ForaDeForma(f"{onde}.tipo é texto minúsculo de até 24 (ex.: gatilho.abriu).", f"{onde}.tipo")
    gatilho = item.get("gatilho")
    if tipo in ("gatilho.abriu", "gatilho.fechou") or gatilho is not None:
        if not isinstance(gatilho, str) or not _GATILHO.match(gatilho):
            raise ForaDeForma(f"{onde}.gatilho é o nome do gatilho (até 64).", f"{onde}.gatilho")
    for campo, limite in (("detalhe", 500), ("captura", 128)):
        valor = item.get(campo)
        if valor is not None and (not isinstance(valor, str) or len(valor) > limite):
            raise ForaDeForma(f"{onde}.{campo} é texto de até {limite}.", f"{onde}.{campo}")
    return {**item, "_em": em}


@dataclass
class Resumo:
    fonte: str
    hostname: str
    versao: str
    minuto: datetime
    amostras: int
    m: dict[str, Any]
    eventos: list[dict[str, Any]]

    @property
    def so_eventos(self) -> bool:
        return self.amostras == 0


def validar_resumo(corpo: Any) -> Resumo:
    """O corpo do §16.2, conferido. ``ForaDeForma`` com o campo."""
    if not isinstance(corpo, dict):
        raise ForaDeForma("o corpo é um objeto JSON.", "corpo")
    fonte = corpo.get("fonte")
    if not isinstance(fonte, str) or not _FONTE.match(fonte):
        raise ForaDeForma("fonte é ud_ e 16 hexadecimais.", "fonte")
    hostname = _texto(corpo, "hostname", 128)
    versao = _texto(corpo, "versao", 32)
    minuto = _hora_z(corpo.get("minuto"), "minuto").replace(second=0)
    amostras = corpo.get("amostras")
    if not isinstance(amostras, int) or isinstance(amostras, bool) or not 0 <= amostras <= MAXIMO_DE_AMOSTRAS:
        raise ForaDeForma(f"amostras é um inteiro de 0 a {MAXIMO_DE_AMOSTRAS}.", "amostras")
    m = validar_m(corpo.get("m"))
    bruto = corpo.get("eventos")
    bruto = [] if bruto is None else bruto
    if not isinstance(bruto, list) or len(bruto) > MAXIMO_DE_EVENTOS:
        raise ForaDeForma(f"eventos é uma lista de até {MAXIMO_DE_EVENTOS}.", "eventos")
    eventos = [_evento(e, i) for i, e in enumerate(bruto)]
    if amostras == 0:
        # O aviso imediato de gatilho: só eventos. Vazio não é sucesso.
        if m:
            raise ForaDeForma("com amostras 0, m vem vazio (é só o aviso de evento).", "m")
        if not eventos:
            raise ForaDeForma("sem amostras e sem eventos: nada a receber.", "eventos")
    elif not m:
        raise ForaDeForma("m vem com as métricas do minuto.", "m")
    return Resumo(fonte, hostname, versao, minuto, amostras, m, eventos)


@dataclass
class Enrolamento:
    codigo: str
    fonte: str
    chave: str
    hostname: str
    versao: str


def validar_enrolamento(corpo: Any) -> Enrolamento:
    if not isinstance(corpo, dict):
        raise ForaDeForma("o corpo é um objeto JSON.", "corpo")
    codigo = normalizar_codigo(corpo.get("codigo"))
    if codigo is None:
        # Código com forma errada é "não existe": a mesma resposta de código vencido.
        raise LookupError("codigo")
    fonte = corpo.get("fonte")
    if not isinstance(fonte, str) or not _FONTE.match(fonte):
        raise ForaDeForma("fonte é ud_ e 16 hexadecimais.", "fonte")
    chave = corpo.get("chave")
    chave = chave.lower() if isinstance(chave, str) else chave
    if not isinstance(chave, str) or not _CHAVE.match(chave):
        raise ForaDeForma("chave é 64 hexadecimais.", "chave")
    return Enrolamento(codigo, fonte, chave, _texto(corpo, "hostname", 128), _texto(corpo, "versao", 32))


# --- Enrolar -----------------------------------------------------------------------------


def enrolar(db: DBSession, pedido: Enrolamento, agora: datetime | None = None) -> dict[str, str] | None:
    """Troca o código pela fonte. ``None`` = código que não existe, já usado ou
    vencido (404). Não faz commit."""
    agora = agora or _agora()
    chave_hash = _hash(pedido.chave)
    cod = db.scalar(select(UscdiagCodigo).where(UscdiagCodigo.codigo_hash == _hash(pedido.codigo)))
    if cod is None or cod.vence_em <= agora:
        return None
    vf = db.get(VerificacaoDeEquipamento, cod.verificacao_id)
    if vf is None or vf.tipo != TIPO:
        return None
    eq = db.get(Equipamento, vf.equipamento_id)
    if eq is None:
        return None
    resposta = {"equipamento": eq.nome, "verificacao": vf.id}
    if cod.usado_em is not None:
        repetido = cod.usado_por == pedido.fonte and hmac.compare_digest(
            cod.usado_chave_hash or "", chave_hash
        )
        atual = db.get(UscdiagFonte, pedido.fonte)
        if repetido and atual is not None and atual.verificacao_id == vf.id:
            return resposta  # a resposta 201 se perdeu: o mesmo enrolamento, de novo
        return None
    # Substitui: a fonte que estava nesta verificação, a mesma fonte noutra
    # verificação e quem por acaso tinha esta chave.
    db.execute(
        delete(UscdiagFonte).where(
            (UscdiagFonte.verificacao_id == vf.id)
            | (UscdiagFonte.fonte == pedido.fonte)
            | (UscdiagFonte.chave_hash == chave_hash)
        )
    )
    db.flush()
    db.add(
        UscdiagFonte(
            fonte=pedido.fonte,
            chave_hash=chave_hash,
            hostname=pedido.hostname,
            versao=pedido.versao,
            verificacao_id=vf.id,
            enrolado_em=agora,
            visto_em=None,
            ultimo_resumo_em=None,
            gatilhos="{}",
        )
    )
    cod.usado_em, cod.usado_por, cod.usado_chave_hash = agora, pedido.fonte, chave_hash
    db.flush()
    return resposta


def fonte_da_chave(db: DBSession, chave: str) -> UscdiagFonte | None:
    chave = chave.strip().lower()
    if not _CHAVE.match(chave):
        return None
    achada = db.scalar(select(UscdiagFonte).where(UscdiagFonte.chave_hash == _hash(chave)))
    # O índice achou pelo hash; a comparação em tempo constante é a trava final.
    if achada is None or not hmac.compare_digest(achada.chave_hash, _hash(chave)):
        return None
    return achada


# --- Receber -----------------------------------------------------------------------------


def _gatilhos(fonte: UscdiagFonte) -> dict[str, dict[str, Any]]:
    try:
        valor = json.loads(fonte.gatilhos or "{}")
    except ValueError:
        return {}
    return {k: v for k, v in valor.items() if isinstance(v, dict)} if isinstance(valor, dict) else {}


def _aplicar_gatilho(gatilhos: dict[str, dict[str, Any]], ev: dict[str, Any]) -> bool:
    """Atualiza o estado dos gatilhos com o evento. Só o evento mais novo (por id) de
    cada gatilho vale: o reenvio da fila pode chegar fora de ordem."""
    tipo, eid = ev["tipo"], ev["id"]
    if tipo == "vigia.iniciou":
        # O vigia recomeçou: os gatilhos de antes dele não estão mais abertos.
        mudou = False
        for g in gatilhos.values():
            if g.get("aberto") and int(g.get("id", -1)) < eid:
                g.update(aberto=False, id=eid)
                mudou = True
        return mudou
    if tipo not in ("gatilho.abriu", "gatilho.fechou"):
        return False
    nome = ev["gatilho"]
    atual = gatilhos.get(nome)
    if atual is not None and int(atual.get("id", -1)) >= eid:
        return False
    aberto = tipo == "gatilho.abriu"
    gatilhos[nome] = {"aberto": aberto, "id": eid, "detalhe": (ev.get("detalhe") or "")[:200]}
    return atual is None or bool(atual.get("aberto")) != aberto


def _de_para(ev: dict[str, Any]) -> tuple[str, str]:
    if ev["tipo"] == "gatilho.abriu":
        return "fechado", "aberto"
    if ev["tipo"] == "gatilho.fechou":
        return "aberto", "fechado"
    return "", ""


@dataclass
class Recebido:
    verificacao: str
    resumo_guardado: bool
    eventos_novos: int
    gatilhos_mudaram: bool
    pausada: bool


def receber(db: DBSession, fonte: UscdiagFonte, r: Resumo, agora: datetime | None = None) -> Recebido:
    """Guarda o resumo e os eventos. Não faz commit."""
    agora = agora or _agora()
    vf = db.get(VerificacaoDeEquipamento, fonte.verificacao_id)
    fonte.visto_em = agora
    fonte.hostname, fonte.versao = r.hostname, r.versao
    from middleware_monitor.domain.equipamentos import modulos

    # Como o job: pausada, ou de módulo desligado se a pausa ainda não foi aplicada.
    pausada = vf is None or vf.estado == estados.PAUSADA or MODULO not in modulos.aceitos(db)
    if pausada:
        # Módulo desligado: sem amostra e sem evento (CONTRATO §13.8).
        return Recebido(fonte.verificacao_id, False, 0, False, True)
    assert vf is not None
    guardado = False
    if not r.so_eventos:
        fonte.ultimo_resumo_em = agora
        repetido = db.scalar(
            select(UscdiagResumo.id).where(
                UscdiagResumo.fonte == fonte.fonte, UscdiagResumo.minuto == r.minuto
            )
        )
        if repetido is None:  # o mesmo minuto reenviado (202 perdido) não duplica
            db.add(
                UscdiagResumo(
                    fonte=fonte.fonte,
                    verificacao_id=vf.id,
                    minuto=r.minuto,
                    amostras=r.amostras,
                    m=json.dumps(r.m, ensure_ascii=False, separators=(",", ":")),
                    recebido_em=agora,
                )
            )
            guardado = True
    gatilhos = _gatilhos(fonte)
    mudaram = False
    novos = 0
    vistos: set[int] = set()
    for ev in sorted(r.eventos, key=lambda e: e["id"]):
        if ev["id"] in vistos:
            continue
        vistos.add(ev["id"])
        if db.get(UscdiagEvento, (fonte.fonte, ev["id"])) is not None:
            continue  # idempotência por (fonte, id)
        de, para = _de_para(ev)
        bruto = {k: v for k, v in ev.items() if not k.startswith("_")}
        evento = EventoDeEquipamento(
            equipamento_id=vf.equipamento_id,
            verificacao_id=vf.id,
            tipo=f"{TIPO}.{ev['tipo']}"[:32],
            de=de,
            para=para,
            em=ev["_em"],
            detalhe=(ev.get("detalhe") or None),
        )
        db.add(evento)
        db.flush()
        db.add(
            UscdiagEvento(
                fonte=fonte.fonte,
                id_origem=ev["id"],
                evento_id=evento.id,
                recebido_em=agora,
                bruto=json.dumps(bruto, ensure_ascii=False, separators=(",", ":")),
            )
        )
        novos += 1
        mudaram = _aplicar_gatilho(gatilhos, ev) or mudaram
    if mudaram:
        fonte.gatilhos = json.dumps(gatilhos, ensure_ascii=False, sort_keys=True)
    db.flush()
    return Recebido(vf.id, guardado, novos, mudaram, False)


# --- O estado da verificação (§16.4) -----------------------------------------------------


def _cpu_maxima(db: DBSession, fonte: str) -> int | None:
    ultimo = db.scalar(
        select(UscdiagResumo)
        .where(UscdiagResumo.fonte == fonte)
        .order_by(UscdiagResumo.minuto.desc())
        .limit(1)
    )
    if ultimo is None:
        return None
    try:
        cpu = json.loads(ultimo.m).get("cpu")
    except (ValueError, AttributeError):
        return None
    if isinstance(cpu, list) and len(cpu) == 3 and _numero(cpu[2]):
        maxima: float = cpu[2]
        return round(maxima)
    return None


def avaliar(db: DBSession, verificacao_id: str, agora: datetime | None = None) -> ResultadoDaSonda | None:
    """O resultado da verificação ``uscdiag`` agora — ou ``None`` quando não há o que
    decidir (sem fonte enrolada, ou entre 3 e 5 min sem resumo: mantém o estado)."""
    agora = agora or _agora()
    fonte = db.scalar(select(UscdiagFonte).where(UscdiagFonte.verificacao_id == verificacao_id))
    if fonte is None:
        return None
    base = fonte.ultimo_resumo_em or fonte.enrolado_em
    cpu = _cpu_maxima(db, fonte.fonte)
    if agora - base >= CALADO:
        return ResultadoDaSonda(ok=False, valor=cpu, erro=ERRO_CALADO)
    abertos = sorted((n, g) for n, g in _gatilhos(fonte).items() if g.get("aberto"))
    if abertos:
        texto = "; ".join(f"{n} ({g['detalhe']})" if g.get("detalhe") else n for n, g in abertos)
        return ResultadoDaSonda(ok=False, valor=cpu, erro=f"gatilho aberto: {texto}"[:500])
    if fonte.ultimo_resumo_em is not None and agora - fonte.ultimo_resumo_em <= RESUMO_EM_DIA:
        return ResultadoDaSonda(ok=True, valor=cpu)
    return None


def sem_decisao(db: DBSession, verificacao_id: str) -> str:
    """Por que ``avaliar`` não decidiu — para a leitura avulsa ("Verificar agora")."""
    fonte = db.scalar(select(UscdiagFonte).where(UscdiagFonte.verificacao_id == verificacao_id))
    if fonte is None:
        return "aguardando enrolamento do uscdiag"
    return "sem resumo recente do uscdiag (entre 3 e 5 min)"


# --- A tela ------------------------------------------------------------------------------


def situacao(db: DBSession, verificacao_id: str, agora: datetime | None = None) -> dict[str, Any]:
    """Para a tela do equipamento: a fonte ligada (ou nenhuma) e o código pendente."""
    agora = agora or _agora()
    fonte = db.scalar(select(UscdiagFonte).where(UscdiagFonte.verificacao_id == verificacao_id))
    cod = codigo_pendente(db, verificacao_id, agora)
    return {
        "fonte": (
            {
                "fonte": fonte.fonte,
                "hostname": fonte.hostname,
                "versao": fonte.versao,
                "enroladoEm": _z(fonte.enrolado_em),
                "vistoEm": _z(fonte.visto_em),
                "ultimoResumoEm": _z(fonte.ultimo_resumo_em),
                "gatilhosAbertos": sorted(n for n, g in _gatilhos(fonte).items() if g.get("aberto")),
            }
            if fonte
            else None
        ),
        "codigoPendente": (
            {"criadoEm": _z(cod.criado_em), "venceEm": _z(cod.vence_em)} if cod is not None else None
        ),
    }


# --- O lote e o retrato (§16.3 e §16.5) --------------------------------------------------


def amostras_de_saude(db: DBSession, cursor: int) -> tuple[list[dict[str, Any]], int, bool]:
    linhas = db.scalars(
        select(UscdiagResumo)
        .where(UscdiagResumo.id > cursor)
        .order_by(UscdiagResumo.id)
        .limit(LIMITE_AMOSTRAS_DE_SAUDE)
    ).all()
    itens = []
    for r in linhas:
        try:
            m = json.loads(r.m)
        except ValueError:
            m = {}
        itens.append(
            {
                "id": r.id,
                "verificacao": r.verificacao_id,
                "minuto": _z(r.minuto),
                "amostras": r.amostras,
                "m": m,
            }
        )
    novo = int(linhas[-1].id) if linhas else cursor
    return itens, novo, len(linhas) == LIMITE_AMOSTRAS_DE_SAUDE


def brutos_dos_eventos(db: DBSession, ids: list[int]) -> dict[int, dict[str, Any]]:
    """O evento do uscdiag como veio, por id de ``equipamento_eventos``."""
    if not ids:
        return {}
    saida = {}
    for linha in db.scalars(select(UscdiagEvento).where(UscdiagEvento.evento_id.in_(ids))).all():
        try:
            saida[int(linha.evento_id or 0)] = json.loads(linha.bruto)
        except ValueError:
            continue
    return saida


VOLATEIS_DA_FONTE = frozenset({"vistoEm"})


def fontes(db: DBSession) -> list[dict[str, Any]]:
    """``fontesUscdiag[]`` do retrato."""
    return [
        {
            "fonte": f.fonte,
            "hostname": f.hostname,
            "versao": f.versao,
            "verificacao": f.verificacao_id,
            "enroladoEm": _hora(f.enrolado_em),
            "vistoEm": _hora(f.visto_em),
        }
        for f in db.scalars(select(UscdiagFonte).order_by(UscdiagFonte.fonte)).all()
    ]


def sha256_das_fontes(itens: list[dict[str, Any]]) -> str:
    """Sem o ``vistoEm``, que muda a cada minuto: contato não é mudança."""
    estavel = [{k: v for k, v in f.items() if k not in VOLATEIS_DA_FONTE} for f in itens]
    return hashlib.sha256(
        json.dumps(estavel, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


# --- A poda (00:30) ----------------------------------------------------------------------


def _apagar(db: DBSession, stmt: Delete) -> int:
    return int(cast("CursorResult[Any]", db.execute(stmt)).rowcount or 0)


def podar(
    db: DBSession, cursor_entregue: int | None, *, retencao_sem_noc: timedelta, agora: datetime | None = None
) -> dict[str, int]:
    """48 h do que já foi entregue ao NOC; o que não foi entregue fica até a retenção
    do ping (NOC fora do ar não perde nada, mas o disco não cresce sem fim). Eventos
    de idempotência ficam 48 h (a fila do uscdiag guarda 24 h). Códigos usados ou
    vencidos há mais de um dia saem. Não faz commit."""
    agora = agora or _agora()
    corte = agora - GUARDA_DO_ENTREGUE
    resumos = 0
    if cursor_entregue:
        resumos += _apagar(
            db,
            delete(UscdiagResumo).where(
                UscdiagResumo.id <= cursor_entregue, UscdiagResumo.recebido_em < corte
            ),
        )
    resumos += _apagar(db, delete(UscdiagResumo).where(UscdiagResumo.recebido_em < agora - retencao_sem_noc))
    eventos = _apagar(db, delete(UscdiagEvento).where(UscdiagEvento.recebido_em < corte))
    um_dia = agora - timedelta(days=1)
    codigos = _apagar(
        db,
        delete(UscdiagCodigo).where((UscdiagCodigo.vence_em < um_dia) | (UscdiagCodigo.usado_em < um_dia)),
    )
    return {"resumos": resumos, "eventos": eventos, "codigos": codigos}
