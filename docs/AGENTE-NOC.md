# O middleware como agente do NOC WorkConnect

**Data:** 2026-08-31 · **Versão de referência:** v2.11.0 · **Atualizado:** 2026-09-15 (Fases 0 e 1 feitas, v2.13.0)
**Documento irmão:** `C:\Projetos\noc-workconnect\docs\CONTRATO-DO-AGENTE.md`

Este documento descreve o que **este** repositório precisa ganhar para participar do
programa NOC WorkConnect. Ele é a fonte da verdade sobre o lado do agente — o
repositório do NOC **aponta** para cá e não duplica nada.

---

## O que muda

Até a v2.13.0 o middleware fazia uma coisa em direção à internet: **empurrava** webhooks
(`extensions`, `devices`, `results`) para um endereço configurado. O módulo saiu na
**v2.14.0** (o dono: "não será mais utilizado") e hoje a única saída é a telemetria para
o NOC. Não existe nenhum caminho pelo qual alguém de fora peça qualquer coisa a ele.

Ele passa a ser um **agente ativo**, no modelo do Zabbix: além de empurrar
telemetria, ele **busca trabalho** numa fila do NOC, executa e devolve o resultado.

**O que não muda, em nenhuma fase:**

- **Nada entra.** A interface web continua ouvindo só na LAN. Nenhum *port forward*,
  nenhuma porta nova, nenhuma VPN permanente. Toda conexão continua saindo daqui.
- **As credenciais dos aparelhos não saem.** A tarefa que chega do NOC nomeia o alvo;
  quem sabe a senha é este processo. O que impede a saída é a **lista de permissão campo
  a campo** da telemetria (`domain/noc/telemetria.py`): o bloco `perfis` enumera o que
  vai, e `senha_sip`, `user_auth` e o `config_padrao` inteiro não estão lá.
- **E agora também não ficam em claro em repouso** (v2.14.0). Até a v2.13.0 este
  documento afirmava que elas ficavam "cifradas (Fernet) no SQLite local" — **e não
  ficavam**: `extension_lines.senha_sip` e as quatro senhas do `config_padrao`
  (`web_password`, `nova_web_password`, `menu_password`, `keylock_password`) estavam em
  texto claro, e a senha SIP ainda era enviada ao navegador a cada abertura da tela do
  ambiente. Passaram para a mesma `SecretBox` do token do USCall, com o prefixo
  `enc:v1:` marcando o ciphertext; a cifra vive na fronteira do banco
  (`domain/extension_configurator/repository.py`) e nenhum vendor precisou mudar.
  Instalação sem `APP_SECRET_KEY` utilizável continua gravando em claro, de propósito —
  a atualização que protege não pode ser a que derruba —, e passa a **dizer isso** em
  `GET /api/system/version` (`segredos_em_claro`).
- **O middleware continua funcionando sozinho.** NOC fora do ar não pode parar
  coleta, ping, nem o Configurador de Ramais. O agente é uma capacidade a mais, não
  uma dependência.

---

## As dez pendências

Cada uma diz **qual módulo existente se estende**. Não há módulo novo onde já existe
um — o valor do middleware está justamente no que ele já sabe fazer.

### 1 — `client_code` é texto livre digitado

`src/middleware_monitor/domain/config/schemas.py:54` · **Fase 0** · ✅ **feito (v2.13.0)**

O campo é digitado na tela de configuração. Dois clientes podem digitar o mesmo, e
qualquer um pode digitar o do vizinho. Não identifica ninguém e não se revoga.

**Vira:** tela de enrolamento — o operador cola um **código de uso único** gerado no
NOC, e o middleware o troca por `agente_id` emitido pelo servidor mais um segredo,
guardado como os outros segredos já são. O `client_code` pode sobreviver como rótulo
humano; não como identidade.

**Como ficou (2026-09-15):** tela `/system/noc` (`web/templates/system_noc.html`) →
`api/noc.py` → `domain/noc/cliente.py`. O navegador não fala com o NOC: quem troca o
código pela credencial é o servidor do middleware (a CSP é `connect-src 'self'`). A
credencial `ag_<id>.<segredo>` fica em `app_config` com prefixo `noc.`, cifrada pela
`SecretBox` (`domain/noc/estado.py`) — nunca em `/etc` nem no `.env`. Heartbeat em
`jobs/noc_agent.py`, agendado só depois do enrolamento (sem enrolamento não existe
conexão nenhuma com o NOC). Três decisões que valem dizer:

- **Nenhuma chave `noc.*` viaja no pacote portável** (`LOCAL_ONLY_KEYS` em
  `domain/backup/settings.py`): levar a credencial para outra máquina faria duas
  máquinas se apresentarem como o mesmo agente. O *snapshot* do banco, que restaura
  tudo, ainda leva — restaurar um snapshot antigo depois de um reenrolamento dá
  `credencial_recusada`, e o caminho é enrolar de novo.
- **Revogado para o laço; credencial recusada continua tentando.** Revogar é ato
  deliberado. Recusa pode ser o NOC com banco restaurado — parar a frota inteira seria
  uma visita por site.
- **Log só na mudança de situação** — todo WARNING vira linha em `system_logs`.

O `client_code` não mudou: continua como rótulo.

### 2 — Não existe canal de entrada

**Novo `src/middleware_monitor/jobs/noc_agent.py`, ao lado dos jobs que já existem** ·
**Fase 2** · ✅ **feito (v2.13.0)**

Hoje só há push (`domain/webhooks/sender.py`). Falta o laço de long-poll:

```
GET /agente/v1/fila?aguardar=25   ->  executa  ->  POST .../resultado
```

Pontos que o job precisa acertar, e que são fáceis de errar:
- **backoff com jitter.** Sem jitter, uma queda do NOC devolve a frota inteira no
  mesmo milissegundo.
- **reconexão imediata** após cada ciclo, incluindo o 204 de "nada a fazer".
- **um só laço**, no scheduler que já existe — não uma segunda thread paralela.

**Como ficou (2026-09-15):** `run_noc_tarefas` em `jobs/noc_agent.py`. A rota final é
`GET /agente/v1/tarefas?espera=25` (o NOC corta no teto dele, abaixo do timeout do
proxy) e `POST /agente/v1/tarefas/{id}/resultado` com `Idempotency-Key` = a chave que
veio na tarefa. Três decisões:

- **Job de disparo único que se re-agenda**, e não job de intervalo: um long-poll de
  25 s mais uma escrita de minutos atropelaria o disparo seguinte (`max_instances=1`
  pula e loga). Terminou bem → o próximo sai em 1 s; NOC fora → *full jitter* até 5 min.
  O heartbeat serve de vigia: se o laço sumiu, ele o rearma.
- **Outbox antes da fila.** Resultado que o NOC não confirmou fica em `noc_tarefas`
  (`concluida_em` preenchido, `entregue_em` vazio) e sai **antes** do próximo
  long-poll. 404/422 do NOC (tarefa que não é mais deste agente, ou reoferecida com
  outra chave) descarta: reenviar não muda a resposta e travaria o outbox inteiro.
- **Revogado para o laço**, como o heartbeat.

### 3 — Não existe executor de tarefa remota nem registro de idempotência

`src/middleware_monitor/domain/extension_configurator/actions.py` · **Fase 2** ·
✅ **feito (v2.13.0)**

As ações **já existem e estão homologadas**; só a tela as dispara. Falta a camada que
recebe uma tarefa do NOC, valida contra o manifesto, chama a ação existente e devolve
o resultado.

**Idempotência é requisito, não melhoria:** cada tarefa tem UUID; o agente guarda o
que executou e **tarefa repetida devolve o resultado gravado sem reexecutar**.
`send_config` reinicia o aparelho — uma reentrega por retry de rede derrubaria o
telefone duas vezes.

**Como ficou (2026-09-15):** `domain/noc/executor.py` + tabela `noc_tarefas` (migration
`0012`). Nenhuma ação nova: `normalize` chama `run_action_on_line`, reaplicar chama
`run_apply` com `selected_ids=[linha]`. As regras que o código carrega:

- **Tarefa repetida devolve o gravado.** Leitura reoferecida com **outra** chave roda de
  novo (repetir leitura não custa nada); escrita, com qualquer chave, nunca.
- **`iniciada_em` é confirmado no banco antes de tocar o aparelho.** Serviço que cai no
  meio de uma escrita volta dizendo "interrompida, resultado desconhecido" — e não
  reexecuta. Leitura interrompida é esquecida: o NOC reoferece quando o lease vence.
- **Escrita sem prazo não começa** (menos de 60 s de lease pela frente) e **sem backup
  não começa** (`create_snapshot(label="noc")` antes; falhou, a escrita não sai).
- **Escrita mira uma linha.** Ramal em duas linhas de ambiente é recusado — escolher
  uma seria palpite.
- **O raio é o daqui.** O NOC chamar de LEITURA algo que aqui é escrita é recusa.
- **Leitura não muda estado.** `ping` a pedido do NOC não grava em `devices`: marcar
  online um aparelho offline engoliria a volta que o vigia de recuperação usa para
  reaplicar config. Pelo mesmo motivo `coletar_agora` roda só a coleta do USCall, não
  o ciclo de ping.
- **Quem pediu fica na trilha local**: `operador = noc:<e-mail>` em
  `device_action_events` e `extension_apply_runs`, e a tela Sistema → NOC mostra a
  última tarefa.

### 4 — O manifesto de capacidades não é publicado para fora

`src/middleware_monitor/integrations/extension_configurator/vendors/base.py:134` ·
**Fase 0** · ✅ **feito (v2.13.0)**

A matéria-prima já existe: `capabilities()` por adapter e
`GET /api/extension-configurator/environments/{id}/capabilities` por ambiente. Falta agregar e enviar ao NOC no
registro e em cada heartbeat: unidades cobertas, servidores USCall e se estão
alcançáveis, ações homologadas, modelos presentes, versão e desvio de relógio.

**O NOC não infere nada** a partir de versão ou modelo. O que não estiver no
manifesto é recusado com `NAO_SUPORTADO` — nunca tentado em melhor esforço.

**Como ficou (2026-09-15):** `domain/noc/manifesto.py`. O heartbeat leva só o sha256
do manifesto; o NOC pede o corpo quando o hash não bate (nada volátil entra no corpo,
senão ele subiria a cada minuto).

- **`acoes` é a lista de permissão do executor** (`executor.ACOES`), desde a Fase 2.
  Na Fase 0 ia vazio, de propósito: declarar `normalize` antes do executor existir
  seria prometer ao NOC uma ação que ninguém aqui executaria. As capacidades locais
  vão por modelo, em `acoesDoAdapter` — `set_ip` aparece ali e nunca em `acoes`.
