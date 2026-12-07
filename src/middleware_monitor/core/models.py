"""SQLAlchemy 2.0 models for the entire application.

Naming conventions:
* timestamps in UTC (``datetime.now(UTC)`` at write-site).
* ``payload`` columns are JSON-encoded text (SQLite has no native JSON type but
  understands JSON1 functions when needed).
* every mutable table has ``created_at`` and, when relevant, ``updated_at``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from middleware_monitor.core.db import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(16), default="admin", nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    failed_login_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Session(Base):
    __tablename__ = "sessions"

    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AppConfig(Base):
    __tablename__ = "app_config"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False, default="")
    is_secret: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id"), nullable=True)


class UscallServer(Base):
    """Servidor USCall configurado (multi-servidor desde a v2.7.0).

    ``token`` guarda o ciphertext SecretBox (mesma cifra da ``app_config``);
    nunca exponha o valor decriptado fora de jobs/integrações.
    """

    __tablename__ = "uscall_servers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nome: Mapped[str] = mapped_column(String(64), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    token: Mapped[str] = mapped_column(Text, nullable=False, default="")
    verify_ssl: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    devices: Mapped[list[Device]] = relationship(back_populates="uscall_server")


class Device(Base):
    __tablename__ = "devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    mac: Mapped[str | None] = mapped_column(String(32), nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    logical_status: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    # Estado de telefonia detalhado (v2.8.0), vindo do MQTT em tempo real:
    # disponivel | tocando | discando | ocupado | indisponivel | desconhecido.
    # Vive separado de `logical_status` porque este último responde uma pergunta
    # diferente — "o ramal está registrado no PBX?" — e é ele que decide se a
    # configuração do telefone precisa ser reaplicada. Um ramal em conversa está
    # registrado; misturar as duas coisas reaplicaria config no meio da ligação.
    telephony_status: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    telephony_status_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # A outra ponta da chamada em curso (vazio quando o ramal está livre).
    telephony_numero: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Quem escreveu o último estado lógico: "mqtt" (instantâneo) ou "uscall"
    # (ciclo de coleta REST). A tela mostra a origem para não deixar dúvida
    # sobre a idade do dado.
    status_source: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    network_status: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    network_status_prev: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_ping_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Origem da coleta (multi-USCall). Ramais não se repetem entre servidores,
    # então `name` continua único global; o campo serve para observabilidade e
    # para a verificação de registro SIP consultar o servidor certo.
    uscall_server_id: Mapped[int | None] = mapped_column(
        ForeignKey("uscall_servers.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    pings: Mapped[list[DevicePing]] = relationship(back_populates="device", cascade="all, delete-orphan")
    extension_lines: Mapped[list[ExtensionLine]] = relationship(back_populates="device")
    uscall_server: Mapped[UscallServer | None] = relationship(back_populates="devices")


class DevicePing(Base):
    __tablename__ = "device_pings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    device_id: Mapped[int] = mapped_column(ForeignKey("devices.id", ondelete="CASCADE"), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    online: Mapped[bool] = mapped_column(Boolean, nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)

    device: Mapped[Device] = relationship(back_populates="pings")

    __table_args__ = (Index("ix_device_pings_device_ts", "device_id", "timestamp"),)


class Collection(Base):
    __tablename__ = "collections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    collected_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class SystemLog(Base):
    __tablename__ = "system_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    level: Mapped[str] = mapped_column(String(8), nullable=False)
    module: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[str | None] = mapped_column(Text, nullable=True)


class UpdateHistory(Base):
    __tablename__ = "update_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    from_version: Mapped[str] = mapped_column(String(32), nullable=False)
    to_version: Mapped[str] = mapped_column(String(32), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # success | failed | rolled_back
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class LoginAttempt(Base):
    __tablename__ = "login_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ip: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    success: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class ExtensionEnvironment(Base):
    """Ambiente do Configurador de Ramais.

    `config_padrao` é JSON serializado (Text) com defaults compartilhados pelas
    linhas do ambiente: sip_server, web_user/password, ntp, timezone, keylock_*,
    validar_conectividade, function_keys, etc.
    """

    __tablename__ = "extension_environments"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    nome: Mapped[str] = mapped_column(String(128), nullable=False)
    modelo_telefone: Mapped[str] = mapped_column(String(64), nullable=False)
    config_padrao: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    # JSON: os serviços ligados no ambiente (telefone, dvr, camera). Sem
    # "telefone", ``modelo_telefone`` fica "" e nada de ramal aparece.
    servicos: Mapped[str] = mapped_column(Text, nullable=False, default='["telefone"]')
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Quem criou e por onde (2.19.0, migration 0019). NULL = desconhecido: ambiente
    # de antes da 2.19.0 ou restaurado de backup. ``criado_via``: ``local`` (tela
    # daqui), ``tunel`` (tela daqui aberta pelo túnel do NOC), ``noc`` (tarefa do
    # NOC), ``dispositivos`` (criado a partir da tela de dispositivos).
    criado_por: Mapped[str | None] = mapped_column(String(254), nullable=True)
    criado_via: Mapped[str | None] = mapped_column(String(16), nullable=True)

    lines: Mapped[list[ExtensionLine]] = relationship(
        back_populates="environment", cascade="all, delete-orphan",
    )
    runs: Mapped[list[ExtensionApplyRun]] = relationship(
        back_populates="environment", cascade="all, delete-orphan",
    )


class ExtensionLine(Base):
    """Linha (telefone) dentro de um Ambiente."""

    __tablename__ = "extension_lines"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # uuid hex
    environment_id: Mapped[str] = mapped_column(
        ForeignKey("extension_environments.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    ip: Mapped[str] = mapped_column(String(45), nullable=False, default="")
    numero_ramal: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    user_auth: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Ciphertext `SecretBox` com o prefixo `enc:v1:` (v2.14.0) — Text porque a
    # senha cifrada é ~3x a original e não cabe mais num campo de tamanho fixo.
    # Leia por `repository.senha_sip_de`, nunca direto: pode ser texto claro
    # legado, numa instalação sem `APP_SECRET_KEY` utilizável.
    senha_sip: Mapped[str] = mapped_column(Text, nullable=False, default="")
    servidor_sip: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    numero_abreviado: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    nome_visivel: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # Posição da linha na planilha (ordem canônica de exibição/aplicação).
    posicao: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0",
    )
    ultimo_hash_aplicado: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ultimo_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    ultima_aplicacao: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ultimo_erro: Mapped[str | None] = mapped_column(Text, nullable=True)
    ultimo_modelo: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ultimo_mac: Mapped[str | None] = mapped_column(String(32), nullable=True)
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    environment: Mapped[ExtensionEnvironment] = relationship(back_populates="lines")
    device: Mapped[Device | None] = relationship(back_populates="extension_lines")
    reapply_events: Mapped[list[LineReapplyEvent]] = relationship(
        back_populates="line", cascade="all, delete-orphan",
    )


class ExtensionApplyRun(Base):
    """Histórico de execuções de aplicação em massa (Relatórios)."""

    __tablename__ = "extension_apply_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    environment_id: Mapped[str] = mapped_column(
        ForeignKey("extension_environments.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ok: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    falha: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    forcado: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    operador: Mapped[str | None] = mapped_column(String(64), nullable=True)

    environment: Mapped[ExtensionEnvironment] = relationship(back_populates="runs")
    run_lines: Mapped[list[ExtensionApplyRunLine]] = relationship(
        back_populates="run", cascade="all, delete-orphan",
    )


class ExtensionApplyRunLine(Base):
    """Snapshot por linha impactada numa execução (Relatório).

    Diferente das linhas vivas do ambiente, este é o registro **imutável** do
    que aconteceu naquele run: status antes de aplicar, resultado depois, e os
    dados da linha no momento (sobrevivem a edição/remoção da linha). Só as
    linhas que entraram no run (`pick_lines_to_apply`) viram registro aqui.
    """

    __tablename__ = "extension_apply_run_lines"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(
        ForeignKey("extension_apply_runs.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    numero_ramal: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    ip: Mapped[str] = mapped_column(String(45), nullable=False, default="")
    nome_visivel: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    # status_antes: pending | applied | outdated | error (derivado no disparo)
    status_antes: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    # status_depois: running | ok | erro
    status_depois: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    erro: Mapped[str | None] = mapped_column(Text, nullable=True)
    modelo: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # registro SIP pós-aplicação (verificado via USCall): registered|unregistered|skipped
    registro_sip: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    run: Mapped[ExtensionApplyRun] = relationship(back_populates="run_lines")


class LineReapplyEvent(Base):
    """Histórico de reapplies automáticos (watcher de recovery) por linha.

    Separado de `extension_apply_runs` porque cada evento aqui é por linha
    individual, com motivo (`recovery` | `manual_device_page`) e referência
    opcional ao run gerado.
    """

    __tablename__ = "line_reapply_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    line_id: Mapped[str] = mapped_column(
        ForeignKey("extension_lines.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    device_id: Mapped[int | None] = mapped_column(
        ForeignKey("devices.id", ondelete="SET NULL"),
        nullable=True, index=True,
    )
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ok | erro | skipped
    reason: Mapped[str] = mapped_column(String(32), nullable=False)  # recovery | manual_device_page
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    run_id: Mapped[int | None] = mapped_column(
        ForeignKey("extension_apply_runs.id", ondelete="SET NULL"),
        nullable=True,
    )

    line: Mapped[ExtensionLine] = relationship(back_populates="reapply_events")


class DeviceActionEvent(Base):
    """Auditoria de ações remotas nos telefones (v2.7.0).

    Registro flat (não acoplado ao padrão de run de aplicação): cada execução de
    ação (``normalize``, ``set_ip``...) num telefone gera uma linha, com quem
    disparou, o resultado e o erro.
    """

    __tablename__ = "device_action_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    environment_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    line_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    device_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ip: Mapped[str] = mapped_column(String(45), nullable=False, default="")
    vendor: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    params_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # ok | erro
    erro: Mapped[str | None] = mapped_column(Text, nullable=True)
    operador: Mapped[str | None] = mapped_column(String(64), nullable=True)


class MqttBroker(Base):
    """Broker MQTT/EMQX assinado pelo coletor de mensagens.

    Segue o padrão de ``uscall_servers``: a senha guarda o ciphertext da
    ``SecretBox`` (mesma cifra da ``app_config``) e nunca sai em texto claro
    para a API/UI. ``address_input`` preserva o que o operador digitou — o
    host/porta/transporte ao lado são o resultado da descoberta automática.
    """

    __tablename__ = "mqtt_brokers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nome: Mapped[str] = mapped_column(String(64), nullable=False)
    address_input: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    transport: Mapped[str] = mapped_column(String(16), nullable=False, default="tcp")  # tcp | websockets
    tls: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    ws_path: Mapped[str | None] = mapped_column(String(128), nullable=True)
    username: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    password: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tls_verify: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Impressão digital SHA-256 do certificado aceito pelo operador. Quando
    # preenchida, substitui a validação por CA: aceita aquele certificado e
    # nenhum outro (melhor que o "tls_insecure" genérico).
    tls_fingerprint: Mapped[str | None] = mapped_column(String(95), nullable=True)
    topics: Mapped[str] = mapped_column(Text, nullable=False, default="[]")  # JSON: filtros MQTT
    qos: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    clean_session: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    client_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    max_payload_kb: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class MqttMessage(Base):
    """Mensagem recebida do broker, gravada como veio — é o comprovante.

    ``payload`` é o corpo verbatim (base64 quando binário, ``b64=True``). Os
    campos derivados (``ramal``, ``event_at``) existem só para a busca; a prova
    é o par ``received_at`` + ``topic`` + ``payload``.
    """

    __tablename__ = "mqtt_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    broker_id: Mapped[int | None] = mapped_column(
        ForeignKey("mqtt_brokers.id", ondelete="SET NULL"), nullable=True, index=True,
    )
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    topic: Mapped[str] = mapped_column(String(512), nullable=False)
    ramal: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[str] = mapped_column(Text, nullable=False, default="")
    payload_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    qos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    retained: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    b64: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    truncated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    event_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Evidência fixada pelo operador: imune à retenção.
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        Index("ix_mqtt_messages_topic_ts", "topic", "received_at"),
        Index("ix_mqtt_messages_ramal_ts", "ramal", "received_at"),
        Index("ix_mqtt_messages_pinned", "pinned"),
    )


class MqttConnectionEvent(Base):
    """Histórico de conexão do coletor — a prova de cobertura.

    Sem ele, a ausência de uma mensagem no período não prova nada: pode ter
    sido o coletor que estava fora do ar.
    """

    __tablename__ = "mqtt_connection_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    broker_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    # startup | connected | subscribed | disconnected | error | stopped
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_id: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    endpoint: Mapped[str] = mapped_column(String(255), nullable=False, default="")


class ExtensionStatusEvent(Base):
    """Transição de estado de um ramal, normalizada a partir do MQTT.

    Só **transições** entram aqui: repetição do mesmo estado não acrescenta
    informação. A mensagem crua continua inteira no ledger — ``message_id``
    aponta para ela, que é o comprovante. Quanto o filtro corta depende do
    publicador: o do cliente já fala só na mudança (~99% viram linha), mas a
    reentrega da sessão durável e um publicador que varra periodicamente
    repetiriam estado — é para esses que o filtro existe.

    ``call_started_at`` é o campo ``duracao`` do payload (horário de início da
    chamada em curso, não uma duração); é o que permite reconstruir a chamada
    quando o ``uniqueid`` não vem.
    """

    __tablename__ = "extension_status_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ramal: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # canônico
    status_raw: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    numero: Mapped[str | None] = mapped_column(String(64), nullable=True)
    uniqueid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    event_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    call_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Indexada (0018): com ``foreign_keys=ON``, apagar uma mensagem MQTT faz o SQLite procurar quem aponta
    # para ela. Sem o índice, cada mensagem apagada varria a tabela inteira — a poda das 00:30 travava o
    # processo por horas.
    message_id: Mapped[int | None] = mapped_column(
        ForeignKey("mqtt_messages.id", ondelete="SET NULL"), nullable=True, index=True,
    )

    __table_args__ = (
        Index("ix_extension_status_events_ramal_ts", "ramal", "received_at"),
    )


class ExtensionCall(Base):
    """Chamada reconstruída a partir das transições de estado do ramal.

    **Uma linha por perna da chamada**, não por conversa: numa ligação interna o
    PBX publica os dois ramais, e cada um vira uma linha. ``uniqueid`` amarra as
    pernas quando o publicador o envia — e ele NÃO é único por par: um grupo de
    captura toca vários ramais com o mesmo id (medido: até 5 pernas).

    Como o trecho é delimitado (medido em produção, 2026-08-21): uma perna é uma
    sequência ininterrupta de ``tocando``/``discando``/``ocupado`` do mesmo
    ramal, fechada por ``disponivel``/``indisponivel``. **Não** se usa o campo
    ``duracao`` do payload como chave: ele varia em 98% das chamadas (1161 de
    1183), porque marca o início do *estado atual* e não o da chamada — ele
    serve para medir toque e conversa, não para identificar.
    """

    __tablename__ = "extension_calls"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ramal: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # entrante | sainte | desconhecida
    direcao: Mapped[str] = mapped_column(String(16), nullable=False, default="desconhecida")
    numero: Mapped[str | None] = mapped_column(String(64), nullable=True)
    uniqueid: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ring_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    talk_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # atendida | perdida | nao_atendida | indeterminada | em_curso
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="em_curso")
    # Último evento consumido: torna a reconstrução retomável e idempotente.
    last_event_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("ix_extension_calls_ramal_started", "ramal", "started_at"),
        Index("ix_extension_calls_outcome", "outcome"),
    )


class ExtensionDailyStat(Base):
    """Resumo por ramal e por dia — sobrevive à poda das transições.

    As transições têm retenção curta (7 dias por padrão); este resumo fica por um
    ano, então é dele que sai qualquer comparação histórica.
    """

    __tablename__ = "extension_daily_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dia: Mapped[str] = mapped_column(String(10), nullable=False, index=True)  # AAAA-MM-DD
    ramal: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    chamadas: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    atendidas: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    perdidas: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    entrantes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    saintes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    talk_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ring_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (Index("ix_extension_daily_stats_dia_ramal", "dia", "ramal", unique=True),)


class NocTarefa(Base):
    """Tarefa recebida do NOC — a idempotência do lado do agente.

    O NOC pode entregar a mesma tarefa de novo (lease que venceu com a resposta
    no ar). Leitura repetida devolve o resultado gravado; escrita que já começou
    **nunca** executa de novo: ``send_config`` reinicia o aparelho.
    ``entregue_em`` nulo com ``concluida_em`` preenchido é o outbox: o resultado
    existe e o NOC ainda não confirmou.
    """

    __tablename__ = "noc_tarefas"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tipo: Mapped[str] = mapped_column(String(64), nullable=False)
    raio: Mapped[str] = mapped_column(String(32), nullable=False)
    idempotencia: Mapped[str] = mapped_column(String(64), nullable=False)
    pedido: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    pedida_por: Mapped[str | None] = mapped_column(String(128), nullable=True)
    recebida_em: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    iniciada_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    concluida_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    nao_suportado: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    resultado: Mapped[str | None] = mapped_column(Text, nullable=True)
    bruto: Mapped[str | None] = mapped_column(Text, nullable=True)
    erro: Mapped[str | None] = mapped_column(Text, nullable=True)
    entregue_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    tentativas_de_entrega: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (Index("ix_noc_tarefas_entregue", "concluida_em", "entregue_em"),)


# --- Expansão do NOC, Plano 0: equipamentos e disponibilidade (AGENTE-NOC 18 a 21) ----------
#
# Tabelas só novas: ``Device`` continua sendo o ramal. Os ids são emitidos AQUI
# (``eq_<16 hex>``, ``vf_<12 hex>``) e não mudam; ``ref`` é o id do NOC, texto.
# A lista chega do NOC pelo verbo ``definir_equipamentos`` e fica guardada, para
# a monitoria continuar com o NOC fora do ar.


class Equipamento(Base):
    __tablename__ = "equipamentos"

    id: Mapped[str] = mapped_column(String(24), primary_key=True)
    ref: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    tipo: Mapped[str] = mapped_column(String(32), nullable=False)
    nome: Mapped[str] = mapped_column(String(128), nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    mac: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fabricante: Mapped[str | None] = mapped_column(String(64), nullable=True)
    modelo: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Sem chave estrangeira de propósito: a lista inteira é trocada numa
    # transação só, e o pai pode nascer no mesmo pedido que o filho.
    pai_id: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # O ambiente do equipamento. Sem FK pelo mesmo motivo do pai (e do SQLite:
    # ver a migration 0017); apagar o ambiente zera o campo na aplicação.
    ambiente_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Gravador: quantos canais tem. Câmera: o canal do gravador-pai em que entra.
    canais: Mapped[int | None] = mapped_column(Integer, nullable=True)
    canal: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tentativas_para_cair: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    # no_ar | degradado | fora | desconhecido
    estado: Mapped[str] = mapped_column(String(16), nullable=False, default="desconhecido")
    estado_desde: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    verificacoes: Mapped[list[VerificacaoDeEquipamento]] = relationship(
        back_populates="equipamento",
        cascade="all, delete-orphan",
        order_by="VerificacaoDeEquipamento.posicao",
    )
    credenciais: Mapped[list[CredencialDeEquipamento]] = relationship(
        cascade="all, delete-orphan",
        order_by="CredencialDeEquipamento.tipo",
    )


class VerificacaoDeEquipamento(Base):
    __tablename__ = "equipamento_verificacoes"

    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    equipamento_id: Mapped[str] = mapped_column(
        ForeignKey("equipamentos.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ref: Mapped[str] = mapped_column(String(64), nullable=False)
    posicao: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # icmp | tcp | http | cftv
    tipo: Mapped[str] = mapped_column(String(8), nullable=False)
    # JSON, já normalizado (com os padrões preenchidos).
    parametros: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    intervalo_s: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    # ok | falha | desconhecido | pausada (módulo não aceito — CONTRATO §13.8)
    estado: Mapped[str] = mapped_column(String(16), nullable=False, default="desconhecido")
    estado_desde: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    falhas_seguidas: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ultimo_valor: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ultima_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ultimo_erro: Mapped[str | None] = mapped_column(Text, nullable=True)

    equipamento: Mapped[Equipamento] = relationship(back_populates="verificacoes")


class AmostraDeVerificacao(Base):
    """Uma execução de verificação. Anda para o NOC por cursor (o ``id``).

    Sem chave estrangeira: amostra de verificação removida ainda não entregue
    continua indo — o NOC decide o que fazer com ela.
    """

    __tablename__ = "equipamento_amostras"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    verificacao_id: Mapped[str] = mapped_column(String(16), nullable=False)
    em: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    valor: Mapped[int | None] = mapped_column(Integer, nullable=True)


class EventoDeEquipamento(Base):
    """Transição de estado do equipamento (caiu, voltou, degradou, normalizou)."""

    __tablename__ = "equipamento_eventos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    equipamento_id: Mapped[str] = mapped_column(String(24), nullable=False)
    verificacao_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tipo: Mapped[str] = mapped_column(String(32), nullable=False)
    de: Mapped[str] = mapped_column(String(16), nullable=False)
    para: Mapped[str] = mapped_column(String(16), nullable=False)
    em: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    detalhe: Mapped[str | None] = mapped_column(Text, nullable=True)


# --- Expansão do NOC, Plano 1: CFTV (AGENTE-NOC itens 23 e 26, CONTRATO §13.9) -------------


class CredencialDeEquipamento(Base):
    """Credencial de monitoria de um equipamento, já resolvida pelo NOC.

    ``segredo`` é **sempre** cifrado com a ``SecretBox`` (prefixo ``enc:v1:``) e
    nunca sai daqui: o retrato leva só ``impressao`` (os 12 primeiros hex do
    sha256 do segredo), que é por onde o NOC sabe que a credencial chegou.
    """

    __tablename__ = "equipamento_credenciais"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    equipamento_id: Mapped[str] = mapped_column(
        ForeignKey("equipamentos.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # HTTP | API | ONVIF | SNMP_V2C | SNMP_V3 | SSH | WINRM | REDFISH (ADR 0037 do NOC)
    tipo: Mapped[str] = mapped_column(String(16), nullable=False)
    usuario: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    segredo: Mapped[str] = mapped_column(Text, nullable=False)
    impressao: Mapped[str] = mapped_column(String(12), nullable=False)


class LeituraDeCftv(Base):
    """A última leitura de CFTV de um equipamento (canais, discos, hora) — o
    ``cftv`` do retrato, guardado para os eventos saírem por diferença."""

    __tablename__ = "equipamento_cftv"

    equipamento_id: Mapped[str] = mapped_column(
        ForeignKey("equipamentos.id", ondelete="CASCADE"), primary_key=True
    )
    verificacao_id: Mapped[str] = mapped_column(String(16), nullable=False)
    # JSON na forma do retrato (CONTRATO §13.9).
    leitura: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    lido_em: Mapped[datetime] = mapped_column(DateTime, nullable=False)


# --- Saúde do USCall pelo uscdiag (AGENTE-NOC item 29, ADR 0012, CONTRATO §16) -------------


class UscdiagCodigo(Base):
    """Código curto de enrolamento (Crockford, 8 caracteres): um uso, 7 dias.

    Só o **hash** do código fica guardado; a URL com o código aparece uma vez na
    tela de quem gerou. Gerar outro para a mesma verificação apaga o anterior.
    """

    __tablename__ = "uscdiag_codigos"
    __table_args__ = (Index("ux_uscdiag_codigos_codigo_hash", "codigo_hash", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    codigo_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # FK com índice: a poda e o CASCADE da verificação apagam por aqui (ver 0018).
    verificacao_id: Mapped[str] = mapped_column(
        ForeignKey("equipamento_verificacoes.id", ondelete="CASCADE"), nullable=False, index=True
    )
    criado_em: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    vence_em: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    usado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # A fonte que usou o código e o hash da chave dela: repetir o mesmo enrolamento
    # (a resposta 201 se perdeu) devolve 201 de novo, em vez de 404 para sempre.
    usado_por: Mapped[str | None] = mapped_column(String(24), nullable=True)
    usado_chave_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)


class UscdiagFonte(Base):
    """Um uscdiag enrolado: a fonte (``ud_<16 hex>``) e o **hash** da chave dela.

    Uma fonte por verificação: enrolar de novo a mesma verificação substitui a
    fonte, e a antiga passa a receber 401.
    """

    __tablename__ = "uscdiag_fontes"
    # O índice único da verificação serve também à FK (poda e CASCADE).
    __table_args__ = (
        Index("ux_uscdiag_fontes_chave_hash", "chave_hash", unique=True),
        Index("ux_uscdiag_fontes_verificacao_id", "verificacao_id", unique=True),
    )

    fonte: Mapped[str] = mapped_column(String(24), primary_key=True)
    chave_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    hostname: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    versao: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    verificacao_id: Mapped[str] = mapped_column(
        ForeignKey("equipamento_verificacoes.id", ondelete="CASCADE"), nullable=False
    )
    enrolado_em: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    # Qualquer POST aceito (resumo do minuto ou só evento).
    visto_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Só o resumo do minuto (amostras >= 1): é por ele que "calado" é medido.
    ultimo_resumo_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # JSON ``{gatilho: {aberto, id, detalhe}}`` — o último evento de cada gatilho.
    gatilhos: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


class UscdiagResumo(Base):
    """O resumo de um minuto (``m`` como veio). O ``id`` é o cursor de ``amostrasDeSaude``.

    Sem FK, como ``equipamento_amostras``: resumo de verificação removida, ainda
    não entregue, continua indo — o NOC decide.
    """

    __tablename__ = "uscdiag_resumos"
    __table_args__ = (Index("ux_uscdiag_resumos_fonte_minuto", "fonte", "minuto", unique=True),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    fonte: Mapped[str] = mapped_column(String(24), nullable=False)
    verificacao_id: Mapped[str] = mapped_column(String(16), nullable=False)
    minuto: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    amostras: Mapped[int] = mapped_column(Integer, nullable=False)
    m: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    recebido_em: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)


class UscdiagEvento(Base):
    """Idempotência dos eventos do uscdiag: ``(fonte, id)`` visto uma vez só. O
    evento em si vai para ``equipamento_eventos`` (``evento_id``)."""

    __tablename__ = "uscdiag_eventos"

    fonte: Mapped[str] = mapped_column(String(24), primary_key=True)
    id_origem: Mapped[int] = mapped_column(Integer, primary_key=True)
    evento_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    recebido_em: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    # O evento como veio (JSON), repassado no lote ao lado do evento de equipamento.
    bruto: Mapped[str] = mapped_column(Text, nullable=False, default="{}")


__all__: list[str] = [
    "AmostraDeVerificacao",
    "AppConfig",
    "Collection",
    "CredencialDeEquipamento",
    "Device",
    "DeviceActionEvent",
    "DevicePing",
    "Equipamento",
    "EventoDeEquipamento",
    "ExtensionApplyRun",
    "ExtensionApplyRunLine",
    "ExtensionCall",
    "ExtensionDailyStat",
    "ExtensionEnvironment",
    "ExtensionLine",
    "ExtensionStatusEvent",
    "LeituraDeCftv",
    "LineReapplyEvent",
    "LoginAttempt",
    "MqttBroker",
    "MqttConnectionEvent",
    "MqttMessage",
    "NocTarefa",
    "Session",
    "SystemLog",
    "UpdateHistory",
    "UscdiagCodigo",
    "UscdiagEvento",
    "UscdiagFonte",
    "UscdiagResumo",
    "User",
    "VerificacaoDeEquipamento",
]
