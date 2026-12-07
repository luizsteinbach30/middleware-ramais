"""Saúde do USCall pelo uscdiag (AGENTE-NOC item 29, ADR 0012, CONTRATO §16).

O que se prova aqui:

- **enrolar**: o feliz (201, só hashes no banco), código usado, vencido, invalidado
  por outro, forma errada, 429 depois de 5 por minuto, o mesmo enrolamento repetido
  (201 de novo) e o re-enrolamento que substitui a fonte (a antiga leva 401);
- **resumo**: 202, 400 com ``{erro, campo}`` e nada guardado, 401, 413, a taxa de 1 a
  cada 10 s (evento passa; só evento nem conta), a idempotência dos eventos por
  ``(fonte, id)`` e a chave desconhecida de ``m`` repassada;
- **estado** da verificação (§16.4): ok, gatilho aberto (degradado, com o gatilho no
  ``ultimoErro``), gatilho fechado (normalizou), calado (``uscdiag_calado``) e nunca
  ``fora``; módulo desligado = aceito e descartado;
- **lote**: ``amostrasDeSaude`` por cursor, ``fontesUscdiag`` só quando muda, o evento
  como veio em ``uscdiag``; **poda** de 48 h do entregue;
- **cadastro e manifesto**: ``uscdiag`` só em servidor, uma por equipamento, módulo
  ``uscall.saude`` v1 ``homologado: false``;
- **tela**: gerar a URL (admin, CSRF), a situação, e a página de ``/uscdiag/<código>``.
"""

from __future__ import annotations

import json
import re
import secrets
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from sqlalchemy import func, select

from middleware_monitor.core.models import (
    AmostraDeVerificacao,
    Equipamento,
    EventoDeEquipamento,
    UscdiagCodigo,
    UscdiagEvento,
    UscdiagFonte,
    UscdiagResumo,
    VerificacaoDeEquipamento,
)
from middleware_monitor.domain.auth.service import bootstrap_admin
from middleware_monitor.domain.equipamentos import lista, modulos, uscdiag
from middleware_monitor.domain.noc import estado, manifesto, telemetria
from middleware_monitor.jobs.monitor_equipamentos import avaliar_uscdiag_agora, run_monitor_equipamentos
from middleware_monitor.jobs.noc_agent import run_noc_telemetria
from tests.api.test_noc_agent import AutoridadeDeTeste, _enrolado_direto
from tests.api.test_noc_equipamentos import _definir
from tests.api.test_noc_tarefas import _limpo, _processar  # noqa: F401
from tests.api.test_noc_telemetria import URL, _corpo

EQ = "eq_servidor000001"
VF_PING = "vf_ping00000001"
VF_US = "vf_uscd00000001"
FONTE = "ud_3f9a0c51e2b74d68"
ENROLAR = "/api/uscdiag/v1/enrolar"
RESUMO = "/api/uscdiag/v1/resumo"


def _agora() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _minuto(atras: int = 0) -> str:
    m = (_agora() - timedelta(minutes=atras)).replace(second=0, microsecond=0)
    return m.isoformat() + "Z"


@pytest.fixture(autouse=True)
def _limites_zerados():
    uscdiag.limpar_limites()
    yield
    uscdiag.limpar_limites()


def _servidor(db, *, com_ping: bool = True, aceitar: bool = True) -> None:
    agora = _agora()
    eq = Equipamento(
        id=EQ,
        ref="noc-app01",
        tipo="servidor",
        nome="APP-01",
        host="172.21.210.10",
        tentativas_para_cair=3,
        estado="desconhecido",
        estado_desde=agora,
        criado_em=agora,
        atualizado_em=agora,
    )
    verificacoes = [(VF_US, "uscdiag")]
    if com_ping:
        verificacoes.insert(0, (VF_PING, "icmp"))
    for i, (vid, tipo) in enumerate(verificacoes):
        eq.verificacoes.append(
            VerificacaoDeEquipamento(
                id=vid,
                ref=f"noc-{vid}",
                posicao=i,
                tipo=tipo,
                parametros="{}",
                intervalo_s=60,
                estado="ok" if tipo == "icmp" else "desconhecido",
                estado_desde=agora,
                falhas_seguidas=0,
                ultima_em=agora if tipo == "icmp" else None,
            )
        )
    db.add(eq)
    db.commit()
    if aceitar:
        modulos.definir(db, {"uscall.saude": True}, por="local:teste")
        db.commit()


