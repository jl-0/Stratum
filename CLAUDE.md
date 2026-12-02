# Stratum — working notes for Claude

Cost-function-driven mosaic engine for imaging spectroscopy. **The first slice exists** (built
2026-09-02, `src/stratum` + `plugins/stratum-emit`, 285 tests): a local run over staged granules,
plan through publish, and — the same day — a run from NASA's CMR catalogue with granules
downloaded over HTTPS on first touch (`examples/emit-cmr-nevada/`). **The cloud slice followed**
(2026-09-14, 525 tests): an `s3://` storage root, a container image, a Lambda worker and
`--executor aws`. `docs/specs/` is the contract.

Read [`docs/specs/00-overview.md`](docs/specs/00-overview.md) before doing anything substantive;
it fixes the vocabulary the rest of the repo assumes.

---

## The prime directive: specs, docs and code stay in sync

This repo's whole value right now is that the specs are accurate. They are read by people who are
not going to check them against the code.

There are now **three** places a design fact can live, and a change to one that misses the others
is worse than not writing it down at all &mdash; a confidently wrong document outlives a missing
one.

| Layer | Where | Role |
|---|---|---|
| **Specs** | `docs/specs/*.md` | The contract. Carries citations, invariants, open questions. **Authoritative.** |
| **Site** | `docs/*.html` | How the tool works and how to use it. |
| **Local notes** | `docs/notes/` | Prior art, meeting notes, why choices were made. **Git-ignored and never committed — and never cited, linked or named from any tracked file** (specs, site, code comments, READMEs). Anything in a note that becomes a contract is restated in a spec on its own terms. |
| **Code** | `src/stratum/`, `plugins/stratum-emit/src/stratum_emit/` | **Authoritative for signatures.** `11-types.md` is the narrative around them, not a second copy. |

**When you make a design decision, record it in the same commit that makes it.**

| If you change… | Update |
|---|---|
| Any shared type (`ObsWindow`, `AuxAccessor`, `GLT`, `SnapshotStack`, `SnapshotSchema`, `LayerSpec`, `BandStack`, `GranuleRef`, `ClassTable`, `SensorWindow`) | [`docs/specs/11-types.md`](docs/specs/11-types.md) — **always**, no exceptions |
| A plugin contract | [`04-cost-functions.md`](docs/specs/04-cost-functions.md), and [`07`](docs/specs/07-output-mapping.md) for `OutputMapper` |
| How granules are found, fetched or read (`GranuleSource`, `GranuleReader`, `AssetStore`) | [`12-data-access.md`](docs/specs/12-data-access.md) |
| What goes into a cache key | [`06-caching.md`](docs/specs/06-caching.md) |
| The snapshot schema — layers, enumerations, aggregation vocabulary, extension rules | [`13-snapshot-schema.md`](docs/specs/13-snapshot-schema.md) |
| The manifest schema | [`09-run-manifest.md`](docs/specs/09-run-manifest.md) |
| Fill/nodata handling anywhere | [`11-types.md` §2](docs/specs/11-types.md) — the single source of truth |
| A dependency, or how it's packaged | [`ADR-0001`](docs/decisions/ADR-0001-tech-stack.md) |
| Anything that moves a boundary between platform and science config | [`ADR-0002`](docs/decisions/ADR-0002-terraform-manifest-boundary.md) |
| Anything a reader of the design site would now find **wrong** | the matching HTML page — see the map below |

Code exists, so `11-types.md` describes the types **and the code is authoritative**. Keep the
spec as the narrative — why the type is shaped that way, what the observed constraints are — and
do not duplicate field lists that will drift. When a spec and `src/` disagree on a signature, the
code is right and the spec is the thing to fix.

### Spec → site map

Not every spec edit needs a site edit. The site carries observable *behaviour*; the spec carries
the contract and the reasoning. Update the site when behaviour changes, a name changes, or a
statement on the page becomes false.

| Spec | Site page |
|---|---|
| `00-overview`, `01-grid-tiling`, `11-types` §1–2, §9 | [`docs/guide/concepts.html`](docs/guide/concepts.html) |
| `02-granule-index`, `09-run-manifest`, `10-provenance` | [`docs/guide/running.html`](docs/guide/running.html) |
| `12-data-access`, `02-granule-index` §5–6, `03-regrid-glt` §4 | [`docs/guide/reading-data.html`](docs/guide/reading-data.html) |
| `04-cost-functions`, `05-ancillary-data`, `07-output-mapping` | [`docs/guide/plugins.html`](docs/guide/plugins.html) |
| `06-caching` | [`docs/guide/caching.html`](docs/guide/caching.html) |
| `13-snapshot-schema` | [`docs/guide/plugins.html`](docs/guide/plugins.html) (what the snapshot carries, reducer) and [`docs/reference/manifest.html`](docs/reference/manifest.html) (`snapshot`) |
| `08-execution`, `ADR-0002` | [`docs/guide/scaling.html`](docs/guide/scaling.html) |
| `09-run-manifest` (fields) | [`docs/reference/manifest.html`](docs/reference/manifest.html) |
| `11-types` | [`docs/reference/types.html`](docs/reference/types.html) |
| Any CLI surface | [`docs/reference/cli.html`](docs/reference/cli.html) |
| Any ADR | [`docs/decisions/index.html`](docs/decisions/index.html) |
| Any spec's **open questions** | [`docs/status.html`](docs/status.html) |
| A finding about an existing pipeline | the local notes (`docs/notes/`, uncited) — **not** the site |

The last row is the one most easily forgotten. `status.html` rolls up every spec's open questions,
so resolving one means striking it there too — otherwise the page slowly fills with questions
that were answered months ago and nobody trusts it.

A **new decision that changes an ADR** gets a new ADR superseding it, not an edit. Edits are for
corrections.

---

## Evidence standards

The specs make a lot of claims about three existing pipelines and about delivered data. Those
claims are load-bearing and several turned out to be wrong on first pass.

1. **Cite the file.** `mosaic.py:349`, not "SpectralUtil does X".
2. **Mark inferences as inferences.** `11-types.md` uses **[observed]** for things read out of a
   real granule and **[design]** for choices. Keep that discipline; it is the difference between
   a spec and a plausible story.