- **`ultimoBackupEm`** (Fase 3): o snapshot mais novo. Muda uma vez por backup, e é o
  que a tela de aprovação do NOC mostra antes de alguém autorizar uma escrita.
- **Modelo é o do ambiente** (`ExtensionEnvironment.modelo_telefone`), com a quantidade
  de linhas — o cadastro é a fonte da verdade, não o que o aparelho respondeu.
- **`uscall[].alcancavel` vem da última coleta** (`domain/uscall/saude.py`, em memória):
  `null` depois de um reinício, até a primeira coleta. O teste de conexão da tela baixa
  a lista inteira de ramais e é pesado demais para rodar a cada heartbeat.
- **Unidades não vão no manifesto**: quem diz quais unidades um agente cobre é o NOC,
  na hora de gerar o código.

### 5 — Webhook sem assinatura e sem chave de idempotência

**Fase 1** · ✅ **resolvido por outro caminho (v2.13.0) e encerrado na v2.14.0**

**Como ficou (2026-09-15):** o dono decidiu que **tudo o que os webhooks mandam vai para
o NOC**. A pendência não foi resolvida *no* `sender.py`: a telemetria para o NOC é canal
próprio (`domain/noc/telemetria.py` + `jobs/noc_agent.py::run_noc_telemetria`), com
**`Idempotency-Key` por lote** e **mTLS** no lugar do HMAC (ADR 0006 do NOC).

**Encerrada em 2026-09-16 (v2.14.0):** o módulo de webhooks foi removido — `sender.py`,
`api/webhooks.py`, a tela de logs, a tabela `webhook_events` e as chaves de destino.
O plano era desligá-lo na release **depois** do NOC em produção, para os receptores
atuais não ficarem sem dado; o dono antecipou, dizendo que não há mais receptor.
`webhook_interval_minutes` **não** foi apagada: ela sempre governou a cadência da coleta,
e virou `coleta_interval_minutes` (migration 0014).

**Isto já morde hoje, sem NOC nenhum:** com `RETRY_DELAYS_S = (0, 5, 30)`
(`sender.py:33`), um 200 perdido no caminho de volta faz o middleware reenviar — e
nada no protocolo permite ao receptor perceber que é o mesmo evento.

### 6 — Sem gzip

`src/middleware_monitor/domain/webhooks/sender.py` · **Fase 1** · ✅ **feito no canal do NOC (v2.13.0)**

O lote de telemetria vai em `Content-Encoding: gzip`. O webhook externo não ganhou gzip
de propósito: seria mudança de contrato para um receptor que vai deixar de existir.

O `docs/WEBHOOK_ARQUITETURA.md` deste repositório já marca gzip como o item de maior
retorno: cinco linhas de cada lado, −80 % de tráfego. Está escrito e nunca foi feito.

### 7 — Só três tipos de evento

`src/middleware_monitor/domain/config/repository.py:32` · **Fase 1** · ✅ **feito no canal do NOC (v2.13.0)**

**Como ficou:** o lote leva as transições de telefonia do MQTT local
(`extension_status_events`, por cursor), e o NOC deriva sozinho a queda e a volta de
rede e a mudança de registro comparando retratos consecutivos. A saúde do agente vai no
heartbeat (versão, relógio) e no manifesto (USCall alcançável). Além do que os webhooks
levavam: amostras de ping, relatórios de aplicação e o perfil de cada linha dos
ambientes — **nunca** `senha_sip`, `user_auth` ou chave com nome de segredo.

O que se pedia originalmente:

`WEBHOOK_TYPES` tem `extensions`, `devices`, `results`. Faltam dois:

- **mudança de estado** — ramal caiu, aparelho ficou offline. Hoje o NOC teria de
  inferir isso comparando snapshots, o que atrasa a detecção em um ciclo inteiro.
- **saúde do agente** — heartbeat com versão, desvio de relógio e alcance dos
  servidores USCall.

### 8 — Cliente MQTT é só consumidor

`src/middleware_monitor/integrations/mqtt_client.py` · **Fase 6**

O cliente só faz `subscribe`. Se o MQTT virar transporte alternativo do canal (ADR
0001 do NOC), falta o `publish`.

**A parte difícil já está pronta e homologada:** pinning de certificado,
`clean_session=False` com `client_id` estável e QoS 1 — que é o que faz o broker
guardar mensagem enquanto o serviço está parado. **Estende-se este cliente**, não se
escreve outro.

### 9 — O backup automático diário nunca roda de fato

`src/middleware_monitor/jobs/backup.py` · **Fase 3, e é pré-requisito** · ✅ **feito (v2.13.0)**

Ele só dispara com o app aberto às 02:30. Numa instalação desktop que fica fechada, o
backup simplesmente não acontece.

Isso deixa de ser inconveniência e vira bloqueio: **escrita remota exige backup
recente**. Correção mínima: rodar o backup atrasado no boot.

**Como ficou (2026-09-15):** `agendar_backup_atrasado` no boot — snapshot mais novo com
mais de 26 h (ou nenhum) agenda um backup para 3 min depois. Olha os **arquivos**, não o
`last_run_at`: backup manual conta, registro "ok" com a pasta apagada não conta. E toda
escrita remota faz o próprio snapshot antes, então nenhuma depende só deste.

### 10 — `ACTION_SET_IP` precisa sair do caminho remoto

`src/middleware_monitor/integrations/extension_configurator/vendors/base.py:37` ·
**Fase 3** · ✅ **feito (v2.13.0)**

`DEVICE_ACTIONS` (`base.py:36-38`) contém `set_ip`. Para uso local, com alguém na
frente do aparelho, tudo bem. **Pelo canal remoto, não.**

Errar a rede de um telefone a 800 km de distância é perder o aparelho até alguém ir
lá. A regra vale para qualquer P-code ou campo equivalente de IP, máscara, gateway,
DNS, VLAN, porta HTTP ou VPN — em todos os adapters.

**Como isso vira código:**
1. o executor remoto tem uma **lista de ações permitidas** que não inclui `set_ip`;
2. a whitelist de campos por fabricante já existente é reafirmada no caminho remoto;
3. **um teste que falha** se um código de rede entrar no caminho remoto. Sem o teste,
   a regra é um comentário.

**Como ficou (2026-09-15):** `executor.ACOES` não tem `set_ip` nem `send_config`, e
`tests/api/test_noc_tarefas.py` quebra se a lista mudar (acrescentar ação remota é
decisão, não detalhe), se alguma ação de aparelho além de `normalize` entrar nela, ou
se um campo com nome de rede (`ip`, `gateway`, `dns`, `vlan_*`, `P1234`…) passar pelo
`conferir`. Reaplicar usa o `generate_config` dos adapters, cuja whitelist de campos já
é testada por fabricante. O NOC recusa os mesmos campos do lado dele
(`P_CODE_DE_REDE`) — são duas barreiras que não dependem uma da outra.

---

## As pendências das telas v2 do NOC (2026-09-16)

O NOC redesenhou as telas com **o cliente como casa** (`noc-workconnect/docs/ADRs/0010`):

- os agentes moram dentro do cliente;
- a loja de cada agente **vem dos ambientes dele**, e não é mais escolhida;
- existe um **espelho do configurador de ramais** dentro de cada cliente;
- o Painel mostra se o coletor MQTT de cada agente está ouvindo.

Nada disso funciona com o que o middleware manda hoje. As três pendências abaixo são o que
falta **deste** lado. A especificação do outro lado está em `noc-workconnect/docs/TELAS.md`
v2, §0.6 e §12 a §17.

### 11 — O ambiente não viaja como entidade, e o nome não serve de identidade

`src/middleware_monitor/domain/noc/telemetria.py` · **Etapa I3 do NOC**

Hoje o ambiente só chega ao NOC como o **nome** repetido em cada linha de `perfis[]` e em
`aplicacoes[]`. O `id` (o slug de `ExtensionEnvironment.id`) nunca sai. Duas consequências:

- renomear um ambiente aqui separaria, lá, o histórico e o vínculo com a loja;
- não há como o NOC listar os ambientes, contar ramais e vinculados, nem mostrar a
  config padrão.

**O que o lote de telemetria passa a levar:**

- `ambientes[]`, **retrato completo** (ambiente que sumiu do retrato foi apagado aqui):
  - `id`, `nome`, `modelo`;
  - `ramais`, `vinculados` (linhas com `device_id`);
  - `situacao` (`ok` · `pendentes` · `erros` · `vazio`, a mesma do cartão da tela
    Ambientes);
  - `ultimaAplicacao` (`id`, `inicio`, `ok`, `total`);
  - `configPadrao`, montado **por lista branca**, nunca por lista negra:
    - chaves que vão com valor: `register_expiration` · `sip_account` · `sip_transport` (2.18.0, só onde o
      adapter grava o campo: HTEK, Yealink, TIP 125i e, desde a 2.18.1, Intelbras V) ·
      `timezone_mode` · `timezone` · `ntp_mode` · `ntp_server` ·
      `validar_conectividade` · `verificar_registro_sip` · `keylock_enable` ·
      `keylock_timeout` · `hotline_enable` · `hotline_number` · `hotline_time` ·
      `function_keys`;
    - chaves que vão **só como `{ "definida": true|false }`**: as quatro de
      `defaults.py::CHAVES_SECRETAS` (`web_password` · `nova_web_password` ·
      `menu_password` · `keylock_password`) **e** `web_user` · `nova_web_user`, que são
      metade da mesma credencial;
    - chave que não está em nenhuma das duas listas **não sai** — e o teste quebra
      se `defaults.py` ganhar chave sem decidir de que lado ela fica;
  - `secoes` — as seções que o catálogo do fabricante oferece (`avancadas` só
    Intelbras, `hotline` só TIP, `teclas` só onde há teclas programáveis), para o NOC
    não oferecer o que o aparelho não tem;
  - `linhas[]` — `posicao`, `ramal`, `nomeVisivel`, `numeroAbreviado`, `ip`,
    `deviceId`, `status`, `ultimoModelo`, `ultimoMac`, `ultimaAplicacao`, `ultimoErro`.
    **Sem `senha_sip`, `user_auth` e `servidor_sip`.**
- `perfis[]` e `aplicacoes[]` passam a levar `ambienteId` além do nome.