def _codigo(db, vid: str = VF_US) -> str:
    codigo, _vence = uscdiag.gerar_codigo(db, vid)
    db.commit()
    return codigo


def _pedido(codigo: str, *, fonte: str = FONTE, chave: str | None = None) -> tuple[dict, str]:
    chave = chave or secrets.token_hex(32)
    return {"codigo": codigo, "fonte": fonte, "chave": chave, "hostname": "APP-01", "versao": "1.4.0"}, chave


def _enrolado(client, db) -> str:
    corpo, chave = _pedido(_codigo(db))
    r = client.post(ENROLAR, json=corpo)
    assert r.status_code == 201, r.text
    return chave


def _resumo(**extra) -> dict:
    corpo = {
        "fonte": FONTE,
        "hostname": "APP-01",
        "versao": "1.4.0",
        "minuto": _minuto(),
        "amostras": 12,
        "m": {
            "cpu": [0.4, 12.1, 18.7],
            "svc": {"asterisk": [29.0, 30.6, 31.0]},
            "ping_perda": [0, 0, 0],
            "metrica_nova": {"qualquer": [1, 2]},
        },
    }
    corpo.update(extra)
    return corpo


def _mandar(client, chave: str, corpo: dict):
    return client.post(RESUMO, json=corpo, headers={"Authorization": f"Bearer {chave}"})


def _evento(eid: int, tipo: str, **extra) -> dict:
    return {"id": eid, "em": _minuto(), "tipo": tipo, **extra}


def _vf(db, vid: str = VF_US) -> VerificacaoDeEquipamento:
    db.expire_all()
    vf = db.get(VerificacaoDeEquipamento, vid)
    assert vf is not None
    return vf


def _eq(db) -> Equipamento:
    db.expire_all()
    eq = db.get(Equipamento, EQ)
    assert eq is not None
    return eq


# --- O código --------------------------------------------------------------------------


def test_codigo_crockford_de_8_sem_ilou_e_hifen_e_minusculas_ignorados(db) -> None:
    _servidor(db)
    codigo = _codigo(db)
    assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}", codigo)
    assert uscdiag.normalizar_codigo(codigo.lower()) == codigo.replace("-", "")
    assert uscdiag.normalizar_codigo("K7QM4PXI") is None  # I fora do alfabeto
    assert uscdiag.normalizar_codigo("K7QM-4PX") is None
    # Só o hash fica guardado.
    [linha] = db.scalars(select(UscdiagCodigo)).all()
    assert codigo.replace("-", "") not in json.dumps([linha.codigo_hash])
    assert linha.vence_em - linha.criado_em == timedelta(days=7)


# --- Enrolar ---------------------------------------------------------------------------


def test_enrolar_feliz_guarda_so_hashes(client, db) -> None:
    _servidor(db)
    codigo = _codigo(db)
    corpo, chave = _pedido(codigo.lower())  # minúsculas e hífen ignorados
    r = client.post(ENROLAR, json=corpo)
    assert r.status_code == 201, r.text
    assert r.json() == {"equipamento": "APP-01", "verificacao": VF_US}
    db.expire_all()
    [fonte] = db.scalars(select(UscdiagFonte)).all()
    assert (fonte.fonte, fonte.hostname, fonte.versao, fonte.verificacao_id) == (
        FONTE,
        "APP-01",
        "1.4.0",
        VF_US,
    )
    assert fonte.chave_hash != chave and chave not in fonte.chave_hash
    [cod] = db.scalars(select(UscdiagCodigo)).all()
    assert cod.usado_em is not None