3. **Verify before propagating.** Reports from subagents, meeting transcripts, and recollections
   have all been wrong here. Check the source.
4. **Voice transcripts have unreliable attribution.** Attribute by content, keep timestamps,
   confirm anything load-bearing. Transcripts stay outside the repository.

---

## Facts that are easy to get wrong

Established by reading code and data. Do not re-derive; do not assume the opposite.

- **`stack-glts` in SpectralUtil is not temporal aggregation.** It is first-wins gap fill.
  Mode-through-time exists nowhere we can read.
- **V002 and AMD have opposite architectures.** V002 fuses selection into regrid (streaming
  argmin, discards observations, cannot do temporal). AMD builds one GLT *per granule* and defers
  everything. Both are reductions over an observation stack; that unification is the core idea.
- **`-9999` ≠ `0`.** In a mineral ID, `-9999` is "not observed" and `0` is "observed, nothing
  identified". Conflating them fabricates agreement.
- **Neither a collection version nor a build number is a vintage.** `CollectionReference.Version`
  is constant across a CMR collection. `AdditionalAttributes.SOFTWARE_BUILD_VERSION` is granule-level
  and exposed before download (verified 2026-09-01), but `EMITL2BMIN.001` already spans eight
  builds with no Tetracorder change. The vintage check is the embedded class-table fingerprint;
  build version is filterable and reported — see [`02-granule-index.md` §3](docs/specs/02-granule-index.md).
  It is still a valid **grouping**: different builds need not mean different tables, and one build
  is assumed — and so far observed — to have one table, so `class_table.identity: [collection_version, build_version]` has the plan read
  one table per build, and every worker confirms its own granule's table before using it
  (`confirm_class_table`). Do not "simplify" that confirmation away: it is what makes the
  sampling safe, and the only check a range-read (unverified) table ever gets against verified bytes.
- **A tile is the cells whose centres fall inside its nominal bounds.** So any resolution tiles
  without overlap or gap; when `tile_size` is not a whole number of cells (1° at 0.0003° is 3333.33)
  tiles differ by one cell and their bounds miss the round number by under a cell. The example grid
  is one arcsecond, 3600 cells per degree, `block_size: 720`, which has neither wrinkle. V002 and AMD cut
  each tile from its own corner and overlap.
- **Every EMIT ortho grid is one lattice.** Measured over 1360 local granules across OBS, MIN and
  MINUNCERT: one cell size (0.000542232520256367°), one CRS, origin phase constant to 2e-9 cell.
  Only the *extent* is per-granule. That is what `regrid_method: adopt` rests on. But `adopt` and
  `kdtree` pick the same sensor pixel for only 57.8 % of cells (always within one pixel,
  one-sided). The cause is measured: a `kdtree` GLT is exactly centred on the cell (mean offset
  0.000) while the product's table sits (-0.18, -0.37) cell off, varying by granule. Off-by-one,
  half-cell and forward-scatter are each ruled out — do not re-propose them. Adopting is the
  producer's registration, not a faster route to ours.
- **FRCOV is on EMIT's ortho lattice, not ours.** Cell 0.000542232520256367° &mdash; the same one
  lattice as OBS and MIN &mdash; which against a one-arcsecond grid is a ratio of 1.952, so the
  ortho role path is a genuine resample and not an `adopt`-style crop. `resampling` is required
  on an ortho role and refused on a sensor one. The warp is cached per (granule, role, tile) like
  a GLT; warping per block would repeat it hundreds of times (measured: 143 s vs 9.9 s of resolve
  over the Cuprite 2 × 3 set). Its `var` is the band DESCRIPTION (`EMIT_L2B_FRCOVBARE`), not an
  index and not `soil`.
- **FRCOV costs no granules but a lot of coverage.** [observed] 2026-09-15 over Cuprite: 41 of 45
  granules have FRCOV and they are exactly the 41 that survive the cloud filter. But the median
  bare-soil fraction is **0.53** at Cuprite, so `hard_floor: 0.65` admits only 29.6 % of covered
  cells and drops the vote rate from 62.4 % to 19.7 %. That is the tag-up's "NPV
  false-positive happy" caveat in numbers, not a bug &mdash; open with the science team.
- **FRCOV already masks snow.** Every FRCOV fraction is fill wherever `FRCOVQC` is non-zero -
  1 cloud, 2 urban, 3 water, **4 snow/ice** (NDSI > 0.4, per the emit-sds-frcov ATBD section 4.6) -
  and fill in an ortho role makes the observation invalid. So a run reading `frcov` or `pv` never
  lets a snow pixel vote; no snow mask is needed. Verified on all five codes, 2026-09-24
  ([11 §2](docs/specs/11-types.md)). The L2A mask has no snow flag, and L2B discards
  Tetracorder's own snow detections.
- **Aux is `raster()` only, and the RUN warps it - a plan fetches nothing.** Static `https://`/`file://` sources, one
  URI or a LIST of them (a global raster ships as a tile set, so any AOI wider than one tile needs
  several composited later-over-earlier; the digest is over the parts in order, so reordering is a
  different artifact),
  IDENTIFIED at plan time (`declare_aux`): a local part by content digest, a remote part by
  `etag:<etag>:<size>` from a one-byte range request, so a plan or dry run downloads nothing
  (the CONUS land cover is 157 files and 10.3 GB; identifying it takes about 40 s). The run
  stages and warps before its first stage (`prepare_aux` in `executors/local.py`), in threads,
  only onto tiles the resolve work list names, re-checking each identity as it stages. A worker
  never opens a source: the artifact cache is shared while the asset cache is node-local. Keep
  the plan-time probes few (4 threads): sixteen at once were refused by the source's server.
  Keys carry every alias a plugin DECLARED, read or
  not, because the snapshot key is built before the scorer runs. `temporal` date-keying is
  refused: it needs a listing of what exists, and a run never queries a catalogue.
- **A sensor-space mask may not declare `required_aux`.** Aux is on the block grid by definition;
  resolve hands sensor-space masks `NullAux` and `validate_static` refuses the combination.
- **Masks run in resolve, not regrid.** Regrid reads `loc` only and the GLT key has no mask term.
  Sensor-space masks apply to the sensor window before the gather, map-space masks to the block
  after it — [`03` §5](docs/specs/03-regrid-glt.md), [`12` §2](docs/specs/12-data-access.md).