**Por que a lista branca:** a senha SIP e as senhas web **já são cifradas em repouso**
(v2.14.0, `41fcc6e`), mas o `config_padrao` volta decifrado para a tela local. Um retrato montado por
"tudo menos as senhas" mandaria ao NOC a próxima chave de segredo que alguém acrescentar.
Do lado do NOC, uma invariante nova em `/sistema` conta as chaves fora da lista que
chegarem — e a contagem tem de ser zero.

> **✅ Feito em 2026-09-17** (`domain/noc/retrato.py`, testes em `tests/api/test_noc_retrato.py`).
>
> **Uma mudança de forma, com motivo: `configPadrao` é uma lista, não um objeto.** Cada
> item é `{ chave, valor }` ou `{ chave, definida }`. O NOC tira de todo lote as chaves com
> nome de segredo, em qualquer profundidade (`dominio/telemetria/telemetria.ts`). Um
> `{"web_password": {"definida": true}}` sumiria na entrada, e a tela diria que não há
> senha. Com o nome da chave como valor, o filtro de lá continua valendo e a informação
> chega. Há teste que passa o retrato pelo filtro do NOC e exige que nada se perca.
>
> **A terceira lista existe:** `CONFIG_NAO_SAI` guarda `sip_server`, `web_language` e
> `lcd_language`. O endereço do PBX é rede para o aparelho. Os idiomas ficam fora até o
> TELAS §14 pedir. `sip_transport` estava aqui até a 2.18.0; saiu pela solicitação #24 do NOC
> (`CONFIG_POR_MODELO`: só vai, e só se edita, no modelo cujo adapter grava o campo).
>
> **Campos a mais**, que as telas v2 do NOC usam:
> - `contagemPorStatus`, com o status fino da planilha (`applied`, `registered`, `pending`,
>   `outdated`, `error`, `invalid`);
> - `hora { timezone, ntpServer, origemFuso, origemNtp }`, que é o "herdado" do TELAS §14;
> - `atualizadoEm`;
> - **autoria (2.19.0):** `criadoEm` (UTC sem fuso, como `atualizadoEm`), `criadoPor` e `criadoVia` — para o
>   relatório de criação de ambientes do NOC. `criadoVia` é `local` (tela daqui; `criadoPor` = usuário logado no
>   middleware), `tunel` (tela daqui aberta pelo túnel do NOC; `criadoPor` = e-mail do operador dono da sessão),
>   `noc` (tarefa `criar_ambiente`; `criadoPor` = `pedidaPor` da tarefa) ou `dispositivos` (criado na tela de
>   dispositivos; autor pela regra túnel/local). Duplicar e importar ambiente seguem a regra túnel/local.
>   **`null` nos dois = desconhecido**: ambiente de antes da 2.19.0 (migration 0019, sem backfill) ou restaurado de
>   backup. O cabeçalho `X-Noc-Tunel` só vira `tunel` se o valor for o id de uma sessão de túnel aberta no próprio
>   processo e o pedido vier desta máquina; cabeçalho forjado cai na regra local;
> - nas linhas, `dispositivo` (o ramal do aparelho vinculado), porque o NOC conhece o
>   aparelho pelo ramal e não pelo `deviceId` local.
>
> **Medido na homologação** (4 ambientes): o lote monta em 132 ms e ocupa 2,6 KB com gzip.
> Nenhum dos 18 valores sensíveis reais aparece no lote.

### 12 — O estado do coletor MQTT não sai daqui

`src/middleware_monitor/integrations/mqtt_client.py` · `core/models.py::MqttConnectionEvent`
· **Etapa I3 do NOC**

O lote leva as **transições de telefonia** que o coletor observa, mas não diz **se o
coletor estava ouvindo**. Sem isso, "nenhuma mensagem nesta hora" no NOC não distingue
"ninguém publicou" de "o coletor estava fora do ar" — a mesma lição do ledger MQTT deste
repositório, que grava o histórico de conexão junto justamente por isso.

**O que passa a sair**, no heartbeat (estado atual) e no lote (histórico):

- `coletor: [{ broker, endereco, estado, desde, detalhe, mensagens24h, ultimaMensagemEm }]`
  — `estado` em `conectado` · `desconectado` · `sem_broker`;
- `conexoesMqtt[]` — os `MqttConnectionEvent` novos desde o cursor, com `em`, `estado` e
  `detalhe`;
- `mensagensPorHora[]` das últimas 24 h, só das horas em que o coletor estava conectado
  (hora sem conexão **não vai como zero**).

> **✅ Feito em 2026-09-17** (`domain/noc/retrato.py`).
>
> **Uma mudança de lugar, com motivo: o estado atual (`coletor[]`) vai no lote, não no
> heartbeat.** O heartbeat do NOC é um DTO fechado (`forbidNonWhitelisted`), e um campo
> novo ali faria todo NOC que ainda não o conhece responder 400. O agente ficaria sem
> conexão. O lote é JSON lido chave a chave, já sai a cada minuto e continua com
> `versaoDoContrato: 1`.
>
> **As formas:**
> - **`coletor[]`:** `{ brokerId, broker, endereco, estado, desde, detalhe, mensagens24h,
>   ultimaMensagemEm }`.
>   - `endereco` é só `host:porta`: usuário e senha do broker nunca entram.
>   - Sem broker ligado, a lista traz **uma** entrada `estado: "sem_broker"`. Lista vazia
>     seria indistinguível de "este agente não informa o coletor".
>   - Com o coletor rodando, o estado vem da memória. Sem ele, vem do último evento gravado.
> - **`conexoesMqtt[]`:** `{ id, brokerId, em, estado, detalhe }`, por cursor, começando
>   24 h para trás.
>   - `estado` é o do ledger: `startup`, `connected`, `subscribed`, `disconnected`, `error`
>     ou `stopped`.
>   - `startup` e `stopped` têm `brokerId: null`, porque valem para todos os brokers.
> - **`mensagensPorHora[]`:** `{ brokerId, broker, hora, mensagens, coberturaPct }`, pela
>   mesma prova de cobertura da tela local (`domain/mqtt/coverage.py`).
>   - Hora com cobertura e sem mensagem vai com `0`: é silêncio medido.
>   - Hora sem nenhum segundo de cobertura não vai.

### 13 — Edição central: escrever na planilha e na config padrão a pedido do NOC

`src/middleware_monitor/domain/noc/executor.py` · **Etapa I5 do NOC** · ✅ **feito (17/09, main local)**

O NOC vai permitir editar, por pedido aprovado por outra pessoa, o que **não é segredo
nem rede**. Dois verbos novos no executor, ambos de raio `ESCRITA REVERSÍVEL`:

- **`editar_linha_do_ambiente`** — `{ ambienteId, ramal, campos: [{ campo, de, para }] }`.
  - Campos permitidos: `nomeVisivel` e `numeroAbreviado` (os nomes do retrato do item 11).
  - Um pedido por ramal, com os campos do ramal juntos.
- **`editar_config_do_ambiente`** — `{ ambienteId, campos: [{ chave, de, para }] }`.
  - Chaves permitidas: as que o item 11 manda **com valor** (`retrato.CONFIG_COM_VALOR`), e as de
    `CONFIG_POR_MODELO` só no modelo que grava (`sip_transport`: `udp` ou `tcp`, desde a 2.18.0).

O contrato inteiro, com o resultado e os códigos de recusa, está em
`noc-workconnect/docs/CONTRATO-DO-AGENTE.md` §10.

**As garantias, cada uma com teste:**

1. **Lista branca no executor**, independente da do NOC. `ip`, `senha_sip`, `user_auth`,
   `servidor_sip` e qualquer chave de credencial são recusados — duas barreiras que não
   dependem uma da outra, como no item 10.
2. **Conferência do `de`.** Se o valor atual aqui for diferente do `de` que o NOC viu no
   retrato, a tarefa volta **`RECUSADA` com o valor atual**, e nada é gravado. O NOC nunca
   sobrescreve uma mudança feita na loja.
3. **Validação do fabricante** antes de gravar (o `;` do TIP 125i, por exemplo) — a mesma
   que a planilha local usa.
4. **Backup antes**, como toda escrita remota.
5. **Grava na planilha, não no aparelho.** A linha fica `desatualizado` (e, na config
   padrão, todas as linhas do ambiente), e a reaplicação continua sendo o verbo
   `reaplicar_config_do_ambiente`, ramal a ramal.
6. **Releitura depois de gravar**, e o resultado devolve o que ficou gravado. Um "ok" sem
   releitura não prova nada.

**Não entra:** criar, duplicar ou apagar ambiente pelo NOC. Ambiente novo precisa da
credencial dos aparelhos, que não sai daqui.

**Revisão de 17/09 (ADR 0012 do NOC — a planilha do NOC é a do middleware), que vale sobre o texto acima:**

- `editar_linha_do_ambiente` **saiu**. Entrou **`editar_planilha_do_ambiente`** `{ ambienteId, de, para }`: a planilha
  inteira que o NOC viu e a desejada, com as sete colunas (ramal, ip, userAuth, senhaSip, servidorSip,
  numeroAbreviado, nomeVisivel), linha nova (`origem: null`), remoção (posição não citada) e ordem nova; a linha que
  veio de outra mantém o `id` (vínculo com aparelho e histórico).
- A conferência é da **planilha inteira** (`DE_DIVERGENTE` com `atual`, senha como `definida`); validação por linha
  (IP, ramal obrigatório, sonda do fabricante); backup; `save_lines`; releitura. **Senha nunca em recusa nem em
  resultado.**
- O retrato leva `userAuth`, `senhaSip` e `servidorSip` **só** em `ambientes[].linhas[]` (o NOC lê por lista branca e
  cifra ao receber). Credenciais da config padrão continuam só `definida`.
- `reaplicar_config_do_ambiente` aceita `{ ambienteId, posicao }` e **não exige aparelho vinculado**
  (`LINHA_NAO_ENCONTRADA` para posição que não existe).

**Como ficou (17/09):**

- **Recusa com código.** `naoSuportado: true` e `resultado.recusa` ∈ `CAMPO_NAO_PERMITIDO`,
  `DE_DIVERGENTE` (com `atuais`), `VALOR_INVALIDO`, `AMBIENTE_NAO_ENCONTRADO`,
  `RAMAL_NAO_ENCONTRADO`, `RAMAL_AMBIGUO`. Campo de rede ganha "(é de rede)" na frase.
- **O `de` é conferido duas vezes:** antes do backup (recusa barata, sem snapshot à toa) e de
  novo dentro da transação que grava, porque a planilha pode mudar durante o backup.
