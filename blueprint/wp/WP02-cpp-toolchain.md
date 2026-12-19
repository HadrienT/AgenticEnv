# WP02 — `cppdev` : toolchain C++ pour l'agent

> **Contexte** : `AgenticEnv` est un **atelier agentique** dont le produit cible est
> le repo C++ `quant-modeling` (bibliothèque de pricing de dérivés : ~26 instruments,
> 8 modèles, moteurs Analytic/MC/PDE/Tree, CMake + vcpkg + Eigen3 + GoogleTest,
> bindings pybind11, CI GitHub Actions).
>
> Un LLM local (llama.cpp, **32K de contexte**) pilote OpenHands, qui exécute le code
> dans une sandbox Docker. Ce work package donne à l'agent les moyens de
> **construire, tester, analyser et mesurer** ce repo C++ de façon fiable.
>
> **Ce package ne contient aucun code de pricing.** Le pricing, c'est le repo cible.

**Fichiers à lire** : ce fichier · [10-TARGET-REPO.md](../10-TARGET-REPO.md) §3 Phase A ·
[03-INTERFACES.md](../03-INTERFACES.md) §6 (contrat MCP) ·
[07-ERRORS-AND-LOGGING.md](../07-ERRORS-AND-LOGGING.md)

**Dépend de** : WP00 (Docker, sandbox), WP01 (`corelib`). **Bloque** : WP08, WP09.

---

## 1. Problème à résoudre

Un agent qui travaille sur un gros projet C++ échoue pour trois raisons récurrentes :

| Problème | Conséquence sans outillage |
|---|---|
| La compilation est lente et les erreurs sont verbeuses | l'agent brûle son contexte de 32K sur des traces de templates |
| Les erreurs C++ sont difficiles à lire | l'agent corrige la mauvaise ligne |
| Les échecs numériques sont silencieux | l'agent « répare » le build en cassant les prix |

L'outillage doit donc : **compiler vite**, **restituer des diagnostics structurés et
tronqués intelligemment**, et **échouer bruyamment sur la numérique**.

---

## 2. Livrables

```text
packages/cppdev/
├── pyproject.toml
├── src/cppdev/
│   ├── schemas.py        # BuildRequest/Report, TestRequest/Report, Diagnostic…
│   ├── errors.py
│   ├── project.py        # découverte du projet : presets, targets, build dir
│   ├── build.py          # configure / build, parsing des diagnostics
│   ├── test.py           # ctest / gtest, parsing des résultats
│   ├── analyze.py        # clang-tidy, cppcheck éventuel
│   ├── sanitize.py       # presets ASan / UBSan / TSan, parsing des rapports
│   ├── coverage.py       # llvm-cov / gcovr
│   ├── bench.py          # exécution + comparaison de benchmarks
│   ├── format.py         # clang-format --dry-run, pre-commit
│   └── diagnostics.py    # normalisation, dédup, troncature, priorisation
└── tests/

packages/cppdev-mcp/
└── src/cppdev_mcp/
    ├── server.py
    ├── schemas.py
    ├── policy.py
    └── tools/{build,test,analyze,sanitize,coverage,bench,format}.py

infra/docker/sandbox/Dockerfile   # étendu : toolchain C++ complète
```

### Toolchain à embarquer dans la sandbox

```text
gcc + clang (les deux : la divergence de diagnostics est un signal)
cmake, ninja, ccache
clangd, clang-tidy, clang-format
lld
gdb
lcov / gcovr / llvm-cov
vcpkg
python3 + pybind11 (pour les bindings du repo cible)
```

---

## 3. Catalogue d'outils MCP