def test_codigo_usado_vencido_invalidado_e_inexistente_dao_404(client, db) -> None:
    _servidor(db)
    primeiro = _codigo(db)
    segundo = _codigo(db)  # invalida o primeiro
    assert client.post(ENROLAR, json=_pedido(primeiro)[0]).status_code == 404
    assert client.post(ENROLAR, json=_pedido(segundo)[0]).status_code == 201
    # Usado, por outra fonte: 404.
    outro = _pedido(segundo, fonte="ud_0000000000000001")[0]
    assert client.post(ENROLAR, json=outro).status_code == 404
    # Vencido.
    terceiro = _codigo(db)
    db.query(UscdiagCodigo).update({UscdiagCodigo.vence_em: _agora() - timedelta(seconds=1)})
    db.commit()
    assert client.post(ENROLAR, json=_pedido(terceiro)[0]).status_code == 404
    # Inexistente e com forma de código errada: a mesma resposta (sem o limite por IP no meio).
    uscdiag.limpar_limites()
    assert client.post(ENROLAR, json=_pedido("ZZZZ-ZZZZ")[0]).status_code == 404
    assert client.post(ENROLAR, json=_pedido("nada")[0]).status_code == 404


def test_o_mesmo_enrolamento_repetido_da_201_de_novo(client, db) -> None:
    """A resposta 201 se perdeu: o uscdiag manda de novo o mesmo pedido."""
    _servidor(db)
    corpo, _chave = _pedido(_codigo(db))
    assert client.post(ENROLAR, json=corpo).status_code == 201
    assert client.post(ENROLAR, json=corpo).status_code == 201
    outra_chave = {**corpo, "chave": secrets.token_hex(32)}
    assert client.post(ENROLAR, json=outra_chave).status_code == 404


def test_enrolar_com_forma_errada_da_400_com_o_campo(client, db) -> None:
    _servidor(db)
    corpo, _ = _pedido(_codigo(db))
    r = client.post(ENROLAR, json={**corpo, "fonte": "APP-01"})
    assert r.status_code == 400 and r.json()["campo"] == "fonte"
    r = client.post(ENROLAR, json={**corpo, "chave": "curta"})
    assert r.status_code == 400 and r.json()["campo"] == "chave"
    assert db.scalar(select(func.count()).select_from(UscdiagFonte)) == 0


def test_enrolar_limita_5_por_minuto_por_ip(client, db) -> None:
    _servidor(db)
    for _ in range(5):
        assert client.post(ENROLAR, json=_pedido("ZZZZ-ZZZZ")[0]).status_code == 404
    r = client.post(ENROLAR, json=_pedido(_codigo(db))[0])
    assert r.status_code == 429
    assert db.scalar(select(func.count()).select_from(UscdiagFonte)) == 0


def test_reenrolar_a_mesma_verificacao_substitui_a_fonte(client, db) -> None:
    _servidor(db)
    antiga = _enrolado(client, db)
    assert _mandar(client, antiga, _resumo()).status_code == 202
    corpo, nova = _pedido(_codigo(db), fonte="ud_aaaaaaaaaaaaaaaa")
    assert client.post(ENROLAR, json=corpo).status_code == 201
    db.expire_all()
    assert [f.fonte for f in db.scalars(select(UscdiagFonte)).all()] == ["ud_aaaaaaaaaaaaaaaa"]
    assert _mandar(client, antiga, _resumo(minuto=_minuto(1))).status_code == 401
    assert _mandar(client, nova, _resumo(fonte="ud_aaaaaaaaaaaaaaaa", minuto=_minuto(1))).status_code == 202


# --- Receber ---------------------------------------------------------------------------


def test_resumo_aceito_guarda_m_como_veio(client, db) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    r = _mandar(client, chave, _resumo())
    assert r.status_code == 202, r.text
    assert r.json()["resumoGuardado"] is True
    db.expire_all()
    [resumo] = db.scalars(select(UscdiagResumo)).all()
    m = json.loads(resumo.m)
    assert m["metrica_nova"] == {"qualquer": [1, 2]}  # chave desconhecida repassada
    assert (resumo.verificacao_id, resumo.amostras) == (VF_US, 12)
    # O mesmo minuto reenviado (202 perdido) não duplica.
    uscdiag.limpar_limites()
    assert _mandar(client, chave, _resumo()).status_code == 202
    assert db.scalar(select(func.count()).select_from(UscdiagResumo)) == 1