- **Reduction is DECLARED per layer, not named once.** There is no "which reducer" - the built-in
  one executes each layer's `aggregate`. A `Reducer` plugin replaces that vocabulary and is only
  for what it cannot say. Three are shipped: `confirmed_mineral_vote` (a per-group vote weighted
  by score x Tetracorder fit, confirmed by a second look, `none` for observed cells), `joint_mineral_vote` (combining two categorical
  layers) and `spectral_abundance` (band depth x a per-constituent XRD fraction, applied per
  epoch, with one constituent allowed to reach SEVERAL output classes - which an `Enumeration`
  refuses, since `classes.py:resolve` raises on a raw key claimed twice). A plugin's `outputs` replace the
  schema-derived bands (the schema still governs what a SNAPSHOT holds), `n_epochs` is appended
  for it, `halo > 0` and aux are refused, and a render names a DELIVERED band that is also a
  snapshot layer - so a plugin band renders when delivered under a carried layer's name
  (`confirmed_mineral_vote` delivers `mineral_1`). Every categorical band gets a legend and a
  data COG colour table whether rendered or not; `outputs.colors` (inline or `@ref:`) is the
  product-wide class colour table, inlined into `plan.json` and hashed by content.
- **Lumping runs at the gather in resolve**, into the snapshot schema's enumeration, so snapshots
  hold product ids and never raw Tetracorder classes. `ignore` names classes; `none` is the reserved
  id 0 — [`13` §3](docs/specs/13-snapshot-schema.md).
- **`PGEVersionClass.PGEVersion` is not the build.** It is `v1.3.1` on every L2B granule 2022–2026.
- **`CloudCover` is top-level in EMIT UMM-G**, not an `AdditionalAttribute`, and present on every
  L2B MIN granule. One L2B record carries two files, `MIN` and `MINUNCERT`, so a role may name an
  `asset:` within a collection.
- **A product may publish SEVERAL class tables.** Two categorical layers that lump the same raw
  table differently have different product tables, so there is no single one:
  `product_class_table` returns `None` and publish writes `classes.{layer}.json` per layer with a
  per-band colour table. `classes.json` is still written when one table covers everything. Before
  2026-09-17 publish raised `NotImplementedError` on the several-table case, which blocked the
  whole multiple-groupings product shape at the last stage.
- **Products carry their own class tables; use them.** The L2B granule embeds `/mineral_metadata`
  (294 entries). Read the table from the granule being processed rather than a checked-in CSV — it
  cannot drift from the pixels it describes. Raw values are positional and differ between vintages
  (294 in the granule vs 312 in `v6.00a6.csv`), so match on **attributes**
  (`library`, `record`, `group`), never on the integer. See [`11-types.md` §9](docs/specs/11-types.md).
- **EMIT is a push-broom.** Every *column* is a different detector, so cross-track edges need
  trimming (7 columns each side) but along-track granule boundaries are a download artifact and
  need nothing.
- **`spec_io` has no L2B mineral reader** and no S3 support — the latter blocked by two guards
  (`os.path.exists`, `click.Path(exists=True)`), not by architecture.
- **CMR has no `EMITL1BOBS`.** OBS is the second asset of an `EMITL1BRAD.001` record, beside
  the 1.85 GB RAD file that a mosaic run must never fetch — so the collection is `EMITL1BRAD`,
  the role is `{collection: EMITL1BRAD, asset: OBS}`, and `patterns` lists only the OBS asset.
  `EMITL2AMASK` is published at collection version `002` (the mask role pins `version: "002"`).
  **The reprocessed archive is a second version of every collection, not a replacement**
  [observed 2026-11-17, granule `20230804T191650`]: MIN, RAD and FRCOV at `002`, the mask at
  `003`, each beside the old one, so a run pins the version in `patterns` (long form). File names
  lose the orbit and scene suffix (`EMIT_L2B_MIN_002_20230804T191650.nc`), so the granule id is
  the timestamp alone. MIN has Tetracorder 6's 312-entry table and no `url` attribute.
  MINUNCERT still writes 0 for a non-detection and fit still tops out at 0.5. The V003 mask has
  SEVEN bands, not eleven - Cloud, Cirrus, Water, Dilated Cloud, SpecTf-Cloud Probability,
  SpecTf-Cloud Flag, SpecTf-Buffer Distance - so there is no spacecraft flag and cloud
  probability is band 4, not 8: alias it by `match: {name: ...}`, never by index. Buffer
  distance is pixels to the nearest SpecTf cloud, 0 on it, -1 beyond about 20. V002 covers 2023
  over CONUS (4,813 granules) and nothing of 2025 yet.
  `EMITL2BFRCOV.001` is per-fraction GeoTIFFs (`FRCOVBARE`/`PV`/`NPV` + `UNC` twins, `FRCOVQC`),
  not NetCDF, read by `L2BFrcovTiff` as an **ortho-native role** (12 §2). Verified against CMR
  2026-09-02.
- **`patterns` is the one shape for every source**, `{collection: {asset: glob}}`. Locally the
  glob runs on disk; against CMR it is an `fnmatch` over each record's file names, and a file
  matching no glob is neither indexed nor downloaded — that rule, not a special case, is what
  keeps the RAD file off the network. The granule id is what the first asset's glob matched,
  derived the same way by both sources, so use the **same globs** locally and against CMR or the
  two indexes' ids differ (`EMIT_L2B_MIN_*.nc` → `001_2026…`, `EMIT_L2B_MIN_001_*.nc` → `2026…`).
- **`cloud_fraction` is a fraction in [0, 1].** CMR publishes `CloudCover` as an integer percent;
  `CMRSource` stores `CloudCover / 100` in the column and the percent in
  `attributes.cloud_cover`. The manifest's `max_cloud_fraction: 0.8` means 80 %; a percent in
  the column dropped every granule once.
- **A CMR index is scoped; a local one is not.** `index_scope` passes the manifest's AOI bbox
  and `[time.start, time.end)` to a catalogue source; a local source indexes its whole
  directory. CMR intersects the footprint *polygon* while a local build has only the header
  bounding box, so a CMR index can hold fewer granules over the same tile (12 vs 14, June 2026)
  and the extras contribute no pixels. `stratum plan` builds a missing index from `local` or
  `cmr` alike.
