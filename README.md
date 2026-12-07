# FRS Tactical Center

Painel web da **Federação de Ragdoll Soccer (FRS)**.

## Estado atual

Esta branch contém a primeira base visual navegável do Tactical Center. O conteúdo exibido é uma **prévia com dados inteiramente fictícios**. Não representa classificação, clubes, partidas ou atletas reais.

## Módulos planejados

- Visão geral e Control Room
- Competições e temporadas mensais
- Clubes e fluxo de aprovação institucional
- FRS ID e gestão de atletas
- FRS Match Lab
- Ghosty Tactics, Scout, Academy e Media
- FRS Market
- Tribunal / STJD
- Histórico e premiações

## Segurança antes de publicar

Este repositório está atualmente **público**. Portanto:

- Nunca coloque tokens Discord, chaves de API, senhas, cookies ou dados pessoais neste repositório.
- A interface estática não implementa autenticação real nem protege páginas por conta própria.
- O acesso staff-only deverá ser aplicado no servidor, com Discord OAuth, validação de cargos no backend e autorização em **todas** as rotas da API.
- Não confie em esconder botões ou páginas no navegador como controle de acesso.
- A integração com o FRS Official deverá usar API autenticada; segredos permanecem somente nas variáveis de ambiente do backend.
- Dados oficiais só devem aparecer depois da integração com banco de dados e controle de permissões.

## Estrutura inicial

- `index.html` — interface responsiva e navegação da prévia.
- `README.md` — documentação e requisitos de segurança.

## Próximas etapas técnicas

1. Definir backend e banco de dados persistente.
2. Implementar login Discord OAuth no servidor.
3. Mapear IDs de cargos Discord para permissões FRS.
4. Criar API autenticada para clubes, atletas, temporadas e partidas.
5. Conectar Ghosty com limites por cargo e canal.
6. Implementar logs de auditoria e testes de autorização.

**Não use dados reais nesta versão de demonstração.**