- **Igualdade estrita** na config: `True` não é `1`, e o `para` precisa ter o tipo do valor
  guardado.
- **Validação do fabricante:** na linha, uma sonda com os valores novos passa pelo adapter do
  modelo (é assim que o `;` do TIP 125i é recusado); na config, `validate_config_padrao` com a
  config nova (hotline ligada sem número, no TIP).
- **O `status` devolvido é o relido**: `outdated` para linha que já tinha sido aplicada;
  `pending`/`registered` para a que nunca foi. Na config, `linhasDesatualizadas` conta as linhas
  que passaram a `outdated`.
- **Nenhum caminho até o aparelho:** o teste troca `run_apply` e `run_action_on_line` por funções
  que quebram se forem chamadas (`tests/api/test_noc_edicao.py`).
- Os dois verbos entram em `executor.ACOES` e, por isso, no manifesto.

### 14 — Túnel de acesso web: abrir a interface de um equipamento a partir do NOC

`src/middleware_monitor/domain/noc/tunel.py` · **ADR 0007** · ✅ **feito (25/09, branch `feat/acesso-web-remoto`)**

Uma pessoa no NOC abre, no navegador dela, a interface web de um equipamento da rede do cliente ou do painel de um
USCall cadastrado aqui. **A conexão sai daqui**: a tarefa `abrir_acesso_web` chega pelo long-poll, e o middleware
abre um WebSocket de saída em `agente/v1/tunel/{sessao}` (mTLS + Bearer). O contrato dos frames está em
`noc-workconnect/docs/CONTRATO-DO-AGENTE.md` §11.

- **Pedido:** `{ sessao, tipoDeDestino: "lan", destino, porta, esquema }` ou `{ sessao, tipoDeDestino: "uscall",
  uscall }`. Resultado: `{ aberto, reaberto, destino }`.
- **Destino conferido aqui:** ~~só IPv4 privado em `lan`~~ desde a 2.14.2, qualquer IPv4 ou nome de host que esta
  máquina alcança, inclusive a interface do próprio middleware (ADR 0007, emenda); em `uscall`, só pelo nome do
  cadastro.
- **Exceção declarada ao item 10:** pelo túnel a pessoa alcança a página de rede do aparelho. As tarefas continuam
  sem campo de rede.
- **Sem credencial injetada**, 60 minutos no máximo, reconexão limitada, e cada sessão no log com a pessoa
  (`noc_tunel_aberto` / `noc_tunel_encerrado`).

### 15 — Telemetria leve: o retrato só viaja quando muda

`src/middleware_monitor/domain/noc/telemetria.py` · `retrato.py` · `jobs/noc_agent.py` · **ADR 0026 do NOC** · pendente

Em menos de uma semana de produção o banco do NOC passou de 5 GB. O lado do NOC já foi corrigido (branch
`fix/telemetria-leve`: o lote processado não guarda mais o corpo, ramal igual não é regravado, ping com resumo por
hora, retenção por tipo). O que sobra é **daqui**: a cada 60 s, e em até 10 lotes por ciclo quando há fila, todo
lote leva o retrato **inteiro** — todos os dispositivos, todas as linhas de todos os ambientes (com a senha SIP),
os perfis, o coletor e as 24 horas de mensagens. No Assai são 7.673 ramais e 308 ambientes por minuto, mudando
quase nada. É o que AWS IoT Shadow, Azure Device Twin e o proxy do Zabbix evitam: reporta-se o que mudou.

- **Cada parte do retrato só quando o hash dela muda.** `dispositivos`, `perfis`, `ambientes`, `coletor` e
  `mensagensPorHora` ganham, cada um, o sha256 do JSON canônico — o mesmo cálculo do manifesto
  (`manifesto.py`, sem campos voláteis). O agente guarda o último hash **entregue com 202** e só inclui a parte
  quando ele mudou. **Retrato completo de segurança a cada 15 min**, e sempre no primeiro lote depois de enrolar ou
  de o NOC voltar.
- **O NOC já entende a ausência:** parte ausente é "não mudou", não lista vazia (contrato, §6.6 do
  `CONTRATO-DO-AGENTE.md` do NOC). Lista vazia continua querendo dizer "não há nenhum" — mandar `[]` por engano
  marcaria todos os ramais como ausentes.
- **Fila atrasada sem retrato repetido.** Nos lotes de esvaziamento (`mais=True`), só o último do ciclo leva o
  retrato; os anteriores levam só o que anda por cursor.
- **Senha SIP só na mudança**, junto com `ambientes`. Hoje ela vai a cada minuto, e a docstring de
  `retrato.ambientes()` diz o contrário do código.
- **`Idempotency-Key` estável entre retentativas.** Hoje cada montagem gera um uuid novo, e o lote que falhou volta
  com outra chave. Guardar a chave e o lote pendente até o 202.
- **`dispositivos` sem o que muda a cada minuto por nada.** Conferir se algum campo do retrato de dispositivo muda
  sem mudança real (hora formatada, ordem) — isso anularia o hash.
- **Compatibilidade:** `versaoDoContrato` continua `1`. NOC antigo recebe lote sem parte e também não a projeta.
- **Pronto quando:** teste de que dois lotes seguidos sem mudança saem sem retrato; de que a mudança de um ramal
  manda `dispositivos` de novo; de que o retrato de segurança sai aos 15 min; e o `.run` testado no Linux (paridade
  em toda release).

### 16 — Atualização automática pedida pelo NOC

`src/middleware_monitor/updater/automatico.py` · **ADR 0008** · ✅ **feito (25/09, branch `feat/atualizacao-automatica`)**

O NOC anuncia no heartbeat a versão desejada, a janela (padrão 02:00–05:00, hora local) e o "Atualizar agora". O
agente decide a hora e instala **exatamente** a versão desejada, pelo mesmo caminho do botão local
(`updater/instalar.py`). O contrato está em `noc-workconnect/docs/CONTRATO-DO-AGENTE.md` §12.

- **Só sobe.** Com a desejada abaixo da instalada, o agente fica `ACIMA_DA_DESEJADA` e nada acontece.
- **Travas:**
  - só instala ocioso (sem aplicação, escrita remota, túnel aberto ou restauração pendente);
  - atraso fixo por agente dentro da janela;
  - 3 tentativas por versão, com 1 h entre elas.
- **Volta sozinha:** no Windows, `.exe.bak` + saúde por `/api/system/healthz` em 150 s; no Linux,
  `install-bundle.sh`.
- **Estado para o NOC** (`EM_DIA`, `AGUARDANDO_JANELA`, `OCUPADO`, `INSTALANDO`, `FALHOU`…) só depois que o NOC
  anunciou o campo.
- **Desliga por cliente** em Sistema → Atualizações: "Instalar a versão pedida pelo NOC".

### 17 — Túnel TCP: RDP e SSH dos servidores do cliente pelo NOC

`src/middleware_monitor/domain/noc/tunel.py` · **ADR 0010** · ✅ **feito (26/09, 2.16.0)** · NOC: ADR 0029

A Documentação do cliente no NOC abre a área de trabalho remota (Windows Server, Hyper-V) e o terminal SSH (Linux)
no navegador, já logado. O `guacd` fica no NOC; a conexão TCP até o servidor sai **daqui**, pelo WebSocket do túnel
(`tipoDeDestino: "tcp"`, quadro `0x05`, janela nos dois sentidos). O contrato está em
`noc-workconnect/docs/CONTRATO-DO-AGENTE.md` §11.7.

- **A senha não passa pelo middleware:** o NOC a injeta no guacd; aqui só andam bytes.
- **Só a sessão TCP carrega TCP, e só até o servidor da tarefa.**
- A sessão dura o que o NOC mandar em `X-Tunel-Duracao-S` (8 h), com teto de 12 h. Enquanto ela está aberta, a
  atualização automática espera (trava "túnel aberto" do item 16).

---

## As pendências da expansão do NOC (2026-09-29) — linha paralela, só local

O dono quer o NOC operando CFTV, servidores, switches e o resto, além da telefonia (NOC: ADR 0033, ADR 0034 e
`PLANO-DA-EXPANSAO.md`). **Acesso já existe** — o túnel dos itens 14 e 17 chega a qualquer endereço da rede. O que
falta aqui é **monitoria**.

Três ordens dele valem para todos os itens abaixo:

- **Monitoria é só leitura.** Nenhum item escreve em gravador, switch ou servidor.
- **Linha paralela, só local.** O trabalho vai para a branch `expansao`, não para a `main`, e não vira release até
  ele mandar. Sem push.
- **Nada muda na telefonia.** `Device`, `ExtensionLine`, o configurador e o coletor MQTT ficam como estão.

O contrato está em `noc-workconnect/docs/CONTRATO-DO-AGENTE.md` §13, **fechado em 30/09** para o Plano 0 (itens 18
a 21). Onde o texto do §13 e o que está abaixo divergirem, vale o que está abaixo — é o que o código faz.

### 18 — Não existe cadastro de equipamento: a identidade é o ramal

`src/middleware_monitor/domain/equipamentos/` · `core/models.py` · migration `0015_equipamentos` · **Plano 0** ·
✅ **feito (30/09, branch `feat/expansao-equipamentos` → `expansao`, só local)**

`Device.name` é único e é o ramal que veio do PBX. Câmera, switch e servidor não têm ramal, e não vêm do USCall.

- **Quatro tabelas novas**, nada do que existe muda: `equipamentos`, `equipamento_verificacoes`,
  `equipamento_amostras` e `equipamento_eventos`. A migration é **repetível**: cada tabela e índice só é criado se
  ainda não existe (banco restaurado de um snapshot que já as tinha não quebra o boot).
- **Equipamento:** `id` (`eq_<16 hex>`, emitido aqui, não muda), `ref` (o id do NOC, texto), `tipo` ∈ `gravador ·
  camera · switch · roteador · firewall · ponto_de_acesso · link · nobreak · servidor · hipervisor ·
  controle_de_acesso · impressora · outro`, `nome`, `host` (IP ou nome), `mac?`, `fabricante?`, `modelo?`, `paiId?`,
  `tentativasParaCair` (1 a 10, padrão 3), `estado` ∈ `no_ar · degradado · fora · desconhecido`, `estadoDesde`.
- **Verificação:** `id` (`vf_<12 hex>`), `ref`, `tipo` ∈ `icmp · tcp · http`, `parametros`, `intervaloS` (30 a
  86.400, padrão 60), `estado` ∈ `ok · falha · desconhecido`, `estadoDesde`, `ultimoValor`, `ultimaEm`, `ultimoErro`.
  `parametros`: `{}` no icmp; `{ porta }` no tcp; `{ esquema, porta, caminho, statusEsperado, verificarCertificado }`
  no http, guardados **com os padrões preenchidos** (`http`, 80/443 pelo esquema, `/`, 200, `false`).