- **Credentials: `~/.netrc` works, and nothing is ever logged.** `stratum.access.auth`
  tries `netrc` (`urs.earthdata.nasa.gov`) then `EARTHDATA_USERNAME`/`EARTHDATA_PASSWORD`,
  builds its own `earthaccess.Auth` (never `earthaccess.login()`), is never called at import, on
  a local run or by an index build (a CMR search is anonymous), and re-logins once on 401/403.
  Errors name strategies and exception types, never a token or password. The asset cache is
  `$STRATUM_ASSET_CACHE`, else `{root}/assets` — `--asset-cache` on `run`/`exec` sets the
  variable so spawned workers inherit it; the planner stages one asset per role into it (the
  variable checks) and range-reads class tables without staging them (`open_ranged`); only a local
  run's workers hit what the plan staged — a Lambda stages into its own disk. Before 2026-10-06 the
  plan staged every contributing granule's MIN file: 82 GB for US West, all downloaded again in AWS.
- **`acquired` is float64 on purpose, and it IS the granule id.** The one framework-provided layer
  source (13 §2): the winning look's start, Unix seconds. Adjacent EMIT scenes start 12 s apart and
  float32 rounds 2020s timestamps to 128 s, so a float32 copy silently merges granules. Per-tile
  `granules.json` maps value -> granule id. Do not swap it for a run-local granule index: that
  index changes when the granule set does, which would invalidate (or worse, mislabel) cached
  snapshots - the timestamp is intrinsic to the granule, so adding 2026 never reprocesses 2025.
  The `granule_*` band publish derives from each `acquired_*` band does number granules per run
  (sorted frozen index, 1..N, class name = granule id). That is safe ONLY because it is built at
  publish, after every cache: keep it there.
- **The run estimate is fitted, not guessed — and partly wrong in a known way.** Constants come from
  the recorded cold run `nevada-regrid-cost-probe-20260917-d095b352` (regrid 6.56 + 23.44 s x tile
  cover, resolve 0.074 + 0.080 s per candidate, reduce 8.65 s, publish 3.87 s, at 10 bytes a cell).
  On US West the total (126 CPU-h, $55) lands inside the README's hand estimate, but resolve is
  under- and reduce over-stated because ortho warps and aux are unpriced (08 §7 q7). Refit from a
  run that has them rather than nudging constants. Preflight is environment, never `plan.json`.
- **Terraform never builds; a plugin is never a Terraform resource.** `make image` builds and
  pushes, and `terraform/deployment/` points a Lambda at the digest. A project ships a Python
  distribution with `stratum.*` entry points and writes no HCL — [`ADR-0003`](docs/decisions/ADR-0003-image-build-and-digest.md).
- **The root `pyproject.toml` is the workspace manifest**, not just the `stratum` distribution:
  `[tool.pixi.pypi-dependencies]` names `stratum-emit` and `spectral-util` as path dependencies and
  `pixi.lock` pins all three. That is how the image gets the plugin — the Dockerfile copies the
  manifest, the lock and the sources and runs `pixi install --locked`, resolving nothing twice.
  A plugin from another repo goes in as a wheel in `plugins/wheels/` instead (`--no-deps`).
- **Never open a cache key's path without `cache.hit()` first.** On a bucket root `key.path` is a
  node-local mirror and `hit()` is what pulls the artifact down; locally it is just a stat. Read
  the path directly and it works on the machine that planned and fails on every worker - passing
  every local test. `BlockAux` shipped with exactly this and failed 861 of 1184 Lambda items.
- **A mirror is never the record.** A bucket storage root gets a node-local mirror under
  `$STRATUM_SCRATCH`, derived from a hash of the URI so every process agrees on it. `plan.json`
  records `root`, `run_dir` and `products_dir` as URIs; nothing durable may name a mirror path.
- **A directory artifact carries `.members.json`.** Members, then the list, then `.inputs.json`.
  The sidecar is still the commit; the list is what tells a complete artifact from a prefix that
  lost an object. Locally redundant and written anyway, so the two paths behave identically.
- **The EDL secret's *name* is configuration; its value never is.** Anything in a Lambda's
  `environment` block is in Terraform state and readable by `lambda:GetFunction`. The handler
  fetches the value at run time, once per container — [`08 §5`](docs/specs/08-execution.md).
- **The products tree is a STAC catalogue, and that is the viewer's only contract.**
  `stratum preview` and the deployed viewer read `collection.json`, follow the item links and draw
  whatever assets an item declares - so a run that delivers a new band needs no viewer change.
  Nothing else may learn the products layout; `preview/catalog.py` is the one module that knows it.
  Whether a band is categorical comes from the asset's own `classification:classes` (the STAC
  Classification extension), never from its key - `mineral_1_runner_up` is categorical and
  `mineral_1_agreement` is a fraction, and both start with `mineral_1`.
  `formats: [cog]` does build overviews (verified 2026-09-15, `rio_copy` through GDAL's COG
  driver); `gtiff` writes strips with none, which is why the viewer renders tiles with rasterio
  rather than asking a browser to range-read them.
- **The viewer is a server, never a static page in the bucket.** A browser cannot sign an S3
  request, so serving products straight to one means anonymous `GetObject` on a prefix that sits
  beside `cache/` and `runs/` behind a public access block - not available at this site. The
  Fargate task (`terraform/ecs.tf`, `make viewer-up`) signs its own reads with the task role and
  speaks plain HTTP to the VPC. It has **no authentication**; the security group is the control, and
  the root *creates* that group rather than asking for one, and the control is the **port, not the
  source**: the viewer's port in from anywhere that can route to the task, 443 and DNS out, nothing
  else, and no public IP ever. The viewer has no network inputs of its own. `STRATUM_VPC_ID` is deployment-level - one VPC for
  everything of ours that needs a network, the data plane included when it arrives - while subnets
  and security groups stay per workload and default from it. The Lambda worker is **not**
  VPC-attached and naming a VPC does not attach it: it downloads granules from the DAAC over the
  public internet, so a VPC would mean a NAT gateway and an ENI per concurrent execution.
