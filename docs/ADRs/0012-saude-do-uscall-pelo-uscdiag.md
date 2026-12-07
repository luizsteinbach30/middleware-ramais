# ADR-0012 — Receber a saúde do servidor USCall do uscdiag e levar ao NOC

Data: 2026-12-07 · Status: proposta (linha paralela, só local, até o dono mandar) · Par: ADR 0068 do NOC ·
Contrato: `noc-workconnect/docs/CONTRATO-DO-AGENTE.md` §16 · Item: AGENTE-NOC 29

## Contexto

O uscdiag é um vigia só leitura que roda dentro do servidor USCall (bash + gawk, 0,96% de um núcleo) e mede a cada
5 s o que antecede o travamento: CPU por serviço, fila, taskprocessors, AMI, php-fpm, PJSIP, ping. O dono (07/12)
quer isso no NOC, **pelo middleware**, para ver o problema chegando. Aprovou a exceção ao Plano 3 da expansão (agente
dentro do servidor) e mandou fazer em linha paralela, só local. O servidor do lab alcança o middleware da rede
(172.21.210.2:8080) direto, em 6 ms.

## Decisões

1. **Endpoint novo, fora do login da UI:** `POST /api/uscdiag/v1/resumo`, autenticado pela chave da fonte (Bearer).
   Ele não aceita nada além do resumo: não lê, não lista, não executa. Corpo até 64 KB.
2. **Primeiro contato vincula pelo IP, depois vale a chave** (§16.3): fonte nova fica pendente; é ligada à verificação
   `uscdiag` do equipamento cujo `host` é o IP de origem. Guarda-se o **hash** da chave (a chave fica só no servidor).
3. **Duas tabelas novas** (migration Alembic): `uscdiag_fontes` (fonte, hash da chave, ip, hostname, versão,
   verificação, vistoEm) e `uscdiag_resumos` (id = cursor do lote, fonte, minuto, corpo `m`, entregue). Eventos vão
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

- O técnico configura só `MIDDLEWARE_URL` no `/etc/uscdiag.conf`; a chave nasce sozinha na instalação do uscdiag.
- Um servidor manda ~1.440 resumos por dia (~1 KB cada).
- A porta 8080 passa a receber de servidores da LAN uma rota sem sessão: limitar por tamanho, por taxa (1 por fonte a
  cada 10 s, salvo evento) e por forma; recusar corpo fora do contrato com `400` sem guardar.