- **Limites:** 5.000 equipamentos por agente, 10 verificações por equipamento.
- **A lista chega do NOC** pelo verbo `definir_equipamentos` (item 21) e fica guardada aqui, para a monitoria
  continuar com o NOC fora do ar.
- **Telas locais — ✅ feito (30/09, branch `feat/expansao-menu-arvore` → `expansao`, só local), só leitura.** O
  cadastro nasce no NOC, e as telas dizem isso com o endereço do NOC ao qual o agente está enrolado. Editar
  localmente continua fora.
  - **`/equipamentos`** (filtro de frente pela URL, `?frente=cftv|rede|servidores|outros`): nome, tipo, endereço,
    estado (no ar · com problema · fora · desconhecido, nas cores de estado do middleware), desde quando,
    verificações resumidas e a última leitura. A divisão em frentes é a do NOC
    (`domain/equipamentos/frentes.py`): gravador/câmera → CFTV; switch/roteador/firewall/ponto de acesso/link/nobreak
    → Rede; servidor/hipervisor → Servidores; o resto → Outros.
  - **`/equipamentos/<id>`**: verificações (tipo, parâmetros, estado, último valor, último erro, intervalo; `pausada`
    dizendo qual módulo está desligado), a leitura do gravador (grade de canais com vídeo/gravando, discos com
    barra de uso, hora do gravador e desvio, dias guardados), credenciais (tipo, usuário e "senha definida" —
    **nunca o segredo nem a impressão**), os 30 eventos mais recentes e **"Verificar agora"** (só admin, com CSRF).
  - **"Verificar agora" é a mesma função do verbo `verificar_equipamento`** (`executor.verificar_equipamento_agora`):
    leitura avulsa, não mexe no estado, não grava amostra nem evento; a verificação pausada volta `pausada: módulo …`
    sem rodar.
  - **API local** (mesma sessão e CSRF das outras): `GET /api/equipamentos[?frente=]`, `GET /api/equipamentos/{id}`,
    `POST /api/equipamentos/{id}/verificar` (admin) e `GET /api/menu`.
- **Menu lateral em árvore** (`partials/sidebar.html`, `components/menu.js`): Visão geral · **Telefonia** (USCall,
  Devices, Configurador → Ambientes/Relatórios, MQTT → Painel ao vivo/Chamadas/Mensagens) · **Equipamentos** (Todos,
  CFTV, Rede, Servidores, Outros) · Sistema (Configuração, Módulos, NOC, Atualizações, Backup, Logs). As URLs das
  páginas não mudaram.
  - Telefonia aparece com o módulo `telefonia` aceito — desligado, **só o ramo some**: as páginas continuam abrindo
    pela URL e a coleta segue. Equipamentos aparece com `disponibilidade` aceito, com equipamento cadastrado ou com
    alguma frente visível; cada frente, com equipamento dela ou módulo dela aceito (`cftv.*`; `rede.*` e
    `servidores.*` quando existirem).
  - O servidor já manda o menu certo no render (sem piscar); o JS relê `GET /api/menu` ao carregar, a cada minuto e
    na hora em que um módulo é trocado na tela, sem recarregar a página.
  - Ramos abertos ficam por usuário em `localStorage` (`mm.menu.<usuário>`); o ramo da página atual sempre abre.
    No trilho recolhido (Ctrl+B) ficam só os ícones, grupo a grupo.
  - **Sistema → Módulos** (`/system/modulos`) é a mesma seção de Sistema → NOC (`components/modulos.js`).

### 19 — A sonda só sabe pingar, e só pinga ramal

`integrations/network/servicos.py` · `domain/equipamentos/sondas.py` e `estados.py` · `jobs/monitor_equipamentos.py`
· **Plano 0** · ✅ **feito (30/09)**

- **`TcpProbe` e `HttpProbe`** ao lado da `PingProbe` (`base.py` e `factory.py`), **sem dependência nova**: `asyncio`
  da biblioteca padrão e o `httpx` que o projeto já usa.
  - **tcp:** abre a conexão e fecha, sem mandar um byte; 3 s de tempo limite.
  - **http:** um `GET` sem corpo, sem seguir redirecionamento, sem proxy do sistema (`trust_env=False`), 5 s.
    `ok` só com o `statusEsperado`; **2xx (menos 204) sem nenhum byte de corpo é falha** ("resposta vazia").
  - **icmp:** a `PingProbe` de sempre; nome de host é resolvido antes (a sonda de ping só aceita IP).
  - Sonda que quebra vira falha com o motivo, nunca job morto.
- **Job `monitor_equipamentos`**, registrado pelo `jobs/__init__.py`: acorda a cada 10 s e roda **só as verificações
  que venceram** (`ultimaEm + intervaloS`), com o semáforo e o tempo limite de ping da configuração do ping da frota.
  Cada execução grava uma amostra. O job de telefonia e o reaplicar automático **não foram tocados**.
- **A máquina de estados** (`estados.py`):
  - verificação cai para `falha` só depois de `tentativasParaCair` falhas **seguidas**, e volta a `ok` na primeira
    resposta; verificação nova começa `desconhecido` e segue a mesma regra;
  - equipamento: as principais são as `icmp` (sem `icmp`, todas). `fora` = todas as principais em falha;
    `degradado` = alguma principal responde e outra verificação falha; `no_ar` = alguma principal responde e nenhuma
    falha; o resto é `desconhecido`;
  - **evento só na transição do equipamento**: `equipamento.caiu` (→ `fora`), `equipamento.voltou` (`fora` →
    `no_ar`/`degradado`), `equipamento.degradou` (→ `degradado`), `equipamento.normalizou` (`degradado` →
    `no_ar`). `desconhecido → no_ar` não gera evento (é o primeiro ciclo); `desconhecido → fora` gera `caiu` (o
    equipamento cadastrado nunca respondeu). O evento leva a verificação que causou a transição e um `detalhe`.
- **Retenção:** amostras com a mesma regra do ping dos ramais (`device_ping_retention_days`); eventos, 1 ano.

### 20 — O lote e o manifesto não falam de equipamento

`domain/noc/telemetria.py` · `manifesto.py` · `estado.py` · `jobs/noc_agent.py` · **Plano 0** · ✅ **feito (30/09)**

- **Três partes novas no lote**, `versaoDoContrato` continua `1`:
  - `equipamentos[]` — retrato completo, com `ref` em cada equipamento e verificação. **Só viaja quando muda**: o
    agente guarda o sha256 do último retrato **aceito com 202** (`noc.equipamentos_sha256`) e só inclui a parte
    quando o hash é outro. O hash **ignora** `ultimoValor`, `ultimaEm` e `ultimoErro` (latência que oscila não é
    mudança); estado, `estadoDesde` e cadastro entram. Vai também no primeiro lote depois de enrolar, no primeiro
    depois de o NOC voltar de uma falha, e **de segurança a cada 15 min**. Parte ausente = não mudou; `[]` = nenhum.
  - `amostrasDeVerificacao[]` — por cursor (`noc.cursor_amostras_equipamento`), até 5.000 por lote; ao enrolar,
    começa uma hora para trás.
  - `eventosDeEquipamento[]` — por cursor (`noc.cursor_eventos_equipamento`), até 2.000 por lote; ao enrolar,
    começa 24 h para trás. A hora vai crua (UTC sem fuso): é a identidade do evento no NOC.
  - Os cursores só andam com 202, como os das partes que já existiam; bater no limite faz o ciclo mandar outro lote.
- **O manifesto ganha** `"modulos": [{ "nome": "disponibilidade", "versao": 1, "homologado": true }]`, sem nada
  volátil (o hash do manifesto muda uma vez, na atualização). *No Plano 1 cada módulo passou a levar também
  `aceito`, `aceitoEm` e `aceitoPor` — ver o item 25.*
- **Não entrou aqui:** o "só quando muda" das partes antigas (`dispositivos`, `perfis`, `ambientes`…) — continua sendo
  o item 15. O mecanismo de `equipamentos` é o que o item 15 descreve, e serve de molde para ele.

### 21 — Dois verbos novos no executor

`domain/noc/executor.py` (`ACOES`) · `domain/equipamentos/lista.py` · **Plano 0** · ✅ **feito (30/09)**

| Verbo | Raio | Pedido |
|---|---|---|
| `verificar_equipamento` | `LEITURA` | `{ equipamento: "eq_…" }` |
| `definir_equipamentos` | `ESCRITA_REVERSIVEL` | `{ de: [...], para: [...] }` |

- **`verificar_equipamento`** roda agora todas as verificações e devolve `{ equipamento, estado, verificacoes: [{
  id, tipo, ok, valor, erro, em }] }` (`estado` é o guardado; `em` em UTC sem fuso). **Leitura avulsa:** não mexe em
  estado nem em contador do job, e não grava amostra nem evento. Equipamento que não existe →
  `EQUIPAMENTO_NAO_ENCONTRADO`.
- **`definir_equipamentos`** grava a lista **aqui, nunca no equipamento**, no molde da edição central (item 13):
  - `de` é a lista **inteira** como o NOC viu (a forma do retrato sem estado: `id, ref, tipo, nome, host, mac,
    fabricante, modelo, paiId, tentativasParaCair, verificacoes[{ id, ref, tipo, parametros, intervaloS }]`),
    conferida **como conjunto por `id`, campo a campo** (ordem não importa; ausente e `null` são iguais; `True` não é
    `1`; campo a mais, como `estado`, é ignorado). Qualquer diferença, inclusive de quantidade → `LISTA_MUDOU` com a
    lista atual em `atual`, e nada gravado. Conferido antes do backup e **de novo na transação que grava**.
  - `para` é a lista inteira desejada: `id: null` nasce aqui; `id` existente mantém a identidade; `id` de `de`
    ausente em `para` é removido. O pai vai por **`paiRef`** (o `ref` do pai, que pode nascer no mesmo pedido);
    `paiId` em `para` é recusado. Verificações do mesmo jeito (`id: null` = nova).
  - **Validação → `VALOR_INVALIDO`** com `indice` (posição no `para`, a partir de 0), `verificacao` (posição da
    verificação, quando é dela) e `motivo`: tipo fora da lista, host vazio ou que não é IP/nome, porta fora de
    1–65535, intervalo < 30, mais de 10 verificações, `paiRef` que não existe ou que fecha ciclo, `ref` repetido,
    `id` que não existe, verificação de outro equipamento, campo desconhecido.
  - **Trocar o que se mede zera o estado:** host novo zera o equipamento e as verificações; `tipo` ou `parametros`
    novos zeram a verificação. Editar não gera evento.
  - **Backup antes** (falhou → `ok: false`, nada gravado); grava; **relê**. Resultado: `{ backup, equipamentos: [{
    ref, id, verificacoes: [{ ref, id }] }], criados, removidos, alterados }`. O próximo lote leva o retrato novo.