- **One image, two pins.** The viewer runs the *same* image as the worker - no Dockerfile change,
  because `docker/entrypoint.sh` runs any command outside the Lambda runtime. Measured: the image
  is the pixi environment (botocore 124 MB, pandas 77, scipy 75, duckdb 60) and our own source is
  732 KB of it, editable-installed; a viewer-only image would drop ~184 MB of 1.2 GB and buy a
  second GDAL that could disagree with the one that wrote the pixels. So what is separated is
  *when a digest moves*, not what is in it: `viewer_image_digest` defaults to `image_digest`, and
  setting it lets a viewer rebuild leave a frozen worker alone. `make viewer-up` is a start
  button - it runs the applied digest, never the working tree.
- **Publishing to MMGIS writes configuration, never rasters.** `stratum mmgis publish`
  (`stratum.publish.mmgis`, [07 §5](docs/specs/07-output-mapping.md)) turns each mosaic into one
  MMGIS tile layer whose `url` is the mosaic's own `s3://` name, read through MMGIS's TiTiler
  proxy, under one header per run that a republish replaces (uuids derive from run, period and
  asset). Categorical or continuous comes from `classification:classes` on the collection asset,
  as in the preview. A categorical mosaic is also registered in MMGIS's own STAC catalogue (one
  collection + one item, asset key literally `asset`, through the `/stac` proxy) and drawn as a
  `stac-collection:` layer with an explicit colour table: MMGIS builds the legend from the table
  and names it from the collection, so do not also write `variables.legend` - a configured
  legend wins over the collection's. MMGIS merges a NEW mission over its template and keeps the
  template's list entries in front, so the view and tools are set again after creation. A colour table that paints every class alike is ignored and the classes
  are coloured by name: both CONUS 2023 runs publish all 312 V002 mineral classes in one grey,
  because the colour file names none of them. The token is `MMGIS_TOKEN`, never logged. Tested
  against a stand-in Configure API only; no real MMGIS had drawn a layer when this was written.
- **Wrap SpectralUtil, never fork it.** EMIT-AMD depends on a personal fork for a CLI upstream now
  ships; do not repeat that.

**Layering.** `stratum` core knows nothing about Tetracorder, minerals, spectral libraries or EMIT.
It knows a band may have a class table, where config says to find it, and how to check that
several agree. Everything domain-specific lives in `stratum_emit`. If you find yourself writing
"mineral" in a core module, it belongs in the plugin.

---

## Repo layout

```
src/stratum/       the framework - no EMIT, Tetracorder or mineral knowledge, ever
                   its own distribution; registers only the two catalogue sources
  preview/         the product viewer: `stratum preview` (rasterio tiles) and the same three
                   static files a deployed viewer serves. Reads products, writes nothing,
                   and takes no part in a run
plugins/           plugin distributions, installed beside the framework, never imported by it
  stratum-emit/    the EMIT plugin: readers, instrument masks, mineral scorers
                   (`src/stratum_emit/` + its own pyproject.toml carrying the entry points)
  wheels/          drop-in plugin wheels from other repos; installed --no-deps,
                   git-ignored, never a place for a plugin needing new dependencies
tests/             pytest; fixtures resolve from STRATUM_TRIAL_DATA / STRATUM_FIXTURE_URL
examples/          example manifests and classes files - configuration, not core
docs/index.html    site landing page (GitHub Pages serves docs/)
docs/guide/        concepts, running, reading-data, algorithms, plugins, caching,
                   viewing, scaling                                 <- how to use it
docs/reference/    manifest, types, cli, glossary                   <- field/API reference
docs/developer/    codebase, lifecycle, objects, extending, working <- how to CHANGE it
docs/decisions/    ADR digest (HTML) + the ADRs themselves (Markdown)
docs/status.html   what is implemented, what is open
docs/assets/       stratum.css, stratum.js - the only shared chrome
docs/specs/        00-13, numbered by dependency order   <- authoritative
docs/notes/        LOCAL ONLY, git-ignored: heritage and meeting notes. Pages publishes all
                   of docs/, so nothing here is committed, and nothing tracked cites it
refs/              verbatim external artifacts - do not edit
trial-data/        local granules for trial runs - git-ignored, never committed
```

`examples/emit-cmr-nevada/` is the worked example in the repository: tile (-118, 41) from CMR,
January-August 2026, monthly votes, granules downloaded on first touch. Its `README.md` carries
the credentials walk-through and the measured download volume and timings; its `index/`, `out/`
(5 GB of assets after a run) are git-ignored. `examples/emit-cmr-cuprite/` is the same science over
a 2 x 3 tile set - Cuprite/Goldfield at `tile_size: 0.5` with an `aoi.bbox` instead of an explicit
tile list - and exists to exercise multi-tile fan-out, publish and STAC (719 work items, 6.4 GB).
`examples/zones.yaml` is the AOI zone registry.
`examples/emit-conus-2023/` is contender C on the reprocessed archive - V002 inputs, the V003
mask's SpecTf cloud flag with a two-pixel buffer, calendar 2023: `manifest-demo-sites.yaml` over
the four demonstration sites, and `manifest.yaml`, the same configuration over a CONUS box (5,184
tiles, 157 WorldCover tiles), which `tests/test_examples.py` pins to differ only in area, aux
tiles, index and budget. `manifest-groups*.yaml` are the same inputs with `select: group`: each
mineral group picks its own look and delivers its own depth, fit, scene and vote.
`examples/emit-conus-2024/` is the two CONUS manifests for calendar 2024 (7,638 V002 granules in
CMR against 4,813), pinned by test to differ from 2023 only in year, run id and budget. Both
years carry `on_missing: reject` on the `landcover` mask: WorldCover is nodata over open ocean,
the mask kept such cells, and the 2023 runs made before 2026-12-02 have mineral ids offshore.
`examples/emit-cm-demo-sites/` holds the contending configurations over the four demonstration
sites (A `low_vegetation_nadir` weekly then vote, B `mode_gated_select` at the external tool's defaults,
C a variant of B), and the current **yearly** set (`manifest-yearly-*.yaml`): one P1Y epoch, the
stack scorer decides and delivers each group's EMIT-10 consensus (`scorer.mode_1/2` as categorical
layers, `classes: layer:<name>`), reduce is the identity, and each variant changes ONE scorer
parameter from the base; `tests/test_examples.py` validates every example manifest and pins what the
contenders must share (grid, index, band names, B = the scorer's defaults, C = B plus three changes,
yearly variant = base plus one change, except `yearly-hybrid` = reference plus `combine: hybrid`,
`tie_break: combine`).
The first-slice trial over the same tile from a local directory (`examples/trial-nevada/`, with
the SpectralUtil `build_obs_nc` parity script) IS tracked - its manifests and `parity.py` are
source - but it cannot run without `trial-data/`, which is git-ignored and never committed.