@pytest.mark.parametrize(
    ("mexer", "campo"),
    [
        ({"m": {"cpu": [1, 2]}}, "m.cpu"),
        ({"m": {"cpu": [1, 2, None]}}, "m.cpu"),
        ({"m": {"cpu": [1, 2, 3], "iow": None}}, "m.iow"),
        ({"m": {"cpu": [1, 2, 3], "novidade": None}}, "m.novidade"),
        ({"m": {"svc": {"asterisk": "alto"}}}, "m.svc.asterisk"),
        ({"m": {}}, "m"),
        ({"minuto": "2026-12-07 10:49"}, "minuto"),
        ({"amostras": -1}, "amostras"),
        ({"amostras": True}, "amostras"),
        ({"hostname": ""}, "hostname"),
        ({"eventos": [{"id": "x", "em": "2026-12-07T10:49:31Z", "tipo": "gatilho.abriu"}]}, "eventos[0].id"),
        (
            {"eventos": [{"id": 1, "em": "2026-12-07T10:49:31Z", "tipo": "gatilho.abriu"}]},
            "eventos[0].gatilho",
        ),
        ({"amostras": 0, "m": {}}, "eventos"),
        ({"amostras": 0, "eventos": [{"id": 1, "em": "2026-12-07T10:49:31Z", "tipo": "vigia.iniciou"}]}, "m"),
    ],
)
def test_resumo_fora_de_forma_da_400_com_o_campo_e_nada_guardado(client, db, mexer, campo) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    r = _mandar(client, chave, _resumo(**mexer))
    assert r.status_code == 400, r.text
    assert r.json()["campo"] == campo and r.json()["erro"]
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(UscdiagResumo)) == 0
    assert db.scalar(select(func.count()).select_from(EventoDeEquipamento)) == 0


def test_resumo_sem_chave_ou_com_chave_errada_da_401(client, db) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    assert client.post(RESUMO, json=_resumo()).status_code == 401
    assert _mandar(client, secrets.token_hex(32), _resumo()).status_code == 401
    # A chave é de outra fonte que a do corpo.
    assert _mandar(client, chave, _resumo(fonte="ud_bbbbbbbbbbbbbbbb")).status_code == 401
    assert db.scalar(select(func.count()).select_from(UscdiagResumo)) == 0


def test_resumo_maior_que_64kb_da_413(client, db) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    grande = _resumo(m={"cpu": [1, 2, 3], "enchimento": "x" * (64 * 1024)})
    assert _mandar(client, chave, grande).status_code == 413


def test_taxa_de_um_resumo_a_cada_10s_salvo_com_evento(client, db) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    assert _mandar(client, chave, _resumo(minuto=_minuto(2))).status_code == 202
    assert _mandar(client, chave, _resumo(minuto=_minuto(1))).status_code == 429
    # Só evento (amostras 0, m {}): passa e não conta.
    so_evento = _resumo(amostras=0, m={}, eventos=[_evento(1, "gatilho.abriu", gatilho="cpu_alta")])
    assert _mandar(client, chave, so_evento).status_code == 202
    # Resumo do minuto com evento: passa.
    com_evento = _resumo(minuto=_minuto(1), eventos=[_evento(2, "gatilho.fechou", gatilho="cpu_alta")])
    assert _mandar(client, chave, com_evento).status_code == 202
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(UscdiagResumo)) == 2  # o só-evento não vira resumo


def test_eventos_idempotentes_por_fonte_e_id(client, db) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    ev = _evento(17, "captura.feita", detalhe="cpu=92 por 30 s", captura="20261207-0749_cpu_alta")
    so = _resumo(amostras=0, m={}, eventos=[ev, ev])
    assert _mandar(client, chave, so).status_code == 202
    r = _mandar(client, chave, so)
    assert r.status_code == 202 and r.json()["eventosNovos"] == 0
    db.expire_all()
    [evento] = db.scalars(select(EventoDeEquipamento).where(EventoDeEquipamento.tipo.like("uscdiag.%"))).all()
    assert (evento.tipo, evento.detalhe, evento.verificacao_id, evento.equipamento_id) == (
        "uscdiag.captura.feita",
        "cpu=92 por 30 s",
        VF_US,
        EQ,
    )
    assert db.scalar(select(func.count()).select_from(UscdiagEvento)) == 1