| Outil | Rôle | Timeout |
|---|---|---|
| `cpp.configure` | `cmake --preset <p>`, génère `compile_commands.json` | 300 s |
| `cpp.build` | Build incrémental d'une cible, diagnostics structurés | 900 s |
| `cpp.test` | `ctest` / filtre gtest, résultats structurés | 900 s |
| `cpp.tidy` | `clang-tidy` sur un ensemble de fichiers | 600 s |
| `cpp.format_check` | `clang-format --dry-run` | 60 s |
| `cpp.sanitize` | Build+run sous ASan/UBSan, rapport structuré | 1800 s |
| `cpp.coverage` | Couverture, par fichier et par fonction | 1800 s |
| `cpp.bench` | Exécution de benchmarks + comparaison à une référence | 1800 s |
| `cpp.targets` | Liste des cibles, presets, état du build | 30 s |

| `cpp.affected` | quant-modeling's `scripts/test_affected.py`: the tests a change affects, as data (§14) | 7200 s |

The `cuda.*` tools (quant-modeling's GPU backend, issue #99) are described in §13.

---

## 4. Le point critique : la restitution des diagnostics

> C'est la valeur ajoutée principale de ce package. Une erreur de template C++ brute
> fait couramment 200 lignes. Dix erreurs saturent un contexte de 32K.

`diagnostics.py` doit produire :

```jsonc
{
  "ok": false,
  "data": {
    "summary": {"errors": 3, "warnings": 12, "first_error_file": "src/...cpp"},
    "diagnostics": [
      {
        "severity": "error",
        "file": "src/engines/mc/asian.cpp",
        "line": 142, "column": 18,
        "code": "no matching function",
        "message": "<message condensé, 1 à 3 lignes>",
        "template_trace_omitted": 47,
        "related": [{"file": "...", "line": 88, "note": "candidate declared here"}]
      }
    ],
    "truncated_diagnostics": 9
  }
}
```

| Règle de restitution |
|---|
| **La première erreur d'abord.** En C++ les erreurs suivantes sont souvent des conséquences. |
| Les traces d'instanciation de templates sont **repliées** ; leur nombre est indiqué. |
| Les diagnostics identiques répétés sur plusieurs unités de traduction sont **dédupliqués**. |
| Au-delà de N diagnostics (configurable), on tronque et on indique le nombre omis. |
| Les warnings ne noient jamais les erreurs : sections séparées. |
| Le chemin est **relatif au workspace**, jamais absolu host. |
| La sortie brute complète reste accessible via un `log_path` dans `meta`, que l'agent peut lire s'il le demande explicitement. |

**Même traitement pour les tests** : un `ASSERT_NEAR` qui échoue doit remonter
`{test, expected, actual, tolerance, delta}` structuré, pas 40 lignes de sortie gtest.

As implemented (issue #105): ctest's JUnit only says "Failed", so `cppdev/gtest_output.py` reads
the assertion in the test's own output: equality, comparison, near, boolean, exception and
`FAIL()` shapes, with `location` (`file:line`), `user_message` (the text streamed into the
assertion) and `more_failures`. A test killed by a signal counts as `crashed`. `cpp.test` also
returns each failed test's output (`failure_outputs`) within `test.max_failure_output_bytes`,
whole in `log_path`; past `test.max_listed_cases` tests, `cases` keeps the failed ones first.
Both bounds keep the result under the server's `max_result_bytes`, beyond which it is dropped.

---

## 5. Build : règles

| # | Règle |
|---|---|
| B1 | **`ccache` activé.** Un agent recompile des dizaines de fois ; sans cache, chaque itération coûte des minutes. |
| B2 | **Ninja** par défaut. |
| B3 | Build **incrémental** par défaut ; `clean` explicite uniquement sur demande. |
| B4 | `compile_commands.json` régénéré à chaque `configure` — c'est la source de WP03. |
| B5 | Presets nommés : `dev` (debug + warnings), `asan`, `ubsan`, `release`, `coverage`, `bench`. |
| B6 | Compilation d'une **cible unique** possible : recompiler tout pour tester un fichier est du gaspillage. |
| B7 | Parallélisme borné par configuration (ne pas saturer la machine qui sert aussi le LLM). |
| B8 | Timeout strict ; un build qui part en boucle est tué et rapporté. |

B7 as implemented (issue #97): `configs/cppdev.yaml` is loaded by `cppdev-mcp` at startup
(unknown keys rejected). `build.parallelism_max` caps `cmake --build --parallel` (the value
used when the caller names none), ctest `-j` and vcpkg's port builds during configure
(`VCPKG_MAX_CONCURRENCY`); `build.nice` runs configure, build and ctest under `nice -n`.
On the server: `-j 24`, `nice -n 15`. Without a preset, `cpp.build`, `cpp.test` and
`cpp.targets` use the first existing `build.preferred_build_dirs` entry (quant-modeling:
`build-cuda/`, which also holds the CPU tests). Every report states the `build_dir`, `jobs`
and `nice` it ran with.

---

## 6. Tests

| # | Règle |
|---|---|
| T1 | Filtrage gtest supporté (`--gtest_filter`) : exécuter un seul test est la boucle normale d'un agent. |
| T2 | Résultat structuré : nom, statut, durée, message d'assertion **parsé**. |
| T3 | Les tests numériques échoués remontent `expected`/`actual`/`tolerance`. |
| T4 | `cpp.test` ne modifie jamais le code. |
| T5 | Un test qui plante (segfault) est distingué d'un test qui échoue. |
| T6 | La graine et l'environnement sont journalisés : un test MC non déterministe doit être identifiable. |
| T7 | ctest `-j` defaults to `test.jobs_default` (16), capped by `build.parallelism_max`. Tests carrying a `test.serial_labels` label (`gpu`: the cards are shared with `llama-server`) always run in a pass of their own with `-j1`, whatever the caller asks; the report lists each pass. |

---

## 7. Sanitizers et analyse statique

> Sur une bibliothèque de pricing avec des noyaux templatés, des accès à des buffers
> de chemins et de l'arithmétique flottante intensive, ASan et UBSan attrapent des
> classes de bugs que les tests ne voient pas.

| Outil | Usage attendu |
|---|---|
| **ASan** | débordements, use-after-free sur les buffers de chemins |
| **UBSan** | comportements indéfinis, notamment conversions et débordements d'entiers dans les index Sobol |
| **clang-tidy** | jeu curé : `bugprone-*`, `performance-*`, `readability-*` sélectionné, `cppcoreguidelines-*` partiel |

`cpp.sanitize` renvoie un rapport structuré : type d'erreur, fichier, ligne, pile
**tronquée aux frames du projet** (les frames système sont repliées).

---

## 8. Benchmarks

Le repo cible a déjà `benchmarks/`. L'outil doit :

- exécuter un sous-ensemble de benchmarks ;
- comparer à une **référence versionnée** ;
- signaler une régression au-delà d'un seuil configurable ;
- rappeler dans `meta` que la machine héberge aussi le LLM ⇒ **les mesures ne sont
  fiables que si `llama-server` est au repos**. L'outil vérifie et avertit sinon.

---

## 9. Intégration sandbox

| Contrainte |
|---|
| Tout s'exécute **dans la sandbox Docker**, jamais sur le host. |
| Le repo est monté sur `/workspace`, utilisateur non-root. |
| Limites CPU/mémoire explicites ; le build ne doit pas affamer `llama-server`. |
| Répertoire de build et cache `ccache` **persistants entre sessions** (volume dédié) — sinon chaque redémarrage repart de zéro. |
| Aucun accès réseau requis après `vcpkg install` initial ; les dépendances sont préinstallées dans l'image. |
| `vcpkg` en mode manifeste, cache binaire monté. |

---

## 10. Tests du package

| Test | Attendu |
|---|---|
| Parsing de diagnostics | corpus figé de sorties gcc et clang → diagnostics structurés attendus |
| Repli des templates | une erreur d'instanciation de 200 lignes produit ≤ 5 lignes + compteur |
| Déduplication | même erreur dans 12 unités de traduction ⇒ 1 diagnostic + compteur |
| Troncature | au-delà du seuil, `truncated_diagnostics` correct, réponse valide |
| Parsing gtest | échec `ASSERT_NEAR` → `expected`/`actual`/`tolerance` extraits |
| Segfault vs échec | distingués |
| Chemins | aucun chemin absolu host dans la sortie |
| Timeout | build en boucle tué et rapporté |
| Idempotence | deux builds successifs sans modification ⇒ second quasi instantané (ccache) |
| Zéro métier | aucune formule financière dans ce package |

---

## 11. Critères d'acceptation

- [ ] `cpp.configure` + `cpp.build` fonctionnent sur `quant-modeling` réel.
- [ ] Une erreur de compilation type produit un diagnostic ≤ 10 lignes exploitable.
- [ ] `cpp.test` exécute un test unique par filtre et renvoie un résultat structuré.
- [ ] Presets `asan` et `ubsan` opérationnels, rapports structurés.
- [ ] `compile_commands.json` généré et consommable par WP03.
- [ ] `ccache` persistant : rebuild incrémental < 10 s sur modification d'un `.cpp`.
- [ ] Couverture et benchmarks exécutables.
- [ ] Aucun chemin host, aucune trace brute non tronquée renvoyée au LLM.
- [ ] `mypy --strict` passe.

---

## 12. Pièges

| Piège | Conduite à tenir |
|---|---|
| Renvoyer la sortie brute du compilateur au LLM | saturation du contexte : toujours passer par `diagnostics.py` |
| Rebuild complet à chaque itération | ccache + build incrémental + cible unique |
| Le build sature la machine et ralentit le LLM | parallélisme borné, limites cgroup |
| Benchmarks lancés pendant que le LLM génère | mesures fausses : l'outil doit avertir |
| L'agent « répare » un test numérique en changeant la tolérance | interdit par la règle R1 de [10-TARGET-REPO.md](../10-TARGET-REPO.md) ; à détecter en revue de diff |
| Divergence gcc/clang ignorée | conserver les deux, une divergence est un signal de code fragile |

---

## 13. CUDA tools (issue #99)

quant-modeling's GPU backend (`src/gpu/`, `cmake --preset cuda` → `build-cuda/`, sm_70)
runs on the server's two V100s, which it shares with `llama-server` (kbase embed/rerank)
and the site's pricing service. The `cuda.*` tools give the hpc-finance skill's loop
(measure → change one thing → prove the numbers did not move → record the gain) a
structured result at each step, in place of raw nvcc, nsys or ncu output.

| Tool | Role | Timeout |
|---|---|---|
| `cuda.build` | `cpp.build` on the CUDA tree: nvcc, ptxas and nvlink diagnostics parsed, errors whole, warnings capped | 1800 s |
| `cuda.resources` | Per-kernel registers, stack, shared/local memory, register cap and register-limited blocks per SM; diff against a saved run | 600 s |
| `cuda.test` | `ctest -L gpu -j1` after checking that the GPUs are visible; counts, GPU load, full output of failed tests only | 7200 s |
| `cuda.sanitize` | compute-sanitizer (memcheck, racecheck, initcheck, synccheck) on one test or a few; folded findings | 1800 s |
| `cuda.profile` | nsys timeline of one run: top kernels, transfers, costliest CUDA API calls | 900 s |
| `cuda.kernel_metrics` | ncu on one launch of one kernel: throughput, occupancy and its limiter, bound, ncu's rules | 900 s |
| `cuda.bench` | quant-modeling's five GPU benchmarks: median times, results and risk dumps compared to a saved run | 1800 s |

Code: `packages/cppdev/src/cppdev/cuda/` (library) and
`packages/cppdev-mcp/src/cppdev_mcp/tools/cuda.py` (tools). Settings: the `cuda` section of
`configs/cppdev.yaml`. Timeouts: `configs/mcp/cppdev.yaml`, like every other tool's.

### 13.1 Rules

- **Bounded builds**: `cuda.build` and the source mode of `cuda.resources` run under
  `build.nice` with `--parallel` capped at `build.parallelism_max`, as `cpp.build` does.
- **One GPU run at a time**: every tool that runs on a GPU (test, sanitize, profile,
  kernel_metrics, bench) takes a host-wide `flock` on `cuda.lock_file` and waits up to
  `cuda.lock_wait_s` for it. Sessions do not overlap; a timeout names the holder.
- **No timing on a busy GPU**: `cuda.bench` samples every GPU three times before each
  benchmark and refuses above `bench.gpu_busy_threshold_pct`, unless `allow_busy` is set.
  `nvidia-smi`'s utilisation covers its last sampling window, so right after a benchmark
  its own GPU still reads busy: a GPU counts as busy only if it stays so over three more
  samplings, 2 s apart. Another job's load lasts that long.
- **Never the whole suite under a replaying tool**: on a gtest binary, `cuda.sanitize`
  requires a filter that selects 1 to `cuda.sanitize.max_tests` tests. `cuda.kernel_metrics`
  profiles one launch of one kernel. A gtest binary is recognised by reading it, never by
  running it: the benchmarks read `argv` positionally and would start a full run.
- **A timeout kills the whole process tree**: each command leads its own process group,
  so the compilers, tests or profiled program it started never outlive it (and never keep
  a GPU context alive).
- **Results must not move**: `cuda.bench` compares result values (prices, standard
  errors, risk-vector dumps) exactly by default (`cuda.bench.value_rel_tolerance: 0`), and
  flags a result that differs between the `repeat` runs of one call as nondeterministic.
  Timings are compared against `threshold_pct`.

### 13.2 Diagnostics

nvcc's front end writes `file(line): error #code-D: message`, with no column. The message
can go on over the following lines, before the quoted source line and the caret, and the
template-instantiation trace comes after them. The parser keeps the outermost
instantiation as a related location ("instantiated from here"), which is the caller's
line. With a single instantiation in the same file, nvcc writes `at line N` and no file.
Lines from ptxas, nvlink, the nvcc driver and the linker become errors with a `tool` and no
location. Ninja's `FAILED:` lines are listed in `failed_steps`. When a build fails and none
of its errors is recognised, the report carries the last 40 lines of the output
(`unparsed_output`), so an error is never dropped.

### 13.3 What each source of numbers can and cannot tell

| Source | Gives | Does not give |
|---|---|---|
| `cuobjdump --dump-resource-usage` on a binary | registers, stack, shared, local, per kernel and architecture | spills (they are only part of the stack frame) |
| `cuobjdump -elf` `.nv.info.<kernel>` | register cap (`EIATTR_MAXREG_COUNT`), `__launch_bounds__` threads | |
| recompiling one `.cu` with `--resource-usage` (source mode) | exact spill stores and loads, per kernel and per device function | speed: 10 to 60 s per file |
| run-time-compiled kernels (`qm_script_jit_kernel*.fatbin`) | nothing static: they are LTO-IR | use `cuda.kernel_metrics` on them |
| ncu | achieved occupancy, throughput, the limiter at run time | |

A `cuda.resources` comparison lists added and removed kernels only when the reference
covers the same file and `kernel` filter. A source run (one `.cu`) compared against a run
on the whole library compares the kernels the two runs share, and says so in its `note`.

The register-limited blocks per SM that `cuda.resources` computes (sm_70 to sm_90:
registers per warp rounded up to 256, warp allocation granularity 4, 64K registers per SM)
matches ncu's "Block Limit Registers".

### 13.4 Host quirks

- Debian's `nsight-systems` package does not find its own `QdstrmImporter`: `nsys profile`
  leaves a `.qdstrm`. `cuda.profile` then runs the importer itself
  (`cuda.profile.qdstrm_importer`) and says so in its `note`.
- ncu matches `--kernel-name` against demangled names with their template arguments as
  ncu prints them: `work<(int)1000>`, not `work<1000>`. `cuda.profile` lists the names as
  they appear.
- ctest's JUnit cuts a failed test's output at 300 KB. `cuda.test` lifts the limit, keeps
  the head and the tail of each failure within `cuda.max_failure_output_bytes`, and writes
  everything to `<build>/cppdev/logs/`.
- nvcc 12.4 does not accept g++ 14, the host's default: the CUDA preset sets
  `CMAKE_CUDA_HOST_COMPILER=g++-13`.

### 13.5 Files under the build tree

`<build>/<cuda.state_dir>/` (`build-cuda/cppdev/`, ignored by git as part of the build tree):
`references/{resources,bench}/<label>.json` (saved runs for `compare_to`), `logs/`
(full output of failed GPU tests), `reports/` (`.nsys-rep` and `.ncu-rep` for the Nsight
GUIs).

### 13.6 Acceptance

- [x] Each tool runs on `~/quant-modeling/build-cuda` through the MCP dispatch.
- [x] nvcc errors through CMake and Ninja come back parsed, never truncated (real project in `test_cuda_build.py`).
- [x] A real out-of-bounds write is found by `cuda.sanitize`, with its kernel and line.
- [x] `cuda.bench`'s row patterns read the five benchmarks' real output (fixtures).
- [x] `just lint` and `just test` green.

---

## 14. `cpp.affected` (issue #98)

quant-modeling's `scripts/test_affected.py` is the test command its Claude sessions run
most: it selects the tests a change can affect (Ninja's recorded dependencies, the GPU
suite when the change reaches the CUDA code, the pytest and web checks it touches),
builds, and runs them. Since quant-modeling#434 it prints a compact summary itself: one
line per step, every failure in full, the path of a log with every line of the run.
`cpp.affected` runs it and returns that summary as data:

- `steps`: name, the script's counts (`passed`, `failed`, `skipped` when it gives them),
  exit code, duration, and the failures, each with its title, the test it names and its
  whole output. pytest and vitest print their failures as titles followed by one block
  of detail for all of them; the tool keeps that block apart, not under the last title.
- `failed_tests`, `result` ("all passed", "FAILED (GPU suite (all)), exit 8") and
  `log_path` (the script's log under `<build dir>/test-runs/`).
- `dry_run`: the `plan`, each step with its command.

Bounds: the script's `--jobs` is `test.jobs_default` capped at `build.parallelism_max`, the
whole run is under `build.nice`, and it holds the GPU lock (`cuda.lock_file`) since it may
run the GPU suite. A timeout kills the whole run (the script closes its log on SIGTERM)
and its message names `test-runs/latest.log`.

A `--pr` run takes about an hour (the GPU suite alone ~54 min with a cold kernel cache,
quant-modeling#620), and Claude Code aborts an MCP call that sends "no response or
progress" for 30 minutes (`CLAUDE_CODE_MCP_TOOL_IDLE_TIMEOUT`), whatever the server's own
timeout (quant-modeling#670). The tool is therefore async: the run goes to a worker thread
and, every `heartbeat_s` (60 s), a progress notification (seconds elapsed, and a
message naming `test-runs/latest.log`) resets the client's idle limit; Claude Code sends a
progress token with every call. The server's timeout, 7200 s, stays above a full run.
Every tool whose timeout, plus the GPU lock wait (`cuda.lock_wait_s`), can reach those 30
minutes does the same (issue #135): `cuda.build`, `cuda.test`, `cuda.sanitize`, `cuda.bench`,
`cpp.sanitize`, `cpp.coverage` and `cpp.bench`. `cuda.test` gets 7200 s: a cold-cache suite takes
40 to 60 min, once 1 h 03. A test checks the rule on the shipped configuration.
A per-server `"timeout"` in the client's `.mcp.json` would be a cap on the whole call,
which progress does not reset: leave it unset.

The MCP server replaces a result over `max_result_bytes` with `{"truncated": true}`. The
failures are therefore fitted to `affected.max_failure_output_bytes` (192 KiB): within it
they are whole; beyond, each keeps its head and its tail and the report says so, the log
holding every line.

A script that prints no `result:` line (a version before quant-modeling#434, or a crash) is
not parsed: the report carries its last 60 lines (`unparsed_output`) and the whole output
goes to `<build dir>/cppdev/logs/`.