---

## Working on the design site

**There is no build step and there must not be one.** Plain HTML, one stylesheet, and scripts
that a browser loads directly. No ES modules, no `fetch`, relative links only, and the page must
open from `file://` as well as from Pages.

**One CDN dependency is allowed: Mermaid, for diagrams.** Pinned to an exact version, loaded by
the pages that carry a diagram and by no others:

```html
<script src="https://cdn.jsdelivr.net/npm/mermaid@11.17.2/dist/mermaid.min.js"></script>
<script src="../assets/diagrams.js"></script>
```

`dist/mermaid.min.js` is a classic script that sets `window.mermaid` -- not the ESM build, which
would need `type="module"` and break the `file://` rule. Pin the exact version rather than a
`@11` range: an unpinned range silently changes what renders. 11.17.2 over 12.x deliberately --
3.4 MB against 5.3 MB, on a file every diagram page pulls.

What this buys and what it costs: diagrams become editable text instead of hand-placed geometry,
and in exchange the pages need the network on first load. `assets/diagrams.js` degrades on
purpose -- when Mermaid is unreachable the `<pre class="mermaid">` keeps its source visible as a
code block, so an offline reader still gets the structure, just unrendered. Do not add a second
CDN dependency without a reason as good as this one, and do not reach for one where CSS or a
table would do.

`diagrams.js` also owns theming: it reads the palette off `:root` at run time and hands it to
Mermaid as `themeVariables`, so a diagram follows light/dark with the rest of the page and there
is no second palette to maintain. Never put a literal colour in a diagram.

`docs/.nojekyll` is there on purpose. Without it GitHub Pages runs Jekyll, which would rewrite
`specs/*.md` to `.html` and break every link from the site into the specs.

**Code links on the site carry `data-sym`.** `guide/algorithms.html` links each step to the line
that implements it, and a line number rots the moment code is inserted above it. Every
`<a class="src">` records a fragment of the line it claims and `tests/test_docs_links.py` re-reads
it, so a drifted link fails the suite. When it does, repoint the link; do not loosen the test.

**`docs/developer/` is guarded a second way.** It documents the source tree itself, and the way
that rots is not a broken link but an omission: a package added and described nowhere breaks
nothing. `tests/test_docs_developer.py` therefore checks that every package under `src/` appears
on `developer/codebase.html` and that the map cites no module that is gone. It also enforces two
structural claims those pages make as fact - that `src/stratum/` never imports `stratum_emit`,
and that the package import graph is acyclic - because a documented invariant nobody enforces is
a documented aspiration. Same rule as above: fix the code or the page, never the assertion.

**The nav model lives in exactly one place** — `PAGES` in `docs/assets/stratum.js`. The sidebar,
the active-page highlight and the prev/next pager all derive from it. Adding a page means one
entry there plus the file; do not hand-write a sidebar into a page.

Each page sets two attributes on `<body>`:

```html
<body data-page="design/concepts" data-root="../">
```

`data-page` must match a nav `id`. `data-root` is `""` at the top level and `"../"` one level
down. Getting either wrong breaks the highlight or every link on the page, silently — so after
adding or moving a page, run the link check:

```bash
python3 - <<'EOF'
import pathlib, re
root = pathlib.Path('docs')
for f in sorted(root.rglob('*.html')):
    for m in re.finditer(r'(?:href|src)="([^"#]+)"', f.read_text()):
        u = m.group(1)
        if u.startswith(('http', 'mailto:')): continue
        if not (f.parent / u.split('#')[0]).resolve().exists():
            print('BROKEN', f, u)
EOF
```

**Use the existing components.** `stratum.css` has `.key` / `.note` / `.warn` callouts,
`.chip-locked|draft|open|obs` status pills, `.gen` for generated-later regions, `.reading` for
further-reading blocks, `.cards`, `.stages`, and `.tw > table` for scrollable tables. Reach for one
of those before inventing a class; a one-off style in one page is how a docs site starts looking
like four docs sites.

### The wordmark

The mark beside "Stratum" is an eight-point compass rose with an open centre, defined **once** as
`--compass` in `stratum.css` and applied to `.glyph` with `mask`. It is a single flat colour, which
is what lets it be a mask and inherit `--accent` in both themes with no second copy.

Do not inline SVG into the pages, and do not add a per-theme variant. If you redraw it, **check it
at 19px** — its real size — not just large. Two earlier attempts failed there: a quartz crystal
that read as a city skyline, and a thin-armed rose that vanished. Render candidates side by side at
140/64/32/19px before choosing; a scratch preview page under `docs/` works, but delete it before
committing.

### Name a term where it is first used

`halo` is the API field name on `Scorer`, `Reducer` and `PixelMask`, so the docs use that word and
not a synonym — a doc term that disagrees with the code is worse than an unfamiliar one. What went
wrong once was **ordering**: "Halo overhead" appeared as a row in the block-size table one section
before halos were defined.

The rule: if a term appears in a table or list, it is defined before that table, or glossed inside
it. Prefer reordering the sections over inventing a friendlier synonym.

### The glossary is the link target for a term

`docs/reference/glossary.html` gives every Stratum term a `<dt id>`, and diagrams link
`https://jl-0.github.io/Stratum/reference/glossary.html#<term>` rather than explaining in the box.
Those anchors are an interface: rename one and every diagram linking it 404s, so
`tests/test_docs_links.py` fails when any `.excalidraw` under `examples/` or any site page links a
term the glossary does not define. Add a term there when a diagram or page starts using a word in
a Stratum-specific sense; keep entries to a sentence or three plus a link to where it is explained.

### Assume no GIS background — but do not let it take over the page