# --- O estado (§16.4) ------------------------------------------------------------------


def test_estado_ok_gatilho_e_volta(client, db) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    assert _mandar(client, chave, _resumo()).status_code == 202
    vf = _vf(db)
    assert (vf.estado, vf.ultimo_valor, vf.ultimo_erro) == ("ok", 19, None)  # cpu máx 18,7
    assert _eq(db).estado == "no_ar"

    abriu = _resumo(
        amostras=0, m={}, eventos=[_evento(5, "gatilho.abriu", gatilho="cpu_alta", detalhe="cpu=92")]
    )
    assert _mandar(client, chave, abriu).status_code == 202
    vf = _vf(db)
    assert vf.estado == "falha" and "cpu_alta" in (vf.ultimo_erro or "")
    assert vf.ultimo_valor == 19  # a CPU vale também na falha
    eq = _eq(db)
    assert eq.estado == "degradado"
    tipos = [e.tipo for e in db.scalars(select(EventoDeEquipamento).order_by(EventoDeEquipamento.id)).all()]
    assert tipos == ["uscdiag.gatilho.abriu", "equipamento.degradou"]

    # Um evento velho (id menor) do mesmo gatilho, chegando depois, não reabre nada.
    fechou = _resumo(amostras=0, m={}, eventos=[_evento(6, "gatilho.fechou", gatilho="cpu_alta")])
    assert _mandar(client, chave, fechou).status_code == 202
    velho = _resumo(amostras=0, m={}, eventos=[_evento(4, "gatilho.abriu", gatilho="cpu_alta")])
    assert _mandar(client, chave, velho).status_code == 202
    vf = _vf(db)
    assert (vf.estado, vf.ultimo_erro) == ("ok", None)
    assert _eq(db).estado == "no_ar"
    ultimo = db.scalars(select(EventoDeEquipamento).order_by(EventoDeEquipamento.id.desc())).first()
    assert ultimo is not None and ultimo.tipo == "uscdiag.gatilho.abriu"  # o velho fica no histórico
    assert "equipamento.normalizou" in [e.tipo for e in db.scalars(select(EventoDeEquipamento)).all()]


def test_calado_5_min_e_falha_e_nunca_fora(client, db) -> None:
    _servidor(db, com_ping=False)
    chave = _enrolado(client, db)
    assert _mandar(client, chave, _resumo()).status_code == 202
    assert _eq(db).estado == "no_ar"
    db.query(UscdiagFonte).update({UscdiagFonte.ultimo_resumo_em: _agora() - timedelta(minutes=4)})
    db.commit()
    avaliar_uscdiag_agora(VF_US)  # entre 3 e 5 min: mantém
    assert _vf(db).estado == "ok"
    db.query(UscdiagFonte).update({UscdiagFonte.ultimo_resumo_em: _agora() - timedelta(minutes=6)})
    db.commit()
    avaliar_uscdiag_agora(VF_US)
    vf = _vf(db)
    assert (vf.estado, vf.ultimo_erro) == ("falha", "uscdiag_calado")
    assert _eq(db).estado == "degradado"  # nunca fora


async def test_o_job_avalia_o_calado_sem_ninguem_mandar(client, db) -> None:
    _servidor(db)
    _enrolado(client, db)
    db.query(UscdiagFonte).update({UscdiagFonte.enrolado_em: _agora() - timedelta(minutes=10)})
    db.query(VerificacaoDeEquipamento).filter(VerificacaoDeEquipamento.id == VF_PING).update(
        {VerificacaoDeEquipamento.ultima_em: _agora()}
    )
    db.commit()
    assert await run_monitor_equipamentos() == 1  # só a uscdiag venceu
    vf = _vf(db)
    assert (vf.estado, vf.ultimo_erro) == ("falha", "uscdiag_calado")
    assert db.scalar(select(func.count()).select_from(AmostraDeVerificacao)) == 1


