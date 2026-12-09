# 06 — Caching and Content Addressing

**Status:** draft · **Depends on:** [00](00-overview.md), [01](01-grid-tiling.md) ·
**Depended on by:** [08](08-execution.md), [10](10-provenance.md)

The property that decides whether people actually iterate.

---

## 1. The idea

Every artifact is written to a key derived from a hash of the inputs that **actually determine
it** — and nothing else. Get the key right and two things follow for free: re-running skips
completed work, and changing one thing invalidates exactly what depended on it.

The whole design leans on one asymmetry: **regrid is expensive and never changes; resolve is
cheap and changes hourly.** V002 welds them together, so changing a selection criterion rebuilds
all the geometry. Separating them deliberately is what turns "try a different cost function" from
a full rebuild into a re-read.

---

## 2. Cache keys

| Artifact | Key derived from | New scorer invalidates? |
|---|---|---|
| **Prepared asset**<br>asset | `asset_checksum`, `prepare_version` | No |
| **GLT**<br>granule × tile | `granule_id`, `grid_def`, `max_distance`, `regrid_method`, `regrid_algo_version`, under `adopt` only `source_checksum`, and when the scorer has a halo `pad` | **No**, unless it changes the halo |
| **Masked observation**<br>granule × tile × block | `glt_key`, `cloud_fraction` (the granule's catalogue value, which a scorer may rank on and no asset checksum covers), `asset_roles` (per role read: the collection/asset/variable binding, the asset's catalogue checksum, `null` when the source has none, the `inputs.readers` override for its collection, `null` for the registered reader, and for an ortho role its `resampling` and `warp_algo_version`), `band_aliases` (the `(role, band)` of every alias of a role read), `pixel_mask_spec`, `mask_plugin_version`, `remaps` (per categorical layer: the raw table's fingerprint and a hash of the resolved lookup) | No |
| **Aux warp**<br>source × tile | `alias`, `source_digest`, `grid_def`, `resampling` (for a vector source `burn` and `all_touched` instead), `warp_algo_version`, `pad` when non-zero | No, unless it changes the halo |
| **Ortho role warp**<br>granule × role × tile | `granule_id`, `role`, `asset_checksum`, `var`, `grid_def`, `resampling`, `warp_algo_version`, `pad` when non-zero | No, unless it changes the halo |
| **Epoch snapshot**<br>tile × epoch × block | `snapshot_format`, `obs_keys[]` (sorted), `aux_keys[]`, `scorer_ref`, `scorer_version`, `scorer_params`, `schema.layers_hash`, `epoch_bounds`, `window`, `resolve_code` | **Yes** |
| **Product block**<br>tile × block | `snapshot_keys[]`, `aux_keys[]`, `schema.aggregate_hash`, `reduce_code`; plus `reducer` — `{ref, version, params}`, one nested key rather than three flat ones — when a plugin is named, else `null` | Yes |
| **Rendered image**<br>tile | `product_keys[]`, `aux_keys[]`, `mapper_ref`, `mapper_version`, `mapper_params` | No — see [07](07-output-mapping.md) |

`pad` is the run's tile pad, the scorer's halo ([01 §4](01-grid-tiling.md)): a GLT or warp that
reaches `pad` cells past its tile is a different file. It is absent at 0, so a run whose scorer has
no halo - every shipped scorer but `matched_filter` - keeps every key it had, and a scorer change
that keeps the halo re-reads the same per-tile artifacts.

Read down the "invalidates" column: that is the iteration story. Changing a **scorer** re-runs
resolve, reduce and publish, and re-reads cached GLTs. Changing only an aggregation method or the **reducer** re-runs reduce
and publish. Changing only the
**mapper** re-renders from published data without touching the pipeline. The first run over new
ground is expensive; the twentieth is not.

The **masked observation** is produced in resolve's read path ([12 §2](12-data-access.md)) and
cached only as an optimization: a hit lets the next scorer over the same ground skip the granule
read; a miss costs a windowed read, never a regrid. Nothing depends on it existing — and in the
first slice nothing is written under it. Its *key* is still computed, because each `obs_key` in
the snapshot key is the masked observation's hash, not the bare GLT hash: that is what makes a
mask change, a re-lumping or a re-delivered class table invalidate snapshots (rule 1) while a
GLT stays a hit. The `remaps` term is there for the same reason — the remap is applied at the
gather ([13 §3](13-snapshot-schema.md)), so it determines the observation as much as a mask does.

An **ortho role** is read from its own cached warp, whose key carries `resampling` and
`warp_algo_version` ([12 §2](12-data-access.md)). The observation key repeats those two terms
rather than embedding the warp key: everything else in that key - granule, role, checksum,
variable, grid, pad - is already here or in `glt_key`, and repeating two fields keeps `stratum
cache diff` answering with a name instead of an opaque hash. Without them, switching a role from
`nearest` to `average`, or fixing the warp and bumping its version, built new warps and then
reused every snapshot computed from the old ones. An aux warp never had this hole: its whole key
is in `aux_keys`. `reader` is the manifest's override for the role's collection, because a
different reader reads different values from the same asset; the registered reader's *code* is
covered only when it ships in the scorer's or a mask's package (rule 3).

`band_aliases` is there because everything else names an alias only by **name**: a scorer's or a
mask's params say `view_zenith`, a layer's identity says `source: view_zenith`, and which band of
which role that is lives in `inputs.band_aliases` alone. Without the binding in the key, correcting
a band index is a run of cache hits that publishes the old band's pixels. The term lists every
alias whose role is read, not only the ones a plugin names: those are exactly the aliases placed on
the `ObsWindow`, so an alias added later is covered without anyone declaring it, and an alias of a
role nothing reads cannot reach a plugin and stays out (rule 1). It is in the observation key and
not the GLT key - geometry does not depend on it.

Two terms in the snapshot key are determined by the build (`stratum/resolve/block.py`):

- `obs_keys[]` are the observations that **reach** the block — the candidates whose GLT has a
  hit in the block window, known from a cheap GLT range read before any granule is opened — so
  the key exists before the hit check and a hit returns without reading a pixel. A granule a mask
  excludes entirely still counts: its mask identity is in the key. `contributing` (granules that
  won a cell) is an output and never enters a key. The list is sorted; candidate order is a
  function of the set, so the sorted list is its canonical form.
- `window` is the block's **core** window on the tile, `[row_off, col_off, height, width]` in
  cells. The tile is in the key's path but the block is not, and two blocks of one tile can be
  reached by the same granules while holding different cells; the block *index* alone would not
  do, because block sizes differ between runs and `(0, 0)` names a different rectangle under
  each. The halo is excluded — it never changes output ([01 §3](01-grid-tiling.md)).

The product key adds no window term: every snapshot key it lists already carries one.

The scorer's `capability` (`streaming` or `stack`, [04 §4](04-cost-functions.md)) is **not** a
determinant. It is a class attribute, fixed by `scorer_ref` and `scorer_version` like the rest of
the scorer's code, and a stack scorer equivalent to a streaming one writes byte-identical snapshot
files, so adding it would only cause spurious misses (rule 1).

**Scorer-emitted layers** (`source: scorer.<output>`, [04 §4](04-cost-functions.md)) add no field.
They enter through `schema.layers_hash`: the planner fills each such layer's `dtype` from the
scorer's declared `BandSpec`, and a layer's identity already carries its `name`, `source` and
`dtype`, so adding, renaming, re-sourcing or re-typing one moves every snapshot key and `stratum
cache diff` names `layers_hash`. The code of `emit()` is covered by `scorer_version` exactly as
`score()`'s is: the version ends in the plugin package's content hash (rule 3), so an edit to
either is a miss. A scorer that emits nothing adds nothing to a key.

The listed fields are the key's **determinants**; the sidecar may carry explanatory extras. A
snapshot's `.inputs.json` also lists `class_tables` — layer → the raw fingerprints its
observations were remapped from — already inside each `obs_key`, repeated so `stratum cache diff`
can name a vintage change rather than an opaque hash ([13 §6](13-snapshot-schema.md)).

`aux_keys[]` are the warp keys of every aux source the hook declared in `required_aux`. **Declared,
not read**: the snapshot key is built before the scorer runs, so what a plugin went on to read is
not knowable yet, and a declared-but-unread source costs a spurious miss rather than a silent
stale hit. The list is sorted by alias, so plugin declaration order cannot change a key. A scorer that reads a DEM must have its snapshots
invalidated when the DEM changes; that is the whole reason declaration is mandatory
([05 §5](05-ancillary-data.md)), and it is why the key carries the resolved warps rather than the
source URIs.

### Key construction

```
{root}/cache/{artifact_type}/{grid_id}/{tx}_{ty}/{sha256(canonical_inputs)[:16]}[.tif | /]
```

`canonical_inputs` is a JSON document with sorted keys, explicit types, and no timestamps or
paths that vary between environments. It is stored **beside the artifact** as `.inputs.json`, so a
cache entry can always be explained — which matters the first time two keys unexpectedly differ.
Every inputs document carries `artifact_type`, so two artifact kinds with otherwise identical
inputs can never share a hash (`stratum/cache/__init__.py`, the `*_inputs` builders — the single
source of truth for what enters each key).

**Directory artifacts.** A GLT is one file. A snapshot and a product block are **directories** of
single-band GeoTIFFs (`{layer}.tif`, `score.tif`, `valid.tif`, `observed.tif`; the delivered
band names for a product block), because layers have distinct dtypes and nodata. That file set is
versioned by `snapshot_format` (`SNAPSHOT_FORMAT` in `stratum/cache/__init__.py`, in every
snapshot key): format 2 added `observed.tif`, so a snapshot written before it is a miss rather than
a hit `stack_snapshots` cannot read. Bump it whenever the set changes. A directory artifact's sidecar is
`{hash16}/.inputs.json` *inside* it; a file artifact's is `{hash16}.inputs.json` beside it. Nothing
else may be written into a snapshot directory: `read_snapshot` discovers layers by globbing
`*.tif`.

---

## 3. Rules

1. **Only determining inputs go in the key.** Adding a field that does not affect output causes
   spurious misses; omitting one that does causes silent staleness — much worse.
2. **Version every algorithm.** `regrid_algo_version` is bumped by hand when regrid output
   changes. Without it, a bug fix silently serves stale geometry forever. A test records the
   regrid module's content hash and fails when the module changes without a bump, so the manual
   step cannot be forgotten silently. As built: `stratum/regrid/ALGO_HASH` records
   `"{REGRID_ALGO_VERSION} {module_content_hash()}"` over every `*.py` in `stratum/regrid/`;
   `python -m stratum.regrid` checks it and `--record` rewrites it; the test distinguishes
   "missing", "changed without a bump" and "bumped without re-record". A cosmetic edit only needs
   `--record`, and that re-record is the human sign-off that output did not change. A plan made
   under one version is refused by a worker built at another.
3. **Code identity is part of the key, by content.** A hand-bumped version is forgotten: the
   plugin's moved once while its source changed in ten commits, and every install is editable.
   So nothing is bumped by hand above regrid and the warp. One function defines the identity -
   `stratum.cache.package_hash`, sha256 over every `*.py` of a package by relative path - and it
   enters the keys in two places:

   - **Plugins.** A scorer's, mask's or reducer's `version` (`scorer_version`,
     `mask_plugin_version`, `reducer.version`) is `"{distribution version}+{hash16}"`, the hash
     being of the plugin's **whole top-level package**. Not of the one class or module: a scorer's
     helpers, the masks and the readers live beside it, and per-plugin hashing would need
     bookkeeping whenever code moved or was pruned. The price is that an edit anywhere in the
     package - to a plugin the run does not name, or to a comment - is a miss for every run using
     that package. A spurious miss is the safe direction (rule 1).
   - **Framework.** `resolve_code` in the snapshot key and `reduce_code` in the product key are
     hashes of the **`stratum` package**, which no plugin version covers - the same whole-package
     rule as a plugin, for the same reason: resolve and reduce call into `types`, `classes`,
     `hooks`, `index`, `access` and the worker, and a list of the modules they import today goes
     stale in the unsafe direction. Each term leaves out only what its stage cannot load:
     `resolve_code` omits `publish` and `preview`; `reduce_code` omits `preview` (the
     product-block writer lives in `publish`). So an edit under `publish/` re-runs reduce and
     keeps snapshots, a viewer edit moves nothing, and any other framework edit re-keys both.
     A test checks both exclusions against the import graph.

   The **planner** computes these and `plan.json` records them (`context.code`, and each
   plugin's `version`), so a worker reproduces the planner's keys rather than its own. A worker
   whose installed code hashes differently **refuses the item before writing** - the stale-image
   case, where old code would otherwise write artifacts under the new code's keys into the shared
   cache ([08 §1](08-execution.md)). The fix is to re-plan, or rebuild the image, whichever is
   behind.

   Regrid and the aux/ortho warp deliberately stay on rule 2's hand-bumped integer: a GLT is
   expensive and shared across every experiment, and a comment edit must not rebuild geometry.
   So a fix that changes a GLT - under `stratum/regrid`, `stratum/ancillary` or
   `vendor/SpectralUtil` (`find_subgrid_locations`, `clean_contiguous`) - rebuilds no GLT until
   `REGRID_ALGO_VERSION` is bumped with it: the snapshot key moves, and resolve then reads the
   old geometry. (`ALGO_HASH` reminds for `stratum/regrid/*.py`; nothing reminds for the
   vendored tree.)
   What this does **not** cover: a **reader** plugin from a different package than the run's scorer and masks, a plugin's
   third-party dependencies, and a wheel fetched from a mutable URI - not built; when it is, the
   wheel's content hash joins this identity.
4. **Aux sources are keyed by content**, via ETag or an explicit version. A DEM swapped in place
   under a stable URI is the classic silent-staleness bug.
5. **Undeclared reads are refused.** A plugin that opens an undeclared aux URI produces a key that
   lies; the accessor rejects it rather than trusting authors to remember ([05](05-ancillary-data.md)).
6. **Never open `key.path` without `hit()` first.** On a bucket root the path is a node-local
   *mirror*, and `hit()` is what pulls the artifact into it; a local run needs only the stat.
   Reading the path directly therefore works perfectly on the machine that wrote the artifact and
   fails on every other one, which is the worst available failure mode: it passes every local
   test and breaks only under fan-out. The rule is mechanical and applies to every artifact kind
   — a reader that skipped it cost 861 of 1184 Lambda invocations on first contact
   ([§4](#4-sharing)).
7. **Cache writes are atomic** — write to a temp name, then rename — so an interrupted Spot task
   cannot leave a truncated artifact that later reads as a hit. A directory artifact gets its
   sidecar written *inside* the temp directory before the rename, so the rename is the commit;
   a file artifact's sidecar lands after the file, and a hit requires both, so the window between
   them reads as a miss. Rewriting an existing directory entry removes it first, because
   `rename(2)` cannot replace a non-empty directory.

   **On a bucket there is no rename**, and a directory artifact is N uploads rather than one
   atomic act. The same ordering carries the same meaning: members first, `.inputs.json` last,
   so a crash leaves members with no sidecar and that is not a hit. What a bucket needs in
   addition is a way to tell a complete artifact from a prefix that lost an object, since a
   sidecar alone proves nothing about its neighbours — so a directory artifact also carries
   **`.members.json`**, its own list of what it covers, written immediately before the sidecar.
   A hit requires every listed member. Locally the file is redundant and written anyway, so the
   two paths differ in no respect a reader can observe ([§4](#4-sharing)).
8. **Staged source files are not artifacts.** A local copy of an upstream granule is keyed by URI
   and ETag, scoped to a worker, and never enters a cache key. Asset *identity* determines an
   artifact; whether the bytes happened to be local does not ([12 §4](12-data-access.md)). A
   *prepared* asset is different: a transcode keyed on the checksum is an artifact like any other,
   and its science-free key is what lets every run share it.
9. **Extend a schema, never redefine it.** Appending to an enumeration keeps cached snapshots
   valid through `extends`; anything else is a new `layers_hash` and a rebuild of resolve
   ([13 §5](13-snapshot-schema.md)).

---

## 4. Sharing

The GLT cache is keyed on `(granule, grid, max_distance)` with no run, project or AOI component. `max_distance` is null for a method that searches for nothing (`adopt`), which
instead keys on `source_checksum`: the table is the producer's, so their version, not
`regrid_algo_version`, is what makes it stale ([03 §3](03-regrid-glt.md)). Two
consequences, both good:

- **Across experiments.** Five competing scorers over one zone share one GLT cache. The first pays
  for geometry; the rest skip plan and regrid. Comparing cost functions becomes the cheapest thing the
  system does.
- **Across products.** If AMD and Critical Minerals adopt the same grid and run in the same
  deployment, the second product's first run is nearly free over ground the first has already
  touched. A deployment's cache is its own; two deployments do not share (§8).

Layout separates what is shared from what is not:

```
{root}/cache/...          shared, content-addressed, long-lived
{root}/runs/{run_id}/...  run-scoped: manifest.merged.yaml, index.parquet, plan.json,
                          work/{stage}.jsonl + work/{stage}.results.jsonl, report.md, provenance.json
{root}/products/{run_id}/{tx}_{ty}/{start}_{end}/   delivered outputs, one directory per tile x period
```

`{root}` is `outputs.bucket`: an `s3://` prefix in a deployment, and locally a **path** —
relative to the manifest — under which the same three directories hang, so the layout and the
keys are identical whichever executor writes them ([08 §1](08-execution.md)).

**As built (2026-09-14).** Both roots run. `stratum.storage.Workspace` is the root as the stages
see it: the directory itself when it is local, and a **node-local mirror** plus an object store
when it is a bucket. Every stage is handed a `pathlib.Path` either way, which is why nothing
above that module handles a URI and why the read path in resolve, reduce and publish is the same
code — GDAL and netCDF4 want a file, and a block is about 1 GB against Lambda's 10 GB of `/tmp`.

Three consequences worth stating, because they are what make a worker cheap:

- **A probe that misses locally probes the bucket before it is a miss**, and mirrors what it
  finds. Whoever computed an artifact, everyone else gets a hit.
- **A mirror is a cache, never the record.** It may be deleted between runs; a worker that starts
  with an empty one recovers everything from the bucket.
- **Nothing durable names a mirror.** `plan.json` records `root` as the URI and `run_dir` and
  `products_dir` as URIs under it, so the same plan resolves on any machine ([09 §6](09-run-manifest.md)).

---

## 5. Lifecycle

| Class | Policy | Why |
|---|---|---|
| Prepared assets | keep while a frozen index references them; evict by size otherwise | One transcode per asset per deployment; the layout every block read depends on ([12 §4](12-data-access.md)) |
| GLT | keep indefinitely | Expensive, immutable, shared, small relative to imagery |
| Masked observations | expire ~30 days | Optional; rebuilt from a cached GLT and a windowed read |
| Epoch snapshots | keep for the longest `deliver.window` any manifest in the deployment declares, floor 30 days | A rolling window must re-read snapshots, not recompute them ([11 §4](11-types.md)); invalidated by scorer changes anyway |
| Product blocks | keep until the tile is published, then expire | Superseded by the stitched product |
| Frozen index, reports, provenance | keep indefinitely | Tiny, and the basis of reproducibility |

---

## 6. Operations

```
stratum cache stats  --run <id>     # hit rate by artifact type; what a rerun would cost
stratum cache explain <key>         # show .inputs.json and what produced it
stratum cache diff <key-a> <key-b>  # which input differs — for "why did this miss?"
stratum cache gc    --dry-run       # unreferenced entries past their lifecycle
```

`cache diff` earns its place: the common confusion is a miss nobody expected, and the answer is
always one field in `canonical_inputs`. As built, `explain` and `diff` take artifact paths — the
`.tif`, the directory, or the sidecar itself — flatten nested inputs to dotted names
(`grid_def.resolution`) and report a missing field as `None`, so the answer is always one line.
`stats` and `gc` are a later slice.

---

## 7. Precedent

This is a principled version of something the team already does by hand. `pipeline.sh` carries
`steps=([query]=1 [apply-glt]=1 [classify]=1 [stack]=1)` so an operator can skip work they believe
is still good. Content addressing makes that judgement automatic and correct, rather than relying
on someone remembering what changed.

Note also that `pipeline.sh` unconditionally `rm -r`s `glt/` and `applied/` on every run, so AMD
has **no resume at all** — a re-run rebuilds every GLT. That is the specific cost this spec
removes.

---

## 8. Open questions

1. ~~Should the GLT cache be global (one bucket per account) or per-deployment?~~ **Resolved:** per
   deployment. Every run in a deployment shares its cache, which is what lets several products or
   scorer setups over one zone share geometry. Deployments do not share with each other; a local
   deployment and a cluster one are separate unless they point at one root ([08
   §1](08-execution.md)).
2. ~~Do we need negative caching — recording that a (granule, tile) pair does not intersect — to
   avoid repeatedly discovering out-of-bounds granules?~~ **Resolved:** not as a separate
   mechanism. A granule whose `loc` bounds miss the tile writes an all-zero GLT under its key
   ([03 §3](03-regrid-glt.md)), so a cached pair is never rediscovered; the first discovery costs
   one KD-tree build, ~3 s for a 0.7 %-coverage granule on the trial machine — the fixed cost, not
   the query.
3. ~~Is `regrid_algo_version` manual, or derivable from a hash of the regrid module?~~ **Resolved:**
   manual, with a test that records the regrid module's content hash and fails when the module
   changes without a bump (§3).
4. Local observation keys carry `checksum: null` for every role, because `LocalSource` has no
   catalogue checksum. A re-delivered file under the same name and header is therefore invisible
   to the key until a source with checksums (CMR's SHA-512) is in use. Whether a local run should
   stat the file into the key — accepting the locality leak rule 7 forbids — is open.
