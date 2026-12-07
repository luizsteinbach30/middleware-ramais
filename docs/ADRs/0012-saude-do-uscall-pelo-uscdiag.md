# ADR-0012 — Receber a saúde do servidor USCall do uscdiag e levar ao NOC

Data: 2026-12-07 · Status: implementada no local (branch `feat/uscdiag-saude`, sem push), à espera do dono · Par: ADR 0068 do NOC ·
Contrato: `noc-workconnect/docs/CONTRATO-DO-AGENTE.md` §16 · Item: AGENTE-NOC 29

## Contexto

O uscdiag é um vigia só leitura que roda dentro do servidor USCall (bash + gawk, 0,96% de um núcleo) e mede a cada
5 s o que antecede o travamento: CPU por serviço, fila, taskprocessors, AMI, php-fpm, PJSIP, ping. O dono (07/12)
quer isso no NOC, **pelo middleware**, para ver o problema chegando. Aprovou a exceção ao Plano 3 da expansão (agente
dentro do servidor) e mandou fazer em linha paralela, só local. O servidor do lab alcança o middleware da rede
(172.21.210.2:8080) direto, em 6 ms.

## Decisões

1. **Duas rotas novas, fora do login da UI:** `POST /api/uscdiag/v1/enrolar` (troca o código curto pela chave da
   fonte) e `POST /api/uscdiag/v1/resumo` (autenticada pela chave da fonte, Bearer). Elas não leem, não listam e não
   executam nada. Corpo até 64 KB.
2. **Enrolamento por URL com código curto** (dono, 07/12: *"é uma conexão LAN, faça uma chave (curta) de enrol entre
   o uscdiag para o middleware; na .conf do uscdiag, um campo para pôr uma URL completa copiada de dentro do
   middleware, que já possua IP, porta e chave"*). Na tela do equipamento `servidor` com verificação `uscdiag`, o
   botão **"Gerar URL do uscdiag"** mostra `http://<ip>:<porta>/uscdiag/K7QM-4PXA`: código Crockford de 8 caracteres,
   um uso, 7 dias, ligado à verificação; gerar outro invalida o anterior. O IP é o da interface do middleware na rede
   do servidor (a pessoa escolhe quando houver mais de uma); a porta é a do serviço. Guarda-se o **hash** do código e
   o da chave da fonte. Enrolar de novo a mesma verificação substitui a fonte. Até 5 tentativas por minuto por IP.
3. **Três tabelas novas** (migration Alembic): `uscdiag_codigos` (hash do código, verificação, venceEm, usadoEm),
   `uscdiag_fontes` (fonte, hash da chave, hostname, versão, verificação, enroladoEm, vistoEm) e `uscdiag_resumos` (id = cursor do lote, fonte, minuto, corpo `m`, entregue). Eventos vão
   para a tabela de eventos de equipamento que já existe. Poda: 48 h do que já foi entregue, junto com a poda das
   00:30 (cuidado do `middleware_poda_e_migration`: índice na FK).
4. **O estado da verificação `uscdiag` é calculado aqui** (§16.4), pelo job de equipamentos que já roda: gatilho
   aberto = `falha`; 5 min calado = `falha` (`uscdiag_calado`), nunca `fora`.
5. **O lote ganha `amostrasDeSaude` por cursor** e o manifesto ganha o módulo `uscall.saude` (`homologado: false` até
   a prova no lab). Nada do que existe muda de forma.
6. **Nada é escrito no servidor USCall.** O middleware só recebe.
7. **Paridade Linux** (regra de release): o endpoint e a poda rodam iguais no `.run`; a prova de ponta a ponta usa o
   uscdiag do lab apontado para o middleware do lab.

## Consequências

- O técnico copia a URL da tela do middleware para o `MIDDLEWARE_URL` do `/etc/uscdiag.conf` e reinicia o serviço.
- Um servidor manda ~1.440 resumos por dia (~1 KB cada).
- A porta 8080 passa a receber de servidores da LAN uma rota sem sessão: limitar por tamanho, por taxa (1 por fonte a
  cada 10 s, salvo evento) e por forma; recusar corpo fora do contrato com `400` sem guardar.

## Como ficou no código (07/12) — o que a implementação decidiu além do texto acima

1. **Quatro tabelas, não três.** `uscdiag_eventos` guarda a idempotência `(fonte, id)` e o evento como veio. Sem
   ela, o reenvio da fila do uscdiag (que pode chegar fora de ordem) duplicaria evento ou exigiria mexer na
   `equipamento_eventos`, que é de todo equipamento. `uscdiag_resumos` não tem coluna `entregue`: entregue é
   `id <= cursor`, como nas outras séries. Índice em toda FK (teste da migration confere).
2. **`429` também no resumo**, para a taxa de 1 a cada 10 s (o contrato manda o uscdiag guardar na fila qualquer
   resposta fora de 202/400/401/413 — ele drena a fila no ritmo permitido). Enrolar com forma errada é `400`;
   código com forma errada é `404` (a mesma resposta de código inexistente).
3. **Só evento** (`amostras: 0`, `m: {}`, pedido do lado do uscdiag em 07/12): guarda os eventos, não grava resumo,
   não passa pela taxa nem conta nela. `amostras: 0` sem evento é `400` (vazio não é sucesso).
4. **O módulo `uscall.saude` nasce desligado**, como os de CFTV. Com ele desligado a verificação fica `pausada` e o
   POST é aceito e descartado (202 com `pausada: true`).
5. **O gatilho vale pelo evento mais novo (por `id`)** de cada gatilho; `vigia.iniciou` fecha os abertos antes dele.
   Os eventos `uscdiag.gatilho.*` levam `de`/`para` `fechado`/`aberto`; os outros vão com `de` e `para` vazios. O
   evento no lote ganha a chave `uscdiag` com o evento como veio (gatilho, captura, id) — campo novo, lido chave a chave.
6. **`fontesUscdiag` ignora o `vistoEm` no "mudou"** (senão iria todo minuto) e vai de segurança a cada 15 min, como
   o retrato de equipamentos.
7. **As interfaces** saem do nome da máquina, da rota padrão (UDP connect, sem pacote) e, no Linux, de `ip -4 -o addr`;
   o padrão é o IP pelo qual a pessoa abriu a tela, se for um deles. A porta é a do serviço (`APP_PORT`).
