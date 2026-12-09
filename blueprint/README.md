# Blueprint d'implémentation — index

> **2026-12-07:** the work packages of the autonomous agent (WP08, WP08b to WP08f, WP11, WP12,
> WP17) moved to [`agenticenv-agent`](https://github.com/HadrienT/agenticenv-agent), under
> `blueprint/wp/`, with the code they describe. Links to them from this folder now point there.

Ce dossier contient la **spécification d'implémentation détaillée** du projet.
Il est écrit pour être lu par des agents de code **sans contexte préalable**.

> **Distinction fondamentale**
>
> - **Le produit** = le repo C++ [`quant-modeling`](https://github.com/HadrienT/quant-modeling) :
>   bibliothèque de pricing de dérivés. C'est ce qu'on construit.
> - **L'atelier** = ce repo `AgenticEnv` : l'environnement agentique qui aide à le
>   construire. C'est un moyen, pas une fin.
>
> Voir [10-TARGET-REPO.md](10-TARGET-REPO.md) pour l'état des lieux et la feuille de
> route du produit.

`SYNTHESE-PROJET.md` (racine du repo) est le document de vision. **Il n'est pas
nécessaire de le lire pour implémenter.** Tout ce qui est nécessaire est ici.

---

## Règle de lecture

**Tout agent lit `00-PRIMER.md` en premier.** Ensuite, uniquement les fichiers
listés en tête de son work package.

---

## Documents transverses

| Fichier | Contenu | Lire si… |
|---|---|---|
| [00-PRIMER.md](00-PRIMER.md) | Contexte, décisions verrouillées, interdits | **toujours** |
| [01-ARCHITECTURE.md](01-ARCHITECTURE.md) | Composants, frontières, dependency graph, topologie runtime, ports | vous touchez à plusieurs composants |
| [02-REPOSITORY-TREE.md](02-REPOSITORY-TREE.md) | Arborescence complète + responsabilité fichier par fichier | vous créez des fichiers |
| [03-INTERFACES.md](03-INTERFACES.md) | Contrats inter-packages (signatures, aucun corps) | vous implémentez un package |
| [04-DATA-MODEL.md](04-DATA-MODEL.md) | Schémas PostgreSQL, ER, index, migrations | vous touchez la base |
| [05-SEQUENCES.md](05-SEQUENCES.md) | Diagrammes de séquence bout-en-bout | vous câblez deux composants |
| [06-CONFIG.md](06-CONFIG.md) | Référence de configuration, registre de modèles, changement de contexte | vous ajoutez un paramètre |
| [07-ERRORS-AND-LOGGING.md](07-ERRORS-AND-LOGGING.md) | Taxonomie d'erreurs, contrat de logging et d'observabilité | vous levez/attrapez une erreur |
| [08-TESTING.md](08-TESTING.md) | Stratégie de test, invariants, fixtures, CI | **toujours avant de coder** |
| [09-CONVENTIONS.md](09-CONVENTIONS.md) | Conventions de code, unités, nommage, Definition of Done | **toujours avant de coder** |
| [10-TARGET-REPO.md](10-TARGET-REPO.md) | **Le produit** : état des lieux de `quant-modeling`, écarts, feuille de route (dates, timelines, AAD) | vous travaillez sur le repo C++ |

---

## Work packages

Chaque WP est **autonome** : il rappelle son contexte, ses dépendances, ses
livrables, ses critères d'acceptation. Ils sont ordonnés par dépendance.

| WP | Titre | Dépend de | Parallélisable avec |
|---|---|---|---|
| [WP00](wp/WP00-infrastructure.md) | Infrastructure & runtime (llama.cpp, systemd, Docker, PostgreSQL, sandbox) | — | — |
| [WP01](wp/WP01-corelib.md) | `corelib` — noyau partagé (config, logging, erreurs, DB, unités) | — | WP00 |
| [WP02](wp/WP02-cpp-toolchain.md) | `cppdev` — toolchain C++ : build, tests, sanitizers, diagnostics condensés | WP00, WP01 | WP04 |
| [WP03](wp/WP03-code-intelligence.md) | `codeintel` — intelligence de code C++ (clangd) — **le plus critique** | WP02 | WP06 |
| [WP04](wp/WP04-kbase-ingestion.md) | `kbase.ingestion` — pipeline documentaire | WP01, WP00 | WP02 |
| [WP05](wp/WP05-kbase-retrieval.md) | `kbase.retrieval` — recherche hybride + reranking | WP04 | — |
| [WP06](wp/WP06-kbase-mcp.md) | `kbase_mcp` — exposition MCP du RAG | WP05 | WP03 |
| [WP07](wp/WP07-agentmem.md) | `agentmem` + `agentmem_mcp` — mémoire épisodique & procédurale | WP01 | WP05 |
| [WP08](wp/WP08-openhands-integration.md) | Intégration OpenHands, profils d'agents, MCP wiring, Git checkpoints | WP02, WP03, WP06 | — |
| [WP08b](wp/WP08b-openhands-sandbox.md) | `openhands_adapter` — phase 2 de WP08 : sandbox Docker via le SDK OpenHands | WP08 | WP09 |
| [WP08c](wp/WP08c-chat-client.md) | `openhands-bridge` + extension VS Code (`agenticenv-chat`) — client de chat interactif | WP08b | — |
| [WP08d](wp/WP08d-sandbox-working-copy.md) | L'agent développe sur une copie sandbox isolée ; application au repo à la demande (`apply_changes`) | WP08c | — |
| [WP08g](wp/WP08g-auto-apply.md) | Écriture automatique dans le repo à chaque fin de tour (abroge l'invariant de WP08d) | WP08d | — |
| [WP09](wp/WP09-numerical-harness.md) | `qmharness` — non-régression numérique via les bindings pybind11 existants | WP02 | WP08, WP08b |
| [WP10](wp/WP10-security-hardening.md) | Sécurisation du bridge et du sandbox | WP08g | WP11 |
| [WP11](wp/WP11-bridge-reliability.md) | Fiabilité du bridge : tours, annulation, erreurs | — | WP10 |
| [WP12](wp/WP12-agent-wiring.md) | Brancher l'agent : MCP, prompts, profils, garde-fous | WP10 | — |
| [WP13](wp/WP13-retrieval-quality.md) | Qualité de recherche de `kbase` | WP16 | WP11, WP15 |
| [WP14](wp/WP14-agentmem-activation.md) | Rendre `agentmem` utile | WP12, WP13 | — |
| [WP15](wp/WP15-target-alignment.md) | Aligner les outils C++ sur le vrai `quant-modeling` | — | WP11, WP13 |
| [WP16](wp/WP16-quality-and-ops.md) | CI, base de test, sauvegardes, ménage | — | tous |
| [WP17](wp/WP17-frontier-parity.md) | Viser le niveau Claude Code / Codex | WP11, WP12 | — |

> `wp/_archive/` contient trois WP abandonnés (moteur quant Python `quantlab` et son
> MCP, `evalkit`). Ils partaient du principe erroné qu'il fallait **réimplémenter** un
> moteur de pricing. Le moteur existe déjà : c'est `quant-modeling`. Conservés pour
> trace, **à ne pas implémenter**.

---

## Ordre d'exécution recommandé

```mermaid
graph LR
    WP00[WP00 Infra] --> WP01[WP01 corelib]
    WP00 --> WP02[WP02 cppdev]
    WP01 --> WP02
    WP02 --> WP03[WP03 codeintel]
    WP02 --> WP09[WP09 qmharness]
    WP01 --> WP04[WP04 kbase ingestion]
    WP01 --> WP07[WP07 agentmem]
    WP04 --> WP05[WP05 kbase retrieval]
    WP05 --> WP06[WP06 kbase-mcp]
    WP02 --> WP08[WP08 OpenHands]
    WP03 --> WP08
    WP06 --> WP08
    WP07 --> WP08
    WP08 --> WP08b[WP08b sandbox Docker]
    WP08b --> WP08c[WP08c chat client]
    WP08c --> WP08d[WP08d copie sandbox + apply]
```

**Chemin critique minimal pour être productif** : WP00 → WP02 → WP03 → WP08.
Avec ces quatre WP, l'agent peut déjà travailler utilement sur le repo C++.
WP09 vient juste après (filet de sécurité numérique). Le RAG (WP04–WP06) et la
mémoire (WP07) sont des accélérateurs, pas des prérequis.

---

## Ce que ce blueprint ne fait PAS

- Il ne contient **aucune implémentation**. Uniquement des signatures, schémas,
  contrats et diagrammes.
- Il ne fige pas les détails d'API tierces (OpenHands, MCP SDK, drivers NVIDIA).
  Les points marqués `[À CONFIRMER]` doivent être vérifiés dans la documentation
  officielle **au moment de l'implémentation**, jamais devinés.

---

## Correctif de périmètre — table de substitution

Une première version du blueprint prévoyait de **réimplémenter** un moteur de pricing
en Python (`quantlab`). C'était une erreur : le moteur existe déjà en C++.

Les documents transverses `01` à `09` contiennent encore des références résiduelles.
Appliquer mentalement cette substitution en les lisant :

| Ancien | Nouveau |
|---|---|
| `quantlab` (moteur Python) | **supprimé** — le moteur est `quant-modeling` en C++ |
| `quantlab_mcp`, outils `quant.*` | `cppdev` + `codeintel` + `qmharness` et leurs MCP |
| `evalkit` | `qmharness` (§9 traite l'évaluation RAG/agent) |
| profil `quant` (agents) | profil `cpp-dev` |
| `configs/quantlab.yaml` | `configs/cppdev.yaml` + `configs/qmharness.yaml` |
| port `8201` `mcp-quantlab` | `8201` `mcp-cppdev`, `8204` `mcp-codeintel`, `8205` `mcp-qmharness` |

**Restent valides sans changement** : `corelib`, `kbase`, `agentmem`, l'infrastructure,
la taxonomie d'erreurs, les conventions, le modèle de données, la stratégie de test
(hors §3 de `08-TESTING.md`, qui devient la responsabilité du repo C++).
