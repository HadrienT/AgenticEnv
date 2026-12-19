# WP09 — `qmharness` : harnais de non-régression numérique

> **Contexte** : `AgenticEnv` est un atelier agentique dont le produit cible est le
> repo C++ `quant-modeling` (pricing de dérivés : ~26 instruments, 8 modèles, moteurs
> Analytic/MC/PDE/Tree, Monte Carlo avancé — Sobol RQMC, pont brownien, variables de
> contrôle, Monte Carlo conditionnel). Le repo expose déjà un module Python via
> **pybind11** (`quantmodeling`).
>
> **Aucun moteur de pricing n'est réimplémenté ici.** L'oracle numérique, c'est la
> bibliothèque C++ elle-même, plus des références externes indépendantes.

**Fichiers à lire** : ce fichier · [10-TARGET-REPO.md](../10-TARGET-REPO.md) §2 et §3 ·
[08-TESTING.md](../08-TESTING.md) §3 · [03-INTERFACES.md](../03-INTERFACES.md) §6

**Dépend de** : WP02 (build), WP01. **Bloque** : rien.

---

## 1. Problème à résoudre

> Le mode d'échec le plus grave d'un agent autonome sur une bibliothèque de pricing
> n'est pas de casser le build. C'est de **déplacer un prix sans que personne ne le
> remarque**.

Un refactor de conventions de temps, une templatisation pour l'AAD, une optimisation
de noyau : chacun peut modifier un résultat de quatrième décimale sans casser un seul
test de compilation. Ce package rend ce déplacement **visible et bloquant**.

---

## 2. Approche

Piloter la bibliothèque C++ **par ses bindings pybind11 existants**, depuis Python.
Aucune duplication de logique financière.

```mermaid
graph LR
    Y["cas de test<br/>YAML versionnés"] --> R[qmharness runner]
    R -->|import quantmodeling| CPP["bibliothèque C++<br/>(build courant)"]
    CPP --> RES[résultats]
    RES --> CMP[comparateur]
    G["valeurs de référence<br/>versionnées"] --> CMP
    EXT["oracles externes<br/>(analytique, QuantLib)"] --> CMP
    CMP --> REP["rapport + verdict"]
    REP --> DB[(eval.*)]
```

---

## 3. Les cinq familles de vérification

### 3.1 Valeurs de référence (golden values)

Cas figés dans `benchmarks/golden/*.yaml` : entrées complètes, prix attendu,
tolérance, **source de la référence**.

| Règle |
|---|
| Une valeur de référence est vérifiée contre une source **externe indépendante** avant d'être figée. Ne jamais figer une valeur produite par le code qu'on teste. |
| Toute modification d'une valeur de référence exige une justification écrite et une validation humaine (règle R1 de [10-TARGET-REPO.md](../10-TARGET-REPO.md)). |
| Le fichier de références est versionné dans Git : le diff est la trace de l'impact. |

### 3.2 Cohérence inter-moteurs

Le repo possède déjà ces contrôles — mais dans `main.cpp`, en `std::cout`, sans
assertion. Ce package les transforme en verdicts.

| Comparaison | Tolérance |
|---|---|
| Analytic vs Monte Carlo | dans 3 erreurs-types MC |
| Analytic vs PDE vs Binomial vs Trinomial | tolérance relative par produit |
| MC pseudo-aléatoire vs Sobol RQMC | intervalles compatibles |
| Avec vs sans variable de contrôle | même espérance, variance réduite |
| Avec vs sans échantillonnage préférentiel | même espérance |
| CMC vs MC brut sur digitales et barrières | même espérance, variance réduite |

### 3.3 Invariants financiers

| Invariant |
|---|
| Parité call/put |
| Bornes de non-arbitrage |
| Parité barrière : in + out = vanille |
| Digitale = limite d'un call spread resserré |
| Monotonie en strike, en volatilité ; convexité en strike |
| Limites $\sigma \to 0$ et $T \to 0$ |
| Aller-retour volatilité implicite |
| Asiatique géométrique ≤ arithmétique (même paramètres) |

### 3.4 Convergence et propriétés statistiques