- Os dois estão em `executor.ACOES` e, por isso, em `acoes` do manifesto.

### 22 — Rede por SNMP

`src/middleware_monitor/integrations/snmp/` (novo) · **Plano 2** · pendente

- Leitura por SNMP v2c e v3, com as tabelas padrão: identificação e tempo ligado, estado e contadores das portas,
  nobreak.
- **Validar a biblioteca antes de escolher**: tem de funcionar dentro do `.exe` do PyInstaller e da wheel do
  `.run` (Python 3.11 exato, `cp311`).
- Estado de porta só vira registro quando muda. Tráfego só das portas marcadas como monitoradas.
- Credencial (comunidade, usuário v3) cifrada em repouso, como as do configurador. De onde ela vem é decisão do
  dono (NOC, ADR 0033, decisão em aberto 5).
- Sem descoberta varrendo a rede do cliente.

### 23 — CFTV por adaptador de fabricante

`src/middleware_monitor/integrations/cftv/` · `domain/equipamentos/cftv.py` · `tools/simuladores/` · **Plano 1** ·
✅ **feito (30/09, branch `feat/expansao-modulos-cftv` → `expansao`, só local) — os três `homologado: false`**

- **Contrato `CftvAdapter`** (`integrations/cftv/base.py`), no molde do `VendorAdapter` e do `registry.py` do
  configurador, com uma diferença que é a regra do dono: **só `ler`**. Não há `send_config` nem `execute_action`;
  todo pedido é `GET` (o UniFi faz também o `POST` de login, que é autenticação). Sem dependência nova: `httpx`
  (`DigestAuth`) e `xml.etree`. Sem proxy do sistema e sem conferir certificado (gravador de loja, autoassinado).
- **Três adaptadores**, escritos pela documentação pública:

  | Adaptador | Módulo | Credencial | O que lê |
  |---|---|---|---|
  | `intelbras` (Intelbras e Dahua) | `cftv.intelbras` | `HTTP` | CGI digest: `magicBox getSystemInfo`/`getSoftwareVersion`, `ChannelTitle`, `eventManager getEventIndexes` (`VideoLoss`, `StorageLowSpace`), `RecordMode`, `storageDevice getDeviceAllInfo`, `global getCurrentTime` |
  | `hikvision` | `cftv.hikvision` | `HTTP` | ISAPI digest/XML: `System/deviceInfo`, `InputProxy/channels/status` (ou `System/Video/inputs/channels` no DVR analógico, `resDesc = NO VIDEO`), `record/tracks`, `Storage/hdd`, `System/time` |
  | `unifi` (UniFi Protect) | `cftv.unifi` | `API` | `POST /api/auth/login` (cookie `TOKEN` + `X-CSRF-Token`), `GET /proxy/protect/api/bootstrap` |

- **Resposta vazia não é sucesso, e 200 não prova nada**: cada leitura obrigatória confere a forma (a chave
  `deviceType`, a raiz do XML, o objeto `nvr`); o que não tem forma é `RespostaInvalida`. XML com DTD é recusado.
- **O que ficou decidido sem equipamento na mão** (a conferir no WORKCONNECT LAB):
  - Intelbras: `getEventIndexes` sem evento ativo responde **vazio** — só ali, 200 vazio é "nenhum canal";
    `Error` deixa o vídeo `desconhecido`, nunca `ok`. Disco `cheio` = alarme `StorageLowSpace` ativo.
  - `gravando` no Intelbras é o `RecordMode` (2 = parado) e no Hikvision a trilha `Enable` — **configuração de
    gravar**, não a prova de arquivo sendo escrito (isso pediria busca, e busca na ISAPI é `POST`). No UniFi é o
    `isRecording` de verdade.
  - Hikvision: disco `ok`/`idle` = ok, `notexist` = ausente, `full` = cheio (a confirmar se o firmware informa),
    o resto = defeito. Capacidade em MB.
  - UniFi: a hora do console é o cabeçalho `Date` do bootstrap; o número do canal é a posição da câmera ordenada
    pelo `id` (não muda quando renomeiam); câmera não adotada fica fora; não existe "disco cheio" (grava por cima).
    **A sessão é reaproveitada** em memória: o console limita logins.
  - Hora sem fuso (Intelbras) é lida como a hora local desta máquina, que está na mesma loja.
  - `diasGuardados` sai `null` nos três: nenhum informa sem busca.
- **Senha recusada segura a próxima tentativa por 30 min** com a mesma credencial (gravador bloqueia o usuário
  depois de algumas senhas erradas, e a monitoria não pode trancar o dono fora da própria loja). Credencial nova
  (outra impressão) tenta na hora; `verificar_equipamento` (pedido de uma pessoa) também.
- **Simuladores** em `tools/simuladores/` (fora do pacote, não vão na wheel nem no `.exe`): um servidor
  `http.server` por fabricante, com digest escrito à mão, cenário mudado ao vivo em `POST /_sim/estado` e registro
  de cada pedido. `subir-<fabricante>.sh`/`.bat` nas portas 18081 (Intelbras), 18082 (Hikvision) e 18083 (UniFi),
  usuário `admin`, senha `simulador123`. Passo a passo em `tools/simuladores/README.md`.
- **Testes:** `tests/unit/test_cftv_adaptadores.py` (cada adaptador contra o simulador e contra respostas montadas
  da documentação) e `tests/api/test_noc_cftv.py` (de ponta a ponta com o simulador).
- **Firmware é dimensão de teste**: ao homologar, anotar a versão de cada gravador e guardar a resposta real.

### 24 — Servidores e virtualização

`src/middleware_monitor/integrations/servidores/` (novo) · **Plano 3** · pendente, e depende de decisão do dono

Do mais simples ao mais difícil: **Proxmox** pela API (credencial só de leitura), **iDRAC/iLO** por Redfish,
**Linux por SSH** com lista fechada de comandos de leitura, **Windows Server e Hyper-V** por WinRM.

- O dono ainda decide entre coletar por aqui e integrar ferramenta que já existe.
- SSH e WinRM trazem dependência nova: a mesma validação do item 22 (`.exe` e `.run`).
- Nenhum agente é instalado dentro do servidor do cliente.

---

### 25 — Módulos aceitos: o que o agente sabe × o que ele pode usar

`domain/equipamentos/modulos.py` · `domain/noc/manifesto.py` · `domain/noc/executor.py` (`definir_modulos`) ·
`api/noc.py` (`/api/noc/modulos`) · tela `/system/noc` · **CONTRATO §13.8** · ✅ **feito (30/09)**

- **Saber é da versão, aceitar é deste agente.** O catálogo (`CATALOGO`) traz `telefonia`, `disponibilidade`,
  `cftv.intelbras`, `cftv.hikvision` e `cftv.unifi`; o aceite fica no KV `app_config`, chave `modulos.aceitos`
  (JSON `{nome: {aceito, aceitoEm, aceitoPor}}`), e **não viaja no pacote portável** (`LOCAL_ONLY_KEYS`), como a
  lista de equipamentos.
- **Padrão:** `telefonia` e `disponibilidade` aceitos; os três de CFTV não. Sem registro, `aceitoEm`/`aceitoPor`
  são `null`.
- **`telefonia` é só sinal para as telas** (decisão de 30/09): aceito por padrão em todo agente, novo e existente.
  **Desligar não para nada do que a telefonia faz hoje** — coleta do USCall, MQTT, configurador, jobs e as partes do
  lote continuam iguais. O desligado só esconde a frente do menu (aqui e no NOC) e fica no manifesto. Um teste
  (`test_desligar_telefonia_nao_para_nada_da_telefonia`) quebra se algum código de telefonia passar a consultar
  os módulos.
- **Manifesto:** `modulos: [{ nome, versao, homologado, aceito, aceitoEm, aceitoPor }]`, todos os da versão, na
  ordem do catálogo. `aceitoEm` em UTC com `Z`; `aceitoPor` é `local:<usuário>` ou `noc:<email>`. Mudou o aceite →
  corpo novo → sha256 novo → o NOC pede o manifesto no heartbeat seguinte. Regravar o mesmo valor não muda nada.
- **Vale a última mudança**, venha da tela local ou do NOC.
- **Verbo `definir_modulos`** (`ESCRITA_REVERSIVEL`, está em `acoes`): `{ de: [{nome, aceito}], para: [{nome,
  aceito}] }`.
  - `de` é a lista inteira como o manifesto mostrou (chaves a mais, como `versao`, são ignoradas), conferida por
    `(nome, aceito)`: diferente → `LISTA_MUDOU` com `atual` (a lista na forma do manifesto), sem backup.
  - `para`: módulo fora do catálogo → `VALOR_INVALIDO` com `indice`; `aceito` que não é booleano ou nome repetido
    também. **Módulo ausente do `para` fica como está.**
  - Backup antes, confere o `de` de novo na transação, grava, relê. Resultado: `{ backup, modulos: [ … na forma do
    manifesto ] }`.
- **Módulo desligado não roda.** As verificações dele ficam guardadas com `estado: "pausada"` (zeradas: sem
  `ultimaEm`, `ultimoValor`, `ultimoErro`), sem amostra e sem evento, e não contam para o estado do equipamento.
  Religado, voltam de `desconhecido` e rodam na rodada seguinte. O job confere o aceite também na hora de rodar.
- **`definir_equipamentos` com verificação de módulo não aceito → `VALOR_INVALIDO`** (`"módulo cftv.hikvision não
  aceito neste agente."`, com `indice` e `verificacao`) **quando a verificação nasce ou muda de medida**. A que já
  existia e vem igual passa e continua pausada — senão desligar um módulo travaria qualquer edição da lista até o
  NOC apagar as verificações dele.