def test_sem_enrolamento_a_verificacao_fica_desconhecida(db) -> None:
    _servidor(db, com_ping=False)
    avaliar_uscdiag_agora(VF_US)
    assert _vf(db).estado == "desconhecido"
    assert _eq(db).estado == "desconhecido"


def test_modulo_desligado_aceita_e_descarta(client, db) -> None:
    _servidor(db, aceitar=False)
    lista.reaplicar_pausas(db, _agora())
    db.commit()
    assert _vf(db).estado == "pausada"
    chave = _enrolado(client, db)
    ev = _evento(1, "gatilho.abriu", gatilho="cpu_alta")
    r = _mandar(client, chave, _resumo(eventos=[ev]))
    assert r.status_code == 202 and r.json()["pausada"] is True
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(UscdiagResumo)) == 0
    assert db.scalar(select(func.count()).select_from(EventoDeEquipamento)) == 0
    assert db.get(UscdiagFonte, FONTE).visto_em is not None


# --- Cadastro e manifesto --------------------------------------------------------------


def test_manifesto_declara_uscall_saude(db) -> None:
    corpo = manifesto.montar(db)
    [m] = [m for m in corpo["modulos"] if m["nome"] == "uscall.saude"]
    assert (m["versao"], m["homologado"], m["aceito"]) == (1, False, False)


def _servidor_para(verificacoes: list[dict], tipo: str = "servidor") -> dict:
    return {
        "id": None,
        "ref": "noc-app01",
        "tipo": tipo,
        "nome": "APP-01",
        "host": "172.21.210.10",
        "verificacoes": verificacoes,
    }


US = {"id": None, "ref": "noc-us", "tipo": "uscdiag", "parametros": {}, "intervaloS": 60}


async def test_definir_aceita_uscdiag_so_em_servidor_e_uma_so(db, monkeypatch) -> None:
    from middleware_monitor.domain.backup import snapshot

    class _Arquivo:
        name = "snapshot-noc.db"

    monkeypatch.setattr(snapshot, "create_snapshot", lambda **_k: _Arquivo())

    # Módulo desligado: recusado.
    pronta = await _processar(_definir([], [_servidor_para([US])], "d0"))
    assert pronta.corpo["ok"] is False and "uscall.saude" in json.dumps(pronta.corpo, ensure_ascii=False)

    modulos.definir(db, {"uscall.saude": True}, por="local:teste")
    db.commit()
    pronta = await _processar(_definir([], [_servidor_para([US], tipo="switch")], "d1"))
    assert pronta.corpo["ok"] is False and "servidor" in json.dumps(pronta.corpo, ensure_ascii=False)
    duas = [US, {**US, "ref": "noc-us2"}]
    pronta = await _processar(_definir([], [_servidor_para(duas)], "d2"))
    assert pronta.corpo["ok"] is False and "uma verificação uscdiag" in json.dumps(
        pronta.corpo, ensure_ascii=False
    )
    com_param = [{**US, "parametros": {"porta": 1}}]
    pronta = await _processar(_definir([], [_servidor_para(com_param)], "d3"))
    assert pronta.corpo["ok"] is False

    pronta = await _processar(_definir([], [_servidor_para([US])], "d4"))
    assert pronta.corpo["ok"] is True, pronta.corpo
    db.expire_all()
    [eq] = lista.vista(db)
    assert eq["verificacoes"][0]["tipo"] == "uscdiag" and eq["verificacoes"][0]["parametros"] == {}


# --- Lote, retrato e poda --------------------------------------------------------------