| Vérification |
|---|
| Erreur MC en $1/\sqrt{N}$ — **pente mesurée** sur échelle log-log |
| QMC : meilleur ordre de convergence que le pseudo-aléatoire |
| Ordre de convergence des schémas PDE et des arbres |
| Reproductibilité du flux PCG32 |
| Propriétés de Sobol : équidistribution des premières dimensions, effet du brouillage |
| Covariance du pont brownien conforme à la théorie |
| Couverture de l'intervalle de confiance : sur K répétitions, ~95 % contiennent la référence |

### 3.5 Greeks

| Vérification |
|---|
| Pathwise vs LRM vs différences finies vs analytique |
| **Futur AAD** : adjoint vs bump-and-revalue à nombres aléatoires communs vs pathwise — *le harnais de validation exigé par la Phase C* |
| Cohérence des erreurs-types rapportées |

---

## 4. Modes d'exécution

| Mode | Usage | Durée cible |
|---|---|---|
| `quick` | à chaque commit de l'agent : golden values + invariants, faible nombre de chemins | < 60 s |
| `standard` | avant fin de tâche : + cohérence inter-moteurs, + greeks | < 10 min |
| `full` | avant merge : + convergence, + statistiques, + tous les produits | illimité |

> Le mode `quick` doit être **assez rapide pour que l'agent l'exécute sans hésiter**.
> Un harnais qu'on n'exécute pas ne sert à rien.

---

## 5. Comparaison de deux builds

L'usage principal : « ce refactor a-t-il changé un prix ? »

```text
qm compare --baseline <ref git ou snapshot> --candidate HEAD
```

Sortie : pour chaque cas, prix baseline, prix candidat, écart absolu et relatif,
verdict. Les cas déplacés au-delà du bruit statistique sont listés en tête.

| Règle |
|---|
| Pour les cas déterministes (analytique, PDE, arbres), tout écart non nul est signalé. |
| Pour les cas Monte Carlo à graine fixée, tout écart non nul est signalé — le déterminisme est attendu. |
| Un écart attribué au « bruit MC » doit être justifié par un changement de graine ou de nombre de chemins, explicitement. |

---

## 6. Livrables

```text
packages/qmharness/
├── src/qmharness/
│   ├── schemas.py      # CaseSpec, CaseResult, ComparisonReport
│   ├── loader.py       # chargement des cas YAML
│   ├── driver.py       # pilotage du module pybind11 quantmodeling
│   ├── oracles/
│   │   ├── analytic.py # formules fermées indépendantes (référence croisée)
│   │   └── external.py # oracle externe optionnel, dépendance de test uniquement
│   ├── checks/
│   │   ├── golden.py
│   │   ├── cross_engine.py
│   │   ├── invariants.py
│   │   ├── convergence.py
│   │   ├── statistics.py
│   │   └── greeks.py
│   ├── compare.py      # baseline vs candidate
│   ├── report.py       # markdown + JSON
│   └── cli.py
└── tests/

packages/qmharness-mcp/
└── src/qmharness_mcp/tools/{run,compare,list_cases}.py

benchmarks/golden/*.yaml       # dans le repo cible, versionnés
```

---

## 7. Outils MCP

| Outil | Rôle | Timeout |
|---|---|---|
| `qm.run` | Exécute une famille de vérifications dans un mode donné | 1800 s |
| `qm.compare` | Compare deux builds sur l'ensemble des cas | 1800 s |
| `qm.list_cases` | Liste les cas disponibles, par produit et famille | 15 s |
| `qm.explain_failure` | Détail d'un cas échoué : entrées, attendu, obtenu, écart, diagnostic | 30 s |

`qm.explain_failure` est important : il évite que l'agent relance tout le harnais pour
comprendre un seul échec.

---

## 8. Contrainte d'environnement

| Règle |
|---|
| Le module `quantmodeling` importé est celui du **build courant de la sandbox**, jamais une version installée ailleurs. Le harnais vérifie et journalise le chemin et le hash du `.so`. |
| Le mode `full` et les mesures de temps ne sont fiables que si `llama-server` est au repos. L'outil vérifie et avertit. |
| Toute exécution enregistre : commit Git, preset de build, compilateur et version, options d'optimisation. Deux résultats ne sont comparables que si ces éléments concordent — `qm.compare` refuse sinon. |