- **Tela local** (`/system/noc`, seção **Módulos**): uma chave por módulo com nome amigável, versão, "não
  homologado" quando for o caso e quem ligou/desligou e quando. Só admin troca (`PUT /api/noc/modulos/{nome}` com
  `{ aceito }` e CSRF; `GET /api/noc/modulos` para qualquer usuário, com `pode_editar`). Grava
  `aceitoPor = "local:<usuário>"`. O menu em árvore segue os módulos (item 18) e também tem a entrada **Sistema →
  Módulos** (`/system/modulos`), com a mesma seção.

### 26 — A credencial de monitoria e o `cftv` no retrato

`domain/equipamentos/lista.py` · `jobs/monitor_equipamentos.py` · migration `0016_cftv` · **CONTRATO §13.9** ·
✅ **feito (30/09)**

- **Migration `0016_cftv`**, repetível como a 0015: `equipamento_credenciais` (tipo, usuário, segredo cifrado,
  impressão) e `equipamento_cftv` (a última leitura de cada gravador, para os eventos saírem por diferença).
- **Verificação `cftv`** só em equipamento `gravador`, uma por equipamento: `parametros: { adaptador, esquema,
  porta }` guardados com os padrões (`esquema` `http` — `https` no UniFi —, porta 80/443 pelo esquema).
- **Credencial:** cada item do `para` pode levar `credenciais: [{ tipo, usuario, segredo }]`, com `tipo` ∈ `HTTP ·
  API · ONVIF · SNMP_V2C · SNMP_V3 · SSH · WINRM · REDFISH` (ADR 0037 do NOC), um de cada. Intelbras e Hikvision
  usam `HTTP`; UniFi usa `API`.
  - **`credenciais` ausente (ou `null`) mantém as guardadas; `[]` apaga** — a regra do lote: parte ausente é "não
    mudou". O `de` não leva credencial (se vier, é ignorada).
  - O segredo é gravado **cifrado com a `SecretBox`** (`enc:v1:`). Instalação sem `APP_SECRET_KEY` utilizável
    recusa a credencial (`VALOR_INVALIDO`) em vez de gravar em claro.
  - **O segredo nunca sai:** o retrato leva `credenciais: [{ tipo, usuario, impressao }]` (12 primeiros hex do
    sha256 do segredo); o pedido guardado em `noc_tarefas` tem `segredo` trocado por `***`; recusa, resultado e log
    não o repetem. Um teste varre resultado, lote, pedido e resultado guardados, `system_logs` e a saída do
    processo.
  - **Credencial nova zera a verificação `cftv`** do equipamento (o "senha recusada" de antes falava da velha).
- **O retrato** leva, em todo equipamento, `credenciais` (lista, vazia quando não há) e `cftv` (`null` sem leitura):
  `{ lidoEm, canais: [{ numero, nome, video: ok|sem_video|desconhecido, gravando: true|false|null }], discos: [{
  numero, estado: ok|defeito|cheio|ausente, totalGb, livreGb }], horaDoGravador, desvioS, diasGuardados }`, horas
  em UTC sem fuso, GB decimais com uma casa. `desvioS` = hora do gravador − hora desta máquina.
- **"Só quando muda"** ignora `lidoEm`, `horaDoGravador` e `desvioS` (entra só se cruzou 120 s) e mede `livreGb`
  em faixas de 1% do total — senão um disco gravando mudaria o retrato a cada leitura.
- **`ok`** quando leu e não achou problema. Problema: canal sem vídeo, canal que não grava, disco com defeito ou
  cheio, gravador sem nenhum disco, hora a mais de 120 s. `ultimoErro` junta todos (`"canal 2 sem vídeo; disco 1
  com defeito"`), ou diz por que não leu (`"senha recusada"`, `"sem credencial (HTTP)"`, `"HTTP 200 com a resposta
  vazia em …"`). A queda para `falha` segue a máquina do item 19 (`tentativasParaCair`) e o equipamento fica
  `degradado` se ainda responde à verificação principal.
- **Eventos `cftv.*`**, pela trilha de `eventosDeEquipamento`, com `verificacao` = a verificação cftv, na **hora da
  leitura** (não esperam as N falhas — é o fato do canal ou do disco), só na transição:

  | Tipo | `de` → `para` | `detalhe` |
  |---|---|---|
  | `cftv.canal_sem_video` | vídeo anterior (`ok`/`desconhecido`) → `sem_video` | `canal 2 (CAM 2) sem vídeo` |
  | `cftv.canal_voltou` | `sem_video` → `ok` | `canal 2 (CAM 2) voltou` |
  | `cftv.parou_de_gravar` | `gravando`/`desconhecido` → `parado` | `canal 4 (CAM 4) parou de gravar` |
  | `cftv.voltou_a_gravar` | `parado` → `gravando` | `canal 4 (CAM 4) voltou a gravar` |
  | `cftv.disco_com_defeito` | estado anterior → `defeito` ou `cheio` | `disco 1 com defeito` / `disco 1 cheio` |
  | `cftv.disco_normalizou` | `defeito`/`cheio` → o novo estado | `disco 1 ok` |
  | `cftv.hora_errada` | `certa`/`desconhecida` → `errada` | `hora do gravador 600 s atrasada (-600 s)` |
  | `cftv.hora_certa` | `errada` → `certa` | idem |

  A primeira leitura só gera evento de problema (voltar sem ter ido não é notícia). Leitura que falhou não apaga a
  anterior nem gera evento de canal/disco.
- **`verificar_equipamento`** devolve, na verificação `cftv`, também `cftv` (a leitura, na forma do retrato); a
  pausada volta `ok: false` com `"pausada: módulo … não aceito neste agente"` sem rodar.

### 27 — Serviços do ambiente: telefone, DVR e câmeras (NOC 1.4.0)

`domain/extension_configurator/servicos.py` · `domain/equipamentos/planilha_cftv.py` · migration
`0017_ambiente_servicos` · **CONTRATO §13.11** · capacidade `equipamentos.ambiente` · ✅ **feito (09/10)**, versão
proposta **2.17.0**

O ambiente deixa de ser só "um modelo de telefone": ele diz quais serviços estão ligados e cada serviço só aparece
quando ligado. Gravadores e câmeras são os equipamentos de sempre (item 18), agora com o ambiente a que pertencem.

- **Migration `0017_ambiente_servicos`**, repetível: `extension_environments.servicos` (JSON, padrão
  `["telefone"]` — os ambientes que já existem não mudam), `equipamentos.ambiente_id` (com índice), `canais` e
  `canal`. **Sem FK no `ambiente_id`**, de propósito: no SQLite a FK só entra recriando a tabela, e recriar
  `equipamentos` com `foreign_keys=ON` apaga em cascata verificações e credenciais. Apagar o ambiente zera o campo
  na aplicação. **`modelo_telefone` continua NOT NULL**: ambiente sem telefone grava `""` (mesmo motivo — mudar a
  nulidade é recriar a tabela).
- **Serviços** (`telefone`, `dvr`, `camera`; ordem fixa, pelo menos um):
  - desligar `telefone` com ramal cadastrado é **recusado** (409 na tela); ligar num ambiente sem modelo pede o
    modelo. Sem telefone, os pedidos do NOC por ambiente (planilha, config padrão, reaplicar) voltam
    `VALOR_INVALIDO`, e a planilha local de ramais responde 409;
  - desligar `dvr`/`camera` **não apaga nada**: as verificações dos gravadores/câmeras do ambiente ficam `pausada`
    (como módulo não aceito, item 25) e voltam de `desconhecido` ao religar.
- **Retrato** (`ambientes[]`): cada ambiente leva `servicos` (lista na ordem `telefone`, `dvr`, `camera`). Sem
  telefone, `modelo: null` e `secoes: []`. O manifesto não conta modelo `""` em `modelos[]`.
- **Manifesto:** `capacidades: ["equipamentos.ambiente"]` (lista de texto, no topo do corpo). O NOC só manda os
  campos novos a quem declara.
- **Equipamento** (vista, retrato e `de`): três chaves novas em todo item — `ambiente` (id do ambiente daqui, ou
  `null`), `canais` (gravador: quantos canais tem; `null`) e `canal` (câmera: o canal do gravador-pai; `null`).
- **`definir_equipamentos.para[]`** aceita as três, opcionais:
  - **ausente = mantém** (nulo, se o item é novo) — NOC antigo edita sem apagar o ambiente;
  - `ambiente` de um ambiente que não existe aqui → `VALOR_INVALIDO` com o índice;
  - `canais` só em `gravador`, `canal` só em `camera`, inteiros de 1 a 256 (ou `null`).
- **O `de` só compara essas chaves no item que as traz.** Item do `de` sem `ambiente`/`canais`/`canal` confere o
  resto campo a campo, como antes — sem laço de `LISTA_MUDOU` entre versões. O "alterados" do resultado segue a
  mesma regra.
- **A tela do ambiente** tem os chips Telefone · DVR · Câmeras e uma aba por serviço ligado. DVR e Câmeras são o
  mesmo componente de planilha (`PUT /api/extension-configurator/environments/{id}/equipamentos`, admin + CSRF),
  gravando pela mesma `validar_para`/`gravar` do NOC — só os gravadores e câmeras **daquele** ambiente; o resto da
  lista passa intacto. Colunas DVR: nome, IP, porta HTTP (vai na verificação `cftv`), porta RTSP (verificação `tcp`
  de ref `rtsp`; vazia = sem), adaptador (só os módulos `cftv.*` aceitos), modelo, usuário, senha (credencial
  `HTTP`, cifrada; **nunca volta** — em branco mantém), nº de canais. Câmeras: nome, IP, DVR do ambiente
  (`paiRef`), canal, fabricante, modelo. Ref local `mw_<hex>`. Verificação que o NOC pôs a mais fica como está.
  **Nada aqui escreve no DVR nem na câmera.**

### 28 — Chamadas dos ramais: o relatório de chamadas de teste da instalação da loja

`domain/noc/executor.py` (`_chamadas_dos_ramais`) · `core/models.py::ExtensionCall` · **NOC: Instalação da loja** ·
✅ **feito (27/10)**, versão **2.19.1**

Na ativação de uma loja o técnico liga de cada ramal novo para um número de teste (`5`, `800`, a URA
`ATIVA_LOJA_NOVA`…). O NOC monta o "Relatório de Chamadas de Teste" com as chamadas que o coletor MQTT já
reconstrói aqui em `extension_calls` (`domain/mqtt/calls.py`, uma linha por **perna**: numa ligação interna os
dois ramais aparecem).

| Verbo | Raio | Pedido |
|---|---|---|
| `chamadas_dos_ramais` | `LEITURA` | `{ ramais: string[], desde: ISO-8601, ate: ISO-8601, limite?: int }` |