@respx.mock
async def test_lote_amostras_de_saude_por_cursor_e_fontes_so_quando_muda(client, db) -> None:
    _servidor(db)
    chave = _enrolado(client, db)
    ev = _evento(9, "gatilho.abriu", gatilho="cpu_alta", detalhe="cpu=92 por 30 s", captura="cap1")
    assert _mandar(client, chave, _resumo(eventos=[ev])).status_code == 202
    _enrolado_direto(db, AutoridadeDeTeste())
    rota = respx.post(URL).mock(return_value=httpx.Response(202, json={"recebido": True}))

    assert await run_noc_telemetria() == 1
    primeiro = _corpo(rota)
    [amostra] = primeiro["amostrasDeSaude"]
    assert set(amostra) == {"id", "verificacao", "minuto", "amostras", "m"}
    assert amostra["verificacao"] == VF_US and amostra["minuto"].endswith("Z")
    assert amostra["m"]["metrica_nova"] == {"qualquer": [1, 2]}
    [fonte] = primeiro["fontesUscdiag"]
    assert set(fonte) == {"fonte", "hostname", "versao", "verificacao", "enroladoEm", "vistoEm"}
    assert (fonte["fonte"], fonte["hostname"], fonte["versao"]) == (FONTE, "APP-01", "1.4.0")
    [do_uscdiag] = [e for e in primeiro["eventosDeEquipamento"] if e["tipo"] == "uscdiag.gatilho.abriu"]
    assert do_uscdiag["detalhe"] == "cpu=92 por 30 s"
    assert do_uscdiag["uscdiag"] == {k: v for k, v in ev.items()}
    db.expire_all()
    assert estado.carregar_cursores(db)["amostrasSaude"] == amostra["id"]

    # Nada novo: amostras vazias, fontes não vão (só o vistoEm mudaria).
    uscdiag.limpar_limites()
    assert await run_noc_telemetria() == 1
    segundo = _corpo(rota)
    assert segundo["amostrasDeSaude"] == [] and "fontesUscdiag" not in segundo

    db.query(UscdiagFonte).update({UscdiagFonte.visto_em: _agora()})
    db.commit()
    assert await run_noc_telemetria() == 1
    assert "fontesUscdiag" not in _corpo(rota)

    # Versão nova do uscdiag é mudança.
    assert _mandar(client, chave, _resumo(minuto=_minuto(1), versao="1.5.0")).status_code == 202
    assert await run_noc_telemetria() == 1
    terceiro = _corpo(rota)
    assert [f["versao"] for f in terceiro["fontesUscdiag"]] == ["1.5.0"]
    assert len(terceiro["amostrasDeSaude"]) == 1


def test_lote_limita_2000_amostras_de_saude(db) -> None:
    assert uscdiag.LIMITE_AMOSTRAS_DE_SAUDE == 2000
    agora = _agora()
    for i in range(5):
        db.add(
            UscdiagResumo(
                fonte=FONTE, verificacao_id=VF_US, minuto=agora - timedelta(minutes=i), amostras=12,
                m="{}", recebido_em=agora,
            )
        )  # fmt: skip
    db.commit()
    cur = telemetria.cursores(db)
    cur["amostrasSaude"] = 0
    lote, novos, _mais = telemetria.montar_lote(db, cur)
    assert len(lote["amostrasDeSaude"]) == 5
    lote2, _novos2, _ = telemetria.montar_lote(db, novos)
    assert lote2["amostrasDeSaude"] == []


def test_poda_48h_do_entregue_e_guarda_o_nao_entregue(db) -> None:
    agora = _agora()
    velho = agora - timedelta(hours=49)
    for i, quando in enumerate([velho, velho, agora]):
        db.add(
            UscdiagResumo(
                id=i + 1, fonte=FONTE, verificacao_id=VF_US, minuto=quando - timedelta(minutes=i),
                amostras=12, m="{}", recebido_em=quando,
            )
        )  # fmt: skip
    db.add(UscdiagEvento(fonte=FONTE, id_origem=1, evento_id=None, recebido_em=velho, bruto="{}"))
    db.commit()
    # Entregue até o 1: o 2, velho mas não entregue, fica.
    feito = uscdiag.podar(db, 1, retencao_sem_noc=timedelta(days=30), agora=agora)
    db.commit()
    assert feito["resumos"] == 1 and feito["eventos"] == 1
    assert sorted(db.scalars(select(UscdiagResumo.id)).all()) == [2, 3]


# --- Tela ------------------------------------------------------------------------------


def _login(client, db) -> str:
    user, senha = bootstrap_admin(db, username="admin", password="SenhaForte123")
    user.must_change_password = False
    db.commit()
    r = client.post("/api/auth/login", json={"username": "admin", "password": senha})
    assert r.status_code == 200
    return client.cookies.get("mm_csrf") or ""