Readers include software engineers with no geospatial training. A section that leans on a domain
concept — CRS, EPSG, resampling kernels, push-broom geometry, COG internal tiling — must not assume
it. But the guide pages document **Stratum**, so background cannot be allowed to become the
narrative.

The split:

| Content | Where it goes |
|---|---|
| What the concept means *for Stratum* — the field, the unit, the failure it causes | Visible body text |
| What the concept *is*, for someone meeting it for the first time | `<details class="explainer">`, **collapsed** |
| Links to authoritative sources | Inside that expander, as a `.reading` block |

`guide/concepts.html` is the model. "Resolution is in the CRS's units, and confusing degrees with
metres is the most common error here" stays visible, because it explains a guard rail. "What is a
CRS, and what does `EPSG:4326` mean?" collapses.

```html
<details class="explainer">
<summary>What is a CRS, and what does <code>EPSG:4326</code> mean?</summary>
<div class="body">
  <p>…</p>
  <div class="reading">…</div>
</div>
</details>
```

Rules: **no `<h2>` for background material** — an expander, never a heading, so the page outline
stays a list of Stratum concepts. Phrase the summary as the question a newcomer would actually ask.
Make the body worth opening: a definition plus why it matters here, not just links.

A short standalone `.reading` block with no explainer is still fine at the end of a section on the
other pages, where it is a pointer rather than a lesson.

```html
<div class="reading">
  <span class="label">Further reading</span>
  <ul>
    <li><a href="https://epsg.org/">EPSG Geodetic Parameter Dataset</a>
        <span class="what">— the authoritative registry, maintained by IOGP</span></li>
  </ul>
</div>
```

Rules for these:

- **Prefer the standard body or the maintainer** — IOGP for EPSG, OGC for COG, PROJ/GDAL for
  transforms, CF for NetCDF metadata. Where a convenience site is genuinely more useful (epsg.io),
  link it *and say it is not authoritative*.
- **Say what the reader will get**, not just the title. "— what nearest, bilinear and mode actually
  do, and when each is wrong" earns the link; a bare URL does not.
- **Verify every URL before committing.** Dead links in docs are worse than no links:

  ```bash
  python3 - <<'EOF' | while IFS= read -r u; do
    printf "%-4s %s\n" "$(curl -sL -o /dev/null -w '%{http_code}' --max-time 15 "$u")" "$u"
  done
  import pathlib, re
  print("\n".join(sorted({m.group(1)
      for f in pathlib.Path('docs').rglob('*.html')
      for m in re.finditer(r'href="(https?://[^"]+)"', f.read_text())})))
  EOF
  ```

- **Annotate config examples for a newcomer.** The grid block in `guide/concepts.html` is the model:
  every field gets a comment saying what it is, what its units are, and what goes wrong if it is
  set carelessly. A bare YAML block that is obvious to us is not obvious to the reader we are
  writing for.

### The generation boundary

Some of this will be generated from code later. The dividing line:

> **Anything with a signature is a generation candidate. Anything that explains a choice is not.**

| Will be generated | Stays hand-written |
|---|---|
| Type field lists (from the dataclasses) | Why the type is shaped that way |
| Manifest field reference (from the Pydantic models) | The worked example manifest |
| `Protocol` blocks (from the protocol definitions) | The worked plugin examples and their rationale |
| Plugin registry listing (from entry points) | Which plugin to reach for and when |

Mark any region that will later be generated with a `.gen` block, so a future generator author
knows what it is allowed to overwrite — and so a reader knows which parts to trust less once code
exists. **Do not** add a generator now; the pages have to survive being hand-edited until there is
something to generate them from.

### What the site is for

**The site documents the tool as it is. It does not argue for it.**

This is the rule most easily broken, because the reasoning is interesting and the heritage is
fresh. It still does not belong there. A user reading `guide/plugins.html` needs to know that a
`PixelMask` returns a boolean and a `Scorer` returns a number — not which prior pipeline conflated
them.

| Belongs on the site | Belongs in the local notes, or nowhere |
|---|---|
| What a field does, what it defaults to | Why the default is that value |
| A constraint the user must satisfy | Which pipeline taught us the constraint |
| Behaviour, limits, error conditions | Comparisons with V002 / AMD / SpectralUtil |
| Worked examples | The code the example was derived from |
| EMIT data facts a user needs (extents, fill values) | How those facts were established |

Concretely: **no guide or reference page should name V002, EMIT-AMD, `pipeline.sh`, `watch.sh`
or a cluster path.** If you are about to write "unlike the existing pipeline", stop — either state
the rule on its own terms, or keep the comparison in the local notes.

**A library the code actually calls is a different thing, and may be named.** `SpectralUtil`
performs the nearest-neighbour search a run depends on, so `guide/algorithms.html` says so and
links the line. The test is tense, not vocabulary: *what the code does today* belongs on the site;
*which prior pipeline taught us to do it that way* does not.