---

## 9. Évaluation du RAG et de l'agent (secondaire)

Conservé de la spécification initiale, mais **de priorité inférieure** au harnais
numérique. À traiter après que WP02, WP03 et §3 ci-dessus soient opérationnels.

| Axe | Mesure |
|---|---|
| Retrieval | recall@k, precision, MRR, NDCG, exactitude des citations |
| Gain du RAG | même suite avec `retrieval_enabled` à `false` puis `true` |
| Agent | sélection d'outil, auto-correction, gestion d'erreur, exactitude de la contribution produite |

Les jeux de questions portent sur **ce projet** : conventions de décompte des jours,
génération d'échéanciers, AAD sur Monte Carlo, lissage des payoffs discontinus,
propriétés de Sobol — pas sur la finance quantitative en général.

Migration `migrations/0004_schema_eval.sql` conservée pour la persistance des runs.

---

## 10. Tests du package

| Test | Attendu |
|---|---|
| Chargement de cas | cas malformé ⇒ `ValidationError` explicite, jamais ignoré |
| Comparaison | écart correctement calculé, absolu et relatif |
| Détection de régression | une valeur volontairement déplacée est détectée |
| Refus de comparaison | builds de compilateurs ou presets différents ⇒ refus explicite |
| Détermination du `.so` | le module chargé est bien celui du build courant |
| Déterminisme | deux exécutions identiques ⇒ mêmes résultats |
| Aucun effet de bord | le harnais ne modifie jamais le repo cible |

---

## 11. Critères d'acceptation

- [ ] Le harnais pilote la bibliothèque C++ réelle via les bindings existants.
- [ ] Les cinq familles de vérification (§3) sont implémentées.
- [ ] Mode `quick` sous 60 s.
- [ ] `qm.compare` détecte un déplacement de prix volontairement introduit.
- [ ] Refus de comparer deux builds non comparables.
- [ ] Rapport markdown + JSON, résultats persistés.
- [ ] Aucune formule de pricing réimplémentée hors `oracles/analytic.py`, dont chaque formule cite sa source.
- [ ] `mypy --strict` passe.

---

## 12. Piège principal

> **Le harnais ne doit jamais devenir une seconde implémentation du pricing.**

`oracles/analytic.py` se limite à des formules fermées élémentaires servant de
référence croisée indépendante. Dès qu'on est tenté d'y implémenter un modèle, c'est
que le test appartient au repo C++, pas ici.

---

## 13. Production cases (2026-12-01)

The checks above call the module's functions one by one. The site does not: a
Price-page request goes through `api/app/pricing_service.price_scripted_product`,
which renders a library product (`api/app/product_library/*.qms`) from its terms,
starts it today, picks the model's steps a year, prices Heston by a QE run beside an
Euler risks run, uses multilevel Monte Carlo under local vol, steps on the market's
forward curve, and runs on the GPU. A case with `method: production` checks that
path.

**What is production.** The request is the Price page's own body for the product
and model (`api/app/page_requests.json`), sent to `price_scripted_product` in the
target's interpreter (`qmharness/production_adapter.py`, loaded by the worker). Only
the market is the case's: the adapter replaces the two functions that read the
database (`market_snapshot.local_vol_market`, `stochastic_vol.calibrate`) with a
flat market -- spot, rate and dividend as a flat forward curve (the shape
`QM_OPTION_DATA=chain_iv` gives the models), a flat local vol, Heston parameters,
SLV leverage 1. Black-Scholes runs on typed inputs. The worker loads the built
extension by its path: `import quantmodeling` would go through the editable-install
finder, which recompiles when the sources moved.

**References.** Never a price from quant-modeling. The contract's dates are the
target's (they are terms, not prices); prices come from:

| Cases | Reference |
|---|---|
| European call, put, digital under Heston and SLV | the exact Heston prices of Choi & Kwok (2023, arXiv 2301.02800, Table 1: Andersen's cases I and II, Broadie-Kaya, Lewis case IV), and Andersen's closed form (Prop. 3, `oracles.analytic.heston_call_price`) at the contract's own maturity |
| Europeans, digital, down-and-in put, up-and-out call, floating lookback, under BS, local vol, Heston (xi = 1e-3) and SLV | Black-Scholes closed forms (Hull); for what is observed at the contract's closes, a backward quadrature of the exact Black-Scholes density between those dates (`benchmarks/golden/tools/production_references.py`), checked against the continuous formulas and the Broadie-Glasserman-Kou correction |
| American put (weekly exercise, LSM) | Longstaff & Schwartz (2001), Table 1, as the Bermudan on the contract's 52 dates by the same quadrature, with the paper's measured LSM gap as tolerance |

A case slower than the run's per-call timeout carries its own `timeout_s` (seconds for one
call on an idle machine), with its measured cost in a comment: Andersen's two SLV cases, 300 s
each (issue #114). It only raises the run's timeout, and grows with the machine's load up to
`modes.standard_max_seconds`. A result's `cause` says why it failed: `check` (a wrong price, a
broken invariant), `timeout` (no price within the budget) or `engine` (a crash, a refused
call); the summary counts the timeouts among the failures (`summary.timeout`).

`tolerance.std_errors` adds that many of the engine's standard errors to `abs`;
`family_params.maturity_years` fails a case whose rendered dates moved ("the
contract changed") rather than reporting a price move. Slow cases carry
`mode: standard`; `quick` keeps one case per model and product family, and
Andersen's case I, the one a lost QE scheme moves (+10 standard errors under Euler,
where the one-year cases stay in the noise).

The cases are written by the generator, run with the target's interpreter (numpy,
scipy):

```text
~/quant-modeling/.venv/bin/python -I benchmarks/golden/tools/production_references.py ~/quant-modeling
```

**On §12.** Heston's closed form and the quadrature are more than the elementary
formulas §12 allows. They stay within its intent: no check calls them at run time
(the quadrature lives only in the generator, the YAML holds numbers), each is
validated against published numbers before it prices anything, and neither re-does
what the site does (no Monte Carlo, no script engine, no calibration). A reference
that would need one of those belongs in quant-modeling's own tests.

**Calibrations.** A case whose market is an option chain
(`inputs.market.chain_file`, a JSON under `benchmarks/golden/markets/`) replaces
only the database reads (`db.options_chain_iv*`, `db.price_on_or_before`): the site
then cleans the chain, fits its eSSVI surface and Dupire grid, fits Heston to that
surface and SLV's leverage by particles, exactly as on SPY. The chains are generated
from Heston markets of the literature at their exact prices: Cui, del Baño Rollin &
Germano (2017), whose Table 1 set is the one a calibration must recover (Feller
holds), and Broadie & Kaya's S&P 500 fit (Feller violated). Every calibrated model
must reprice the chain's options within a tenth of a vol point (times the vega) plus
the noise, and the Heston fit must recover the generating parameters (5 %, rho
within 0.05, fit error under a quarter of a vol point). Other keys of `expected`
(`heston.kappa`, ...) are checked against `tolerance.<key>`.

Measured on the 2026-12-01 module: Heston recovered to 1 % (kappa 2.97 for 3, rho
-0.783 for -0.80; fit error 0.02 vol points); local vol and Heston reprice within
the noise; SLV prices 0.04 to 0.05 vol points low across strikes and maturities (up
to 6.7 standard errors, inside the tenth of a point): a small, systematic bias of
the particle leverage, worth knowing, not a failure. Two simulated regressions are
caught: a local-vol grid 2 % too high fails all ten local-vol and SLV cases; Heston
targets placed on forwards without the carry fail three of the five Heston cases
on price, while the recovered parameters stay within 5 % -- the repricing, not the
parameters, is what guards a calibration.

**Not covered yet**: the arithmetic Asian (no exact reference on monthly calendar
fixings), several underlyings, Hull-White and rough Bergomi, and real chains (the
cleaning of stale or crossed quotes, American de-Americanization at ingestion).