- **Declaração:** está em `executor.ACOES` e, por isso, em `acoes` do manifesto — como toda leitura, sem capacidade
  à parte e sem aprovação. Só lê `extension_calls`: não cria, não fecha e não reconstrói chamada.
- **Pedido** (fora de forma → `ok: false`, `naoSuportado: true`, `resultado: { recusa: "VALOR_INVALIDO" }` e o
  motivo em `erro`; campo a mais ou faltando é recusado antes, como em todo verbo):
  - `ramais`: lista de 1 a 500 textos na forma de ramal do NOC (`[0-9A-Za-z*#_.-]`, até 32);
  - `desde` e `ate`: data e hora ISO-8601, as **duas pontas incluídas**, `desde <= ate`. Com fuso (`Z`, `-03:00`) é
    convertido para UTC; **sem fuso é tomado como UTC** (a convenção das horas do lote);
  - `limite`: inteiro de 1 a 5000, padrão 2000.
- **Que ramal casa.** `extension_calls.ramal` é o campo `ramal` do payload do PBX — o **número** que o USCall e o
  monitor mostram (`27611`), não o usuário SIP da planilha, que em vários clientes leva o prefixo do servidor
  (`assaisp01-27611`; ver o nome visível no item 13). O NOC pode mandar qualquer um dos dois: cada item casa **como
  veio** e, se tiver `-`, **também pelo que vem depois do último `-`** (`assaisp01-27611` acha `27611`). O `ramal`
  do resultado é o gravado aqui; o NOC aplica a mesma regra do sufixo para ligar a chamada ao item que pediu.
- **Resultado:** `{ chamadas: [...], cortado, coletorMqtt }`.
  - cada chamada: `{ ramal, direcao, numero, uniqueid, inicio, atendidaEm, fimEm, toqueS, conversaS, resultado }`,
    em ordem de `inicio` (crescente). Horas em **UTC com `Z`** (`2026-10-27T13:05:00Z`); `null` quando não houve
    (não atendida, ainda em curso). `direcao`: `entrante` · `sainte` · `desconhecida`. `resultado`: `atendida` ·
    `perdida` (tocou e ninguém atendeu) · `nao_atendida` (discou e ninguém atendeu) · `indeterminada` · `em_curso`.
    `numero` é o outro lado como o PBX publicou (na saída, o número discado; na ligação interna, o chamador entra
    sem número);
  - `cortado: true` = havia mais chamadas no período do que o `limite`; o NOC estreita o período ou sobe o limite;
  - `coletorMqtt`: há broker MQTT **ligado** neste middleware (`mqtt_brokers.enabled`, a mesma regra do
    `coletor[]` do item 12). `false` = este cliente não tem coletor: lista vazia **não** quer dizer "nenhuma
    chamada" — o NOC diz "cliente sem MQTT, anexar o relatório". Com `true` e lista vazia, a hora a hora do
    coletor (`mensagensPorHora[]`, item 12) diz se ele estava ouvindo no período.

### 29 — Saúde do servidor USCall: receber o uscdiag e mandar no lote

`api/uscdiag.py` · `domain/equipamentos/uscdiag.py` · migration `0020_uscdiag` · **NOC: equipamento servidor,
verificação `uscdiag`** · 🟢 **feito no local (07/12)**, branch `feat/uscdiag-saude`, linha paralela, sem push · ADR 0012 ·
contrato: NOC §16

| O quê | Como ficou |
|---|---|
| Cadastro | `definir_equipamentos` aceita `{ tipo: "uscdiag", parametros: {} }` só em equipamento `servidor`, no máximo uma (`lista._verificacoes`) |
| Manifesto | módulo `{ nome: "uscall.saude", versao: 1, homologado: false }`, **desligado por padrão** (como os de CFTV: ligar é escolha) |
| Enrolar | botão "Gerar URL do uscdiag" na tela do equipamento → `http://<ip>:<porta>/uscdiag/XXXX-XXXX` (Crockford, 8, um uso, 7 dias; gerar outro apaga o anterior); `POST /api/uscdiag/v1/enrolar` → `201`/`404`/`429` (5 por minuto por IP)/`400` (forma)/`413`. Só o hash do código e da chave fica guardado. Re-enrolar a verificação substitui a fonte; o MESMO pedido repetido (201 perdido) dá 201 de novo |
| Receber | `POST /api/uscdiag/v1/resumo`, Bearer = chave da fonte: `202`/`400 {erro, campo}` sem guardar/`401`/`413`/`429` (1 resumo a cada 10 s por fonte, salvo com evento). **Só evento** (`amostras: 0`, `m: {}`) guarda só os eventos e não conta na taxa. O mesmo minuto reenviado não duplica (único em `fonte, minuto`); eventos idempotentes por `(fonte, id)` |
| Estado | não é sondada: `uscdiag.avaliar` — gatilho aberto = `falha` com o gatilho em `ultimoErro`; 5 min sem resumo = `falha` `uscdiag_calado`; resumo nos últimos 3 min e sem gatilho = `ok`; entre 3 e 5 min mantém. Muda na primeira falha. Nunca `fora` (`estados.estado_do_equipamento`); `ultimoValor` = CPU máxima do último minuto (%), também na falha. O recebimento avalia na hora (`avaliar_uscdiag_agora`); o job de equipamentos pega o calado |
| Lote | `amostrasDeSaude` por cursor (`amostrasSaude`, até 2.000, `minuto` com `Z`, `m` como veio); eventos `uscdiag.<tipo>` em `eventosDeEquipamento` com o `detalhe` como veio e a chave nova `uscdiag` = o evento inteiro como veio; `fontesUscdiag[]` só quando muda (o `vistoEm` não conta; de segurança a cada 15 min) |
| Poda | na das 00:30: resumo entregue há 48 h; o não entregue segue a retenção do ping; idempotência de eventos 48 h; código usado ou vencido há 1 dia |
| Módulo desligado | a verificação fica `pausada`; o POST é aceito (202, `pausada: true`), anota o contato e descarta |

**Como testar:** `pytest tests/api/test_uscdiag.py` (41 casos: enrolar, resumo, taxa, idempotência, estado, lote, poda,
cadastro, manifesto, tela, migration). À mão, com o middleware de teste: ligar o módulo em Sistema → Módulos, cadastrar
pelo NOC um servidor com a verificação `uscdiag`, gerar a URL na tela do equipamento, e no servidor
`MIDDLEWARE_URL="<url>"` em `/etc/uscdiag.conf` + `systemctl restart uscdiag`. Sem uscdiag à mão:
`curl -X POST http://<ip>:8080/api/uscdiag/v1/enrolar -H 'Content-Type: application/json' -d '{"codigo":"XXXXXXXX","fonte":"ud_0123456789abcdef","chave":"<64 hex>","hostname":"APP-01","versao":"1.4.0"}'`
e depois o resumo do §16.2 com `Authorization: Bearer <a mesma chave>`.

**Visto em 07/12:** a tela, renderizada no Chrome headless (Playwright) contra uma instância isolada na porta 8097 com
banco próprio: "aguardando enrolamento" → URL gerada (IP padrão = interface da rota padrão) → enrolar e resumo por
`curl` (201, 202, 400 com campo, 401) → "ligado em APP-01 · 1.4.0", gatilho aberto e CPU 19% na verificação.
**Não verificado:** o `.run` Linux com este código (a descoberta de interface pelo `ip -4 addr` só roda lá); a prova
com o uscdiag real do lab (172.21.210.2) — por isso `homologado: false`; o botão Copiar sem HTTPS num navegador real
(o caminho de reserva é `execCommand('copy')`).

## Resumo por fase

| Fase | O que este repositório entrega |
|---|---|
| **0** ✅ | enrolamento (1) · manifesto publicado (4) · heartbeat — **v2.13.0** |
| **1** ✅ | telemetria por cursor com `Idempotency-Key` e gzip (5, 6, 7) · **mTLS adiantado da Fase 6** — **v2.13.0** |
| **2** ✅ | laço de long-poll (2) · executor com idempotência (3) — **v2.13.0** |
| **3** ✅ | backup diário que roda (9) · `set_ip` fora do remoto, com teste (10) — **v2.13.0** |
| **6** | `publish` no cliente MQTT (8) · ~~mTLS~~ (feito na Fase 1) |
| **I3 do NOC** ✅ | retrato de `ambientes[]` com `id` e lista branca (11) · estado do coletor MQTT (12) — 2026-09-17, no lote de telemetria |
| **I5 do NOC** | edição central com conferência do `de` e releitura (13) |
| **Atualização** | a versão desejada do NOC instalada sozinha, na janela ou na hora, com volta automática (16) — 2026-09-25 |
| **Túnel** | acesso web a equipamento da LAN e a USCall cadastrado, com a conexão saindo daqui (14) — 2026-09-25 |
| **Telemetria leve** | retrato só quando muda, sem retrato repetido na fila, chave estável na retentativa (15) |
| **Expansão · Plano 0** ✅ | cadastro de equipamento (18) · sondas de porta e página, job de disponibilidade (19) · partes novas do lote e `modulos` (20) · dois verbos (21) — 2026-09-30, linha paralela, só local |
| **Expansão · Plano 1** ✅ | CFTV por adaptador, com simuladores (23) · módulos aceitos e `telefonia` como sinal (25) · credencial de monitoria e `cftv` no retrato (26) — 2026-09-30, linha paralela, só local |
| **Expansão · Planos 2 e 3** | rede por SNMP (22) · servidores (24) |
| **NOC 1.4.0** ✅ | serviços do ambiente, DVR e câmeras por ambiente, `equipamentos.ambiente` (27) — 2026-10-09, versão proposta 2.17.0 |
| **Instalação da loja** ✅ | verbo `chamadas_dos_ramais`, o relatório de chamadas de teste (28) — 2026-10-27, 2.19.1 |

---

## 🔗 Relacionado

- `WEBHOOK_ARQUITETURA.md` — a *arquitetura D* descrita ali (pull com outbox e
  cursor) é exatamente este canal, e as recomendações de gzip, `Idempotency-Key`,
  ack em 202 e `Retry-After` continuam valendo
- `TELAS.md` — as telas deste app; o enrolamento ficou em página própria, `/system/noc`
- `RUNBOOK.md` · `INSTALACAO.md`
- `C:\Projetos\noc-workconnect\docs\CONTRATO-DO-AGENTE.md` — o outro lado do canal
- `C:\Projetos\noc-workconnect\docs\CATALOGO-DE-TAREFAS.md` — o enum fechado e os raios