def test_tela_gera_url_com_ip_porta_e_codigo(client, db) -> None:
    _servidor(db)
    csrf = _login(client, db)
    r = client.get(f"/api/equipamentos/{EQ}/uscdiag")
    assert r.status_code == 200, r.text
    corpo = r.json()
    assert corpo["fonte"] is None and corpo["codigoPendente"] is None and corpo["podeGerar"] is True
    assert corpo["porta"] == 8080 and corpo["verificacao"] == VF_US

    sem_csrf = client.post(f"/api/equipamentos/{EQ}/uscdiag/url", json={"ip": "172.21.210.2"})
    assert sem_csrf.status_code in (401, 403)
    r = client.post(
        f"/api/equipamentos/{EQ}/uscdiag/url", json={"ip": "172.21.210.2"}, headers={"X-CSRF-Token": csrf}
    )
    assert r.status_code == 200, r.text
    url = r.json()["url"]
    m = re.fullmatch(r"http://172\.21\.210\.2:8080/uscdiag/([0-9A-Z]{4}-[0-9A-Z]{4})", url)
    assert m, url
    assert client.get(f"/api/equipamentos/{EQ}/uscdiag").json()["codigoPendente"] is not None

    # A URL serve para enrolar.
    assert client.post(ENROLAR, json=_pedido(m.group(1))[0]).status_code == 201
    situacao = client.get(f"/api/equipamentos/{EQ}/uscdiag").json()
    assert situacao["fonte"]["hostname"] == "APP-01" and situacao["codigoPendente"] is None

    loop = client.post(
        f"/api/equipamentos/{EQ}/uscdiag/url", json={"ip": "127.0.0.1"}, headers={"X-CSRF-Token": csrf}
    )
    assert loop.status_code == 400


def test_tela_sem_verificacao_uscdiag_da_404(client, db) -> None:
    _login(client, db)
    assert client.get(f"/api/equipamentos/{EQ}/uscdiag").status_code == 404


def test_pagina_do_codigo_explica_onde_colar(client, db) -> None:
    r = client.get("/uscdiag/k7qm-4pxa")
    assert r.status_code == 200
    assert "MIDDLEWARE_URL" in r.text and "K7QM-4PXA" in r.text and "systemctl restart uscdiag" in r.text


def test_template_novo_entra_na_wheel() -> None:
    from tests.unit.test_package_data import _cobertos_pelo_package_data

    assert "web/templates/uscdiag_codigo.html" in _cobertos_pelo_package_data()


# --- A migration -----------------------------------------------------------------------


def test_migration_0020_cria_indice_em_toda_fk_e_sobe_desce_sobe(isolated_data_dir) -> None:
    """Índice em toda FK: a poda das 00:30 já travou o loop por FK sem índice (0018)."""
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from middleware_monitor.settings import get_settings

    raiz = Path(__file__).resolve().parents[2]
    cfg = Config(str(raiz / "alembic.ini"))
    cfg.set_main_option("script_location", str(raiz / "src/middleware_monitor/core/migrations"))
    command.upgrade(cfg, "0019_ambiente_criado_por")
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0019_ambiente_criado_por")
    command.upgrade(cfg, "head")

    insp = inspect(create_engine(get_settings().effective_db_url))
    for tabela in ("uscdiag_codigos", "uscdiag_fontes", "uscdiag_resumos", "uscdiag_eventos"):
        assert insp.has_table(tabela), tabela
        indexadas = {tuple(i["column_names"]) for i in insp.get_indexes(tabela)}
        pk = tuple(insp.get_pk_constraint(tabela)["constrained_columns"])
        for fk in insp.get_foreign_keys(tabela):
            colunas = tuple(fk["constrained_columns"])
            assert colunas in indexadas or colunas == pk[: len(colunas)], (tabela, colunas)
    assert {tuple(i["column_names"]) for i in insp.get_indexes("uscdiag_fontes")} >= {
        ("chave_hash",),
        ("verificacao_id",),
    }
