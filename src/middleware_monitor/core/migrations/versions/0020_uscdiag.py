"""saúde do USCall pelo uscdiag — AGENTE-NOC item 29, ADR 0012 (CONTRATO §16 do NOC)

Quatro tabelas novas, nada do que existe muda:

- ``uscdiag_codigos`` — o código curto de enrolamento (só o hash), um uso, 7 dias;
- ``uscdiag_fontes``  — o uscdiag enrolado em cada verificação ``uscdiag`` (só o hash
  da chave), com a hora do último contato e os gatilhos abertos;
- ``uscdiag_resumos`` — o resumo de cada minuto; o ``id`` é o cursor de
  ``amostrasDeSaude`` no lote;
- ``uscdiag_eventos`` — a idempotência dos eventos ``(fonte, id)``; o evento em si vai
  para ``equipamento_eventos``.

**Índice em toda FK** (a lição da 0018: FK sem índice fez a poda das 00:30 varrer a
tabela inteira a cada linha apagada e travar o loop). ``uscdiag_fontes.verificacao_id``
é único, e o índice único serve à FK.

Repetível, como a 0015/0016: cada tabela e índice só é criado se ainda não existe.

Revision ID: 0020_uscdiag
Revises: 0019_ambiente_criado_por
Create Date: 2026-12-07 12:00:00
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0020_uscdiag"
down_revision: str | None = "0019_ambiente_criado_por"
branch_labels: str | None = None
depends_on: str | None = None

_FK_VERIFICACAO = "equipamento_verificacoes.id"


def _tem_tabela(nome: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(nome)


def _tem_indice(tabela: str, indice: str) -> bool:
    return any(i["name"] == indice for i in sa.inspect(op.get_bind()).get_indexes(tabela))


def _indice(nome: str, tabela: str, colunas: list[str], *, unico: bool = False) -> None:
    if not _tem_indice(tabela, nome):
        op.create_index(nome, tabela, colunas, unique=unico)


def upgrade() -> None:
    if not _tem_tabela("uscdiag_codigos"):
        op.create_table(
            "uscdiag_codigos",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("codigo_hash", sa.String(64), nullable=False),
            sa.Column(
                "verificacao_id",
                sa.String(16),
                sa.ForeignKey(_FK_VERIFICACAO, ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("criado_em", sa.DateTime(), nullable=False),
            sa.Column("vence_em", sa.DateTime(), nullable=False),
            sa.Column("usado_em", sa.DateTime(), nullable=True),
            sa.Column("usado_por", sa.String(24), nullable=True),
            sa.Column("usado_chave_hash", sa.String(64), nullable=True),
        )
    _indice("ux_uscdiag_codigos_codigo_hash", "uscdiag_codigos", ["codigo_hash"], unico=True)
    _indice("ix_uscdiag_codigos_verificacao_id", "uscdiag_codigos", ["verificacao_id"])

    if not _tem_tabela("uscdiag_fontes"):
        op.create_table(
            "uscdiag_fontes",
            sa.Column("fonte", sa.String(24), primary_key=True),
            sa.Column("chave_hash", sa.String(64), nullable=False),
            sa.Column("hostname", sa.String(128), nullable=False, server_default=""),
            sa.Column("versao", sa.String(32), nullable=False, server_default=""),
            sa.Column(
                "verificacao_id",
                sa.String(16),
                sa.ForeignKey(_FK_VERIFICACAO, ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("enrolado_em", sa.DateTime(), nullable=False),
            sa.Column("visto_em", sa.DateTime(), nullable=True),
            sa.Column("ultimo_resumo_em", sa.DateTime(), nullable=True),
            sa.Column("gatilhos", sa.Text(), nullable=False, server_default="{}"),
        )
    _indice("ux_uscdiag_fontes_chave_hash", "uscdiag_fontes", ["chave_hash"], unico=True)
    _indice("ux_uscdiag_fontes_verificacao_id", "uscdiag_fontes", ["verificacao_id"], unico=True)

    if not _tem_tabela("uscdiag_resumos"):
        op.create_table(
            "uscdiag_resumos",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("fonte", sa.String(24), nullable=False),
            sa.Column("verificacao_id", sa.String(16), nullable=False),
            sa.Column("minuto", sa.DateTime(), nullable=False),
            sa.Column("amostras", sa.Integer(), nullable=False),
            sa.Column("m", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("recebido_em", sa.DateTime(), nullable=False),
        )
    _indice("ux_uscdiag_resumos_fonte_minuto", "uscdiag_resumos", ["fonte", "minuto"], unico=True)
    _indice("ix_uscdiag_resumos_recebido_em", "uscdiag_resumos", ["recebido_em"])

    if not _tem_tabela("uscdiag_eventos"):
        op.create_table(
            "uscdiag_eventos",
            sa.Column("fonte", sa.String(24), primary_key=True),
            sa.Column("id_origem", sa.Integer(), primary_key=True),
            sa.Column("evento_id", sa.Integer(), nullable=True),
            sa.Column("recebido_em", sa.DateTime(), nullable=False),
            sa.Column("bruto", sa.Text(), nullable=False, server_default="{}"),
        )
    _indice("ix_uscdiag_eventos_evento_id", "uscdiag_eventos", ["evento_id"])
    _indice("ix_uscdiag_eventos_recebido_em", "uscdiag_eventos", ["recebido_em"])


def downgrade() -> None:
    for tabela in ("uscdiag_eventos", "uscdiag_resumos", "uscdiag_fontes", "uscdiag_codigos"):
        if _tem_tabela(tabela):
            op.drop_table(tabela)