`status.html` is the one exception, and only for naming a **parity or validation target** ("the
first slice must reproduce the existing V002 output"). That is a statement about project state,
not a justification. It still does not explain what V002 does or why we differ.

Where a constraint is genuinely EMIT-specific and a user needs it (detector-edge trimming, `-9999`
vs `0`), state it as a property of the data, not as a story about who discovered it.

### Style on the site

The same rules as the specs, plus two:

- **Write for someone doing the task**, not someone evaluating the design. Second person, present
  tense, concrete.
- **No personal names anywhere a reader outside the team will see** — not on the site, not in the
  specs, not in an ADR, not in `README.md`. Attribute to a role instead ("the science lead", "SDS
  engineering"). Meeting records keep their attribution, which is why they stay out of the
  repository.
- **Status chips are load-bearing.** `locked` means someone may build on it. Do not mark something
  locked to look decisive.

`refs/` holds things we did not write: a real L2B granule and AMD's `config.yml`. **Never edit
them.** They are evidence.

`refs/EMIT_L2B_MIN_*.nc` (~52 MB) is **present locally but excluded by `.gitignore`** — an open
decision, not an oversight. It is the ground truth behind `11-types.md` and the obvious reader
fixture, but 52 MB is permanent weight in a repo and GitHub warns above 50 MB. Options are Git
LFS, a small extracted fixture (metadata + a spatial subset), or committing it as-is. Until that
is settled, re-obtain it from LP DAAC:

```
EMIT_L2B_MIN_001_20260825T151308_2623710_050.nc   # EMITL2BMIN.001, product_version V001,
                                                  # software_build_version 010635
```

Everything `11-types.md` derives from it is marked **[observed]**, so the spec stands without the
file. Do not add further large binaries without asking. Test fixtures resolve from URLs supplied through
configuration, not from files in the repo; `trial-data/` holds local granules for trial runs and is
ignored; the reference granule in `refs/` goes once trial data exists.

---

## Inspecting the reference granule

The project environment is pixi per [`ADR-0001`](docs/decisions/ADR-0001-tech-stack.md):
`pixi 0.78` is at `/opt/homebrew/bin/pixi`, the environment is built, and `pixi run test` runs
the suite (`pixi run lint` for ruff). `SpectralUtil` comes from the `vendor/SpectralUtil` submodule
(`git submodule update --init` after cloning), installed editable by pixi; a plain git or PyPI
dependency is not possible until upstream fixes its packaging - see ADR-0001 section 3. To read the NetCDF:

```bash
pixi run python -c "
import netCDF4 as nc
d = nc.Dataset('refs/EMIT_L2B_MIN_001_20260825T151308_2623710_050.nc')
print(d.groups['mineral_metadata'].variables.keys())"
```

---

## The cloud slice exists (2026-09-14)

A run whose every work item executes in Lambda, orchestrated from a laptop. Four pieces, in
dependency order, each with its own commit:

1. **`plugins/stratum-emit/` is its own distribution** — its own `pyproject.toml` carrying the
   scorer, mask and reader entry points; `stratum` registers only `stratum.sources`.
   [`ADR-0003`](docs/decisions/ADR-0003-image-build-and-digest.md).
2. **`outputs.bucket` may be an `s3://` prefix** — `stratum.storage.Workspace`, a node-local
   mirror behind `CacheRoot`. [`06 §4`](docs/specs/06-caching.md).
3. **One image, two entrypoints**, `linux/arm64`, resolved from `pixi.lock`. `make image` builds,
   pushes and prints the digest; `terraform/deployment/` pins it and creates no IAM.
4. **`--executor aws`** — a thread pool over `lambda:InvokeFunction` with the same outcome records
   and the same Finalize as `local`. [`08 §1`](docs/specs/08-execution.md).

Verified on this machine: the image builds and `stratum plugins list` inside it resolves all
twelve EMIT plugins; an invocation through the Lambda Runtime Interface Emulator reaches the
handler; `terraform validate` passes on both roots. **Not yet verified against real AWS** — no
deployment had been applied when this was written.

A run can now be detached (2026-11-17): `make cloud-run-detached` stages the manifest's
directory as a bundle in the bucket and starts `stratum orchestrate` as a Fargate task
(`terraform/run.tf`), which is `run --executor aws` from inside the deployment. Unverified
against real AWS when written. Still open here: nothing is
scheduled, and the manifest's `plugins.wheel` cold-start fetch is modelled and unbuilt.

---

## The first slice exists

The agreed scope was deliberately narrow:

> One tile, one epoch, `MinViewZenith`, staged granules on local disk, output diffed against a
> V002 cell. **No** blocks, caching, Step Functions, Batch, or manifest patching.

What was built relaxes two of those on purpose — blocks and cache keys exist from the start so
the two non-negotiable tests are real. In: manifest, index, `LocalSource`, the four EMIT
readers, KD-tree regrid wrapping SpectralUtil, streaming resolve with sensor- and map-space masks,
the schema-driven reducer, publish (data COGs, categorical/continuous mappers, legends, STAC,
provenance), the `local` executor and the CLI. Added the same day, beyond the contract:
`CMRSource`, HTTPS assets behind Earthdata Login staged into a node-local asset cache, and the
`examples/emit-cmr-nevada` run ([12 §4–5](docs/specs/12-data-access.md)). Still out, refused with the
spec section named: S3 *assets* (the DAAC credential exchange), prepared assets, aux data,
`stack`/`tile` scorers, `Reducer` plugins, `threshold`/`composite` mappers, `stratum render`,
patches, `approve`, `slurm`.
No V002 output was available locally; a SpectralUtil `build_obs_nc` parity run stands in and
matches cell for cell.

The two tests are non-negotiable and now exist
([ADR-0001 §10](docs/decisions/ADR-0001-tech-stack.md)):

1. **Seam equivalence** — block-wise output bit-identical to tile-wise:
   `tests/test_invariants.py::test_seam_equivalence_block_wise_equals_tile_wise` and
   `tests/test_resolve.py::test_seam_equivalence_blocks_equal_whole_tile`.
2. **Cache-key sensitivity** — a scorer change invalidates snapshots and does *not* invalidate
   GLTs: `tests/test_invariants.py::test_cache_key_sensitivity_scorer_change_keeps_glts` and
   `test_lumping_change_invalidates_snapshots_not_glts`.

A third guards the second: `test_regrid_algo_version_bumped_with_module_hash` fails when anything
under `src/stratum/regrid/` changes without `python -m stratum.regrid --record` being re-run
([06 §3](docs/specs/06-caching.md) rule 2).

---

## Style

- **Refer to pipeline stages by name** — plan, regrid, resolve, reduce, publish — never by
  number. The numbers exist only in the flow diagram in `00-overview.md` §2, to show order.
- Specs state **contracts and invariants**, not implementations.
- Every spec ends with **open questions**. An empty list means resolved, not unconsidered.
- Prefer a table to a list when there are more than three parallel items.
- Do not pad. If a section has one sentence of content, it is one sentence long.

---

## Blocking context

- **Catalog reprocessing** starts ~Sept 2026 and runs ~75 days, regenerating everything against
  Tetracorder 6. Mineral classes shift. The archive is mixed-vintage throughout, so vintage
  pinning is mandatory. The science lead has confirmed V002 only *adds* metadata, so designing against V001
  fields is safe — but V001-keyed *class tables* are not forward-compatible.
- **AWS access** is the long pole and blocks nothing in the first slice.
- Open questions per spec are listed at the end of each; the ones that block design are in
  [`README.md`](README.md).
