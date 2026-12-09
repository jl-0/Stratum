# 09 — Run Manifest

**Status:** draft · **Depends on:** all component specs · **Depended on by:** [10](10-provenance.md)

One declarative document is the entire interface for driving a run.

---

## 1. Principle

> **Terraform owns the platform. The manifest owns the science.**

Confusing the two is how platforms become unusable by the people they were built for: science
parameters leak into HCL, and then every experiment needs an infrastructure PR. The manifest is
versioned in git, reviewed like code, and hashed into provenance.

| Terraform | Manifest | Neither — just code |
|---|---|---|
| ECR, image build/push | Grid, tiling, blocks | The framework package |
| Batch compute envs, queues | AOI and zones | The plugin package |
| Lambda functions, SFN definition | Time range, epochs, delivery windows | Contracts, accessors, readers |
| S3 buckets + lifecycle | Filters, masks, scorer, snapshot schema, reducer, mapper | Tests and fixtures |
| IAM roles, EDL secret | Aux sources | |
| Budgets, alarms | Budget ceilings, output formats | |

---

## 2. Example

```yaml
run_id: cm-zones-2026-annual-r3
description: Critical Minerals annual mineral ID, 4 pilot zones

grid:
  crs: EPSG:4326
  resolution: [0.000277778, -0.000277778]   # one arcsecond
  tile_size: 1.0
  origin: [-180, -90]
  block_size: 720                  # divides the 3600-cell tile exactly
  max_distance: 0.00059       # regrid cutoff; default 1.5 x the grid diagonal - see 03 section 3
  regrid_method: kdtree       # kdtree | adopt | warp_embedded (not built: refused) - 03 section 3
  # force_positive_y: true    # only to defeat the guard rail in 01 section 1

aoi:
  zones: [bingham-canyon, cuprite-nv, leadville-co, south-central-az]
  registry: ../zones.yaml     # zone name -> [w, s, e, n]; relative to this file

time:
  start: 2022-08-01
  end:   2026-07-31
  epoch: P1M              # the voting unit - one snapshot per epoch
  deliver: P1Y            # == {every: P1Y, window: P1Y, align: exact}

# Long form, for a rolling composite delivered more often than the window slides:
#
# time:
#   epoch: P1M
#   deliver: {every: P1M, window: P13M, align: center}

inputs:
  index_location: s3://emit-l3/index/   # what a RUN reads: a directory; the file inside is Stratum's
  source:                                           # how that index is BUILT - see 12
    kind: cmr
    provider: LPCLOUD
    prefer: https                                   # https (built) | direct (s3://, refused)
    patterns:                                       # required for cmr: which FILES of each record are
      EMITL2BMIN:                                   # indexed; a file matching no glob is never fetched
        MIN: "EMIT_L2B_MIN_001_*.nc"
        MINUNCERT: "EMIT_L2B_MINUNCERT_001_*.nc"
      EMITL1BRAD:
        OBS: "EMIT_L1B_OBS_001_*.nc"                # the 1.85 GB RAD file is deliberately unlisted
      EMITL2AMASK:
        MASK: "EMIT_L2A_MASK_002_*.nc"
      EMITL2BFRCOV:
        FRCOVBARE: "EMIT_L2B_FRCOVBARE_001_*.tif"
  roles:
    geometry:       {collection: EMITL1BRAD,  asset: OBS, var: obs}   # CMR has no EMITL1BOBS: OBS is
                                                                     # the 2nd asset of EMITL1BRAD.001
    mineral:
      collection: EMITL2BMIN
      var: group_1_mineral_id
      class_table:                        # where this product keeps its own table
        source: embedded
        path: /mineral_metadata
        key: index
        attributes: [name, record, library, group, url]
        identity: [collection_version, build_version]   # granules sharing these share a table:
                                                        # the plan reads one per group (02 §3)
    mineral_depth:  {collection: EMITL2BMIN,  var: group_1_band_depth}
    mineral_uncert: {collection: EMITL2BMIN,  asset: MINUNCERT, var: group_1_band_depth_unc}
    mask:           {collection: EMITL2AMASK, version: "002", var: mask}   # EMITL2AMASK is published
                                                                          # at collection version 002
    frcov:          {collection: EMITL2BFRCOV, asset: FRCOVBARE, var: EMIT_L2B_FRCOVBARE,
                     resampling: bilinear}                                   # already orthorectified;
                    # ships per-fraction GeoTIFFs (FRCOVBARE/PV/NPV + UNC twins, FRCOVQC) - reader not built
  # geolocation: geometry                    # the role regrid takes loc from; default: the
  #                                          # first sensor-space role above - see 03 section 3
  band_aliases:                 # 0-based band indices into the L1B OBS `obs` variable:
    view_zenith:  {role: geometry, band: 2}   # 2 = to-sensor zenith
    solar_zenith: {role: geometry, band: 4}   # 4 = to-sun zenith
    # swir_2200:  {role: reflectance, match: {wavelength: 2200}, tolerance: 10}   # by reader-reported attribute

aux:
  slope: {uri: "s3://.../slope.tif", kind: continuous,  resampling: bilinear}
  snow:  {uri: "s3://.../snow/{date}.tif", kind: categorical, resampling: nearest,
          temporal: nearest, max_age: P3D}

# allow_mixed_vintage: true           # top level; requires mixed_vintage_reason - see section 5
# mixed_vintage_reason: "..."

granule_filter:
  # - {build_version: "010635"}         # filterable, not required: the vintage check is the
  #                                     # class-table fingerprint - see 02 section 3
  - {max_cloud_fraction: 0.5, on_missing: fail}
  - {max_solar_zenith: 70}
  - {month_in: [8, 9, 10, 11]}          # recurring seasonal window, not an interval

pixel_mask:
  - {ref: edge_trim, columns: 7}               # sensor-space; detector edges
  - {ref: l2a_standard, flags: [cloud, cirrus, water, spacecraft]}
  - {ref: soil_fraction, min_soil: 0.65}       # refs: entry-point name, or module:Class

scorer:
  ref: cleanest_nadir
  params: {slope_penalty: 0.5}

snapshot:                                 # what resolve writes and how reduce collapses it - see 13
  name: cm-v1
  layers:
    mineral_1:
      kind: categorical
      source: mineral
      classes: "@ref:classes/cm-v1.yaml"  # the product enumeration; also the legend
      aggregate: {method: vote, min_count: 3, ignore: [none], tie_break: highest_score}
    depth_1:
      kind: continuous
      source: mineral_depth
      aggregate: {method: inverse_variance, unc: depth_1_unc, conditional_on: mineral_1, spread: iqr}
    depth_1_unc:
      kind: continuous
      source: mineral_uncert
      aggregate: {method: none}
    view_zenith:
      kind: continuous
      source: view_zenith
      aggregate: {method: none}

# reducer:                                # only for logic the schema vocabulary cannot express
#   ref: my_package:ClassifyLast

outputs:
  bucket: s3://emit-l3-products
  formats: [cog, netcdf]
  stac: true
  colors: "@ref:colors.yaml"              # product-wide class colours by name; or inline ([07 §3](07-output-mapping.md))
  render:
    mineral_1:
      mapper: categorical                 # classes come from the layer's enumeration
      on_unmapped: fail
      alpha_from: {band: mineral_1_agreement, domain: [0.3, 0.8], range: [60, 255]}

plugins:
  wheel: s3://emit-l3/plugins/stratum_emit-0.4.2-py3-none-any.whl

budget:
  max_tiles: 64
  max_granules: 12000
  max_vcpu_hours: 400
  on_exceed: require_approval
```

### Three fields that exist only to defeat a default

`grid.max_distance`, `grid.force_positive_y` and top-level `allow_mixed_vintage` are all overrides
of something the framework would otherwise decide or refuse. They are named here rather than left
implicit because `max_distance` enters the GLT cache key ([06 §2](06-caching.md)) — an input that
determines an artifact must be settable — and because the other two are the documented escape
hatches for guard rails in [01 §1](01-grid-tiling.md) and [02 §3](02-granule-index.md).
`allow_mixed_vintage` needs its "documented reason" as a concrete field, `mixed_vintage_reason`;
one without the other is a schema error. `force_positive_y` is accepted by the model but
`GridDef` cannot honour it, so `grid_def()` raises `NotImplementedError` — the guard rail cannot
be bypassed without a shared-type change.

### Forms the models fix

The Pydantic models are `src/stratum/manifest/models.py`; `extra="forbid"` everywhere, so a
misspelt key is an error with a location. Choices the build settled:

| Field | Contract |
|---|---|
| `aoi` | Exactly one of `zones` (names looked up in `registry`, a manifest-relative YAML of `name → [w, s, e, n]`), `bbox` `[w, s, e, n]`, or `tiles` `[[tx, ty], ...]`. `tiles()` is the **union** of the tiles meeting each zone box, not the tiles of the enclosing box, so two distant zones do not tile the gap between them; a box edge exactly on a tile edge does not pull in the next tile. A zone not in the registry, or `zones` without `registry`, is a `validate_static` problem. `geometry` (a polygon file) is not modelled yet |
| `time.deliver` | Normalised to the long form at load, so `P1Y` and `{every: P1Y, window: P1Y, align: exact}` produce the same merged document and the same hash; `window` defaults to `every`, and `deliver` itself defaults to the epoch. The rules in §5 are checked by the model |
| `time.align` | `start` (default) or `calendar`: `calendar` anchors the epoch lattice on the epoch's calendar unit and truncates the first epoch at `start`. Month arithmetic is computed from `start` in one step and clamps to month end (31 Jan + 2 × P1M = 31 Mar); month- and day-based durations are incommensurable. `center` places surplus epochs half before and half after, the odd one after; windows clip to `[start, end)` |
| `inputs.geolocation` | The role regrid takes `loc` from; defaults to the first sensor-space role in `inputs.roles` order ([03 §3](03-regrid-glt.md)). Must name a role |
| `inputs.index_location` / `inputs.source` | Both optional, at least one required. `index_location` is a **directory**; the index file inside has a fixed name (`granules.parquet`), so a user never names it. `source` for `kind: local` takes `root` plus either one `pattern` (honoured only when every role reads one collection) or `patterns`; for `kind: cmr` it takes `provider` (default `LPCLOUD`), `prefer` (`https` only; `direct` is refused at plan time) and the same `patterns` — legal in the model, required by the planner, and matched against each record's file names so an unlisted file is never indexed. `root`/`pattern` are `local`-only; `patterns` is refused for `stac`/`parquet`, which are not built ([12 §5–6](12-data-access.md)) |
| `band_aliases` | `band:` is a **0-based** index, validated against the reader's band count at plan time; `match:` selects the single band whose reported attribute equals the value (string comparison, or within `tolerance`) and fails unless exactly one matches ([11 §5](11-types.md)). EMIT L1B OBS: 0 path length, 1 to-sensor azimuth, **2 to-sensor zenith**, 3 to-sun azimuth, **4 to-sun zenith**, 5 phase, 6 slope, 7 aspect, 8 cosine i, 9 UTC time, 10 earth–sun distance |
| `granule_filter` | The four built-ins plus `product_version`, `collection_version` and `day_night`. `on_missing` is `reject \| keep \| fail`, `fail` when omitted — so `{max_solar_zenith: 70}` is valid and means `fail`; `on_missing` on `month_in` is a schema error, since nothing can be missing. A `{ref, params}` entry resolves a `GranuleFilter` plugin |
| `snapshot.layers.*.source` | A role or band alias (one namespace), the framework's `acquired` or `sensor_column`, or `scorer.<output>` — one of the scorer's declared `outputs`, computed by its `emit()`. A scorer layer is `kind: continuous` with no `bands` or `classes` and `dtype` omitted or equal to the output's, or `kind: categorical` with `classes: layer:<name>` naming a categorical layer read from a role, whose product ids the output holds; no role or alias may be named `scorer` or start with `scorer.` ([13 §2](13-snapshot-schema.md), [04 §4](04-cost-functions.md)) |
| `snapshot.layers.*.aggregate` | Parameters are validated per `(kind, method)`: `vote` takes `min_count` / `ignore` / `tie_break` / `weight` / `min_weight` / `min_count_unless_score`; `percentile` requires `p` in `[0, 100]`; `inverse_variance` requires `unc`; `conditional_on` and `spread` apply to any delivered continuous method and not to `none`. A parameter a method does not take is an error ([13 §4](13-snapshot-schema.md)) |
| `inputs.roles.*.resampling` | **Required** for an ortho-native role and **refused** for a sensor-space one, under [05 §2](05-ancillary-data.md)'s declared-never-defaulted rule: the framework warps an ortho role onto the block grid and will not guess how. Which roles are ortho is known statically, from the reader registered for the collection, so both are `validate_static` problems ([12 §2](12-data-access.md)) |
| `aux.*` | `uri` is one string **or a list**. A global raster ships as a tile set, so any AOI wider than one of its tiles needs several mosaicked; they composite later-over-earlier, so the order is part of the source's identity and reordering is a different artifact. No globbing — the URIs are written out, because discovering what a bucket holds is a listing. `kind` and `resampling` are both required and must agree. `continuous`, `categorical` and `vector` are built; a `vector` takes no `resampling`, requires `all_touched`, and may name an integer `burn` field. `table` is refused, as is `temporal` in any form, and any scheme other than `https://` and `file://` ([05 §6](05-ancillary-data.md)) |
| `budget.on_exceed` | `require_approval` (default) \| `fail` \| `warn` — §4 |

---

## 3. Composition

AMD's layered config is a good idea and we keep it. `amd config print -c base.yml -p
"mosaic<-v6<-filter-fit"` composes a base plus an ordered patch chain, so a variant is a patch
rather than a copied file that drifts.

```
stratum plan -m base.yaml -p zones-pilot -p scorer-v3
```

Implemented as an explicit ordered dict-merge **before** validation, so the merged document is
what gets validated and hashed. Lists replace rather than append — appending is convenient once
and confusing forever.

---

## 4. Budget as a first-class field

Not decoration. The planner computes the real fan-out — tiles × epochs × blocks × granules —
**before any compute is provisioned**, compares it to the ceiling, and on exceedance parks the
execution on a Step Functions task token awaiting human approval.

The difference between one zone and the globe is one line of YAML. A typo in a date range is
otherwise a five-figure mistake, and this pipeline actively invites that mistake.

`stratum plan` emits a **dry-run report** by default — tile count, granule count, estimated bytes
read, projected cache hit rate, estimated vCPU-hours — which should be reviewed in the PR
alongside the manifest diff.

**The gate as built** (`stratum/plan/run.py`, `stratum/executors/local.py`): `plan_run` never
raises on budget. It records `{over, problems, on_exceed}` in `plan.json` and the report,
`stratum plan` exits `2` when over, and `stratum run` refuses before the first stage unless
`on_exceed: warn`. The gate sits **before the data-dependent checks**: a plan that is over
budget and not `warn` stops there — frozen index, report and verdict written, `inspected:
false` in `plan.json`, no worker context, no work lists — so against a catalogue source it
downloads nothing ([12 §4](12-data-access.md)); `warn` proceeds through inspection and
staging. `require_approval` refuses too, naming `stratum approve` as the later slice
([08 §3](08-execution.md)); `warn` proceeds with the exceedance reported. `max_tiles` and
`max_granules` gate there. `max_vcpu_hours` gates a second time, after the work lists exist,
against the plan's central CPU-hour estimate ([08 §2](08-execution.md), *The run estimate*): an
over-budget plan is then fully written, work lists included, and `stratum run` refuses it the
same way. The report also carries the estimate's Lambda dollars, downloads and bytes written.
Whether the chosen executor can run the plan — disk, credentials, the worker function — is not a
budget question and not in the plan; it is preflight ([08 §1](08-execution.md)). Two selection rules sit in front of the count: the query bbox
is the AOI's enclosing box, but the selection is then **clipped to the AOI's tiles** and the
granules in the gap are reported as a "meets a tile of the AOI" filter row, so `granule_count`
and the budget count what a work item can actually read ([02 §6](02-granule-index.md)); and an
empty selection is a `PlanError` ("no granule survives selection"), not an empty plan — the
data-dependent checks need a sample granule, and an empty run is almost always a wrong `aoi` or
`time`.

---

## 5. Validation at plan time

Everything below fails in the plan stage, loudly, while it is cheap:

- schema validity (Pydantic v2) with precise error locations;
- named scorer/reducer/mapper/mask plugins resolve, and versions are recordable;
- `grid.regrid_method` is one a worker implements: `warp_embedded` is in the schema because
  [03 §3](03-regrid-glt.md) specifies it, and is refused until it is built;
- every plugin's `required_roles` present in `inputs.roles`;
- every role's `collection` resolves to exactly one registered `GranuleReader`, and its `var`
  exists in that reader's variables ([12 §7](12-data-access.md)); a collection the index holds
  under more than one `collection_version` is pinned with `version:`;
- every asset URI scheme is supported and credentials for it are obtainable now;
- every plugin's `required_aux` declared in `aux` — undeclared reads are refused
  ([05 §5](05-ancillary-data.md));
- aux sources exist and are readable;
- `kind`/`resampling` consistent for each aux source, the source's scheme stageable, and every
  alias a plugin's `required_aux` names actually declared;
- `resampling` present on every ortho-native role and absent from every sensor-space one;
- `capability` and `halo` consistent with `block_size`;
- `window >= every`, and `deliver.align` is `exact` only when `window == every`;
- `deliver.every` and `deliver.window` are whole multiples of `epoch` — **unless** every period
  is the same fixed window (`align: exact`, `window == every`), in which case an epoch that does
  not divide them is allowed and the trailing **partial epoch is dropped**. This is what lets
  `epoch: P1W` deliver `P1Y`: a year is 52 weeks and a day, so counting epochs cannot place the
  period and it is placed in time instead, taking the 52 whole weeks and discarding the 53rd.
  A rolling window is still refused, because it would slide by a non-whole number of epochs and
  no two products would carry comparable evidence.
  An epoch is the voting unit, so a short one would cast a vote backed by less evidence than
  every other vote in the product; dropping it costs at most one epoch at a ragged window edge.
  `stratum plan` **warns** and names what it dropped, in the log and in `report.md`, because a
  ragged window is nearly always an off-by-one in `time.end` rather than an intention.
  Granules acquired in a dropped partial epoch are dropped with it, as a reported selection
  row (`falls in a whole epoch`); a granule outside *every* epoch, whole or partial, is still
  a refusal;
- the snapshot schema resolves: every layer `source` names a role or alias (or `acquired`, or a
  `scorer.<output>` the scorer declares, typed from its `BandSpec`), every categorical
  layer's enumeration resolves to **exactly one** row per member in each contributing granule's
  embedded table — matched on attributes, never on positional index — `conditional_on` and `unc`
  name declared layers, and every class a render's `colors` names exists in the enumeration
  ([13](13-snapshot-schema.md), [07 §6](07-output-mapping.md)). The product-wide
  `outputs.colors` is exempt: it is shared across bands and products, so a name a band's table
  lacks is dropped for that band ([07 §3](07-output-mapping.md));
- the contributing granules' class tables **agree by fingerprint**, or a cross-vintage remap is
  explicitly permitted ([11 §9](11-types.md));
- filter `on_missing` policy explicit;
- **the vintage check** is that fingerprint agreement. A disagreement fails the plan unless
  `allow_mixed_vintage: true` is set with a documented reason, and then only if every raw table
  resolves fully into the enumeration ([13 §3](13-snapshot-schema.md)); `build_version` is
  reported, not pinned ([02 §3](02-granule-index.md)). The plan reads one table per
  `class_table.identity` group, or every granule's without one; each worker confirms its own
  granule's table before use ([12 §7](12-data-access.md));
- every `class_table.identity` name is a granule column or an attribute some contributing
  granule carries;
- budget present and non-infinite.

### Where each check lives

Three layers, in the order a manifest meets them:

| Layer | Checks | Reports |
|---|---|---|
| **Models** (`stratum/manifest/models.py`) | The shape of one block: types, enumerated values, which fields go together, aux `kind`/`resampling` agreement, the time rules, a categorical layer needing `classes`, `mixed_vintage_reason` | The first failure, with a location |
| **`validate_static`** (`stratum/manifest/validate.py`; `stratum validate`) | Every cross-block reference, with no data: role/alias collision; `alias.role` and `geolocation` declared; scorer/mask/filter/mapper refs resolve and accept their params; `required_roles` in roles or aliases; `required_aux` in `aux`; scorer `halo` vs `block_size`; scorer `capability`; scorer `required_layers` name snapshot layers that are not its own outputs; scorer `outputs` are unique float `BandSpec`s with an `emit()`; no role or alias uses the reserved `scorer.` prefix; layer `source` in the namespace, and a `scorer.<output>` source names a declared output as one continuous band of its dtype, or as a categorical band whose `classes: layer:<name>` names a categorical layer read from a role; a categorical source role declares a `class_table` whose attributes cover `match_on`; `conditional_on` names another *delivered* categorical layer and `unc` another continuous one; `ignore`/`colors` name enumeration classes; render targets a delivered band named after a snapshot layer of the right kind, whether the built-in reducer or a plugin delivers it; `outputs.colors` loads; `alpha_from` names a band the reducer actually delivers; zones resolve | Every problem, as a list |
| **Planner** (`stratum/plan/run.py`) | What needs data: the collection resolves to one reader; `var` exists in its `variables()`; band aliases resolve against a real granule's `VarSpec`; per-granule enumeration resolution and fingerprint agreement; a collection under several `collection_version`s is pinned; every granule provides an asset for every role that will be read | `PlanError` |

`validate_static` instantiates the scorer and masks with their params to read `required_roles`,
`halo` and `capability`, so a plugin constructor with side effects runs at validation; the
shipped plugins are pure. The checks that the slice cannot back are refused *here* rather than
in a worker: `aux` (and any `required_aux`), `formats: [netcdf]`, a `reducer:` block, a
`tile` scorer (`streaming` and `stack` are built; any other `capability` is refused as not one). `-p` patches, `threshold`/`composite` mappers and `class_table.source:
file` raise `NotImplementedError` naming their section.

### Hash and run id

`manifest_hash` is `canonical_hash` of the merged document as the models dump it — key order
in the YAML never changes it, `deliver` always in long form — **plus** `resolved_refs`: the
fingerprint of every enumeration a `@ref:` resolved to. Editing a classes file under the same
path therefore yields a new `run_id`, as [00 §5](00-overview.md) invariant 4 requires; a manifest
without `@ref:` hashes as its document alone. The zone registry's contents do not enter the
hash. `run_id` is `f"{run_label}-{YYYYMMDD}-{hash[7:15]}"` — the YAML `run_id`, the UTC date the
run was planned, and the first eight hex digits after the `sha256:` prefix.

The **hash is the identity**: edit the manifest and the run lands in a different directory, which
is what stops a changed vote threshold overwriting the product before it ([00 §5](00-overview.md)
invariant 4). The **date carries no identity** — it is in front of the hash only so that a listing
of `runs/` or `products/` sorts a label's runs in the order they were made, and nothing keys off
it. Two consequences worth stating: re-running an unchanged manifest on a later day writes a new
run and product directory (every regrid, resolve and reduce item is still a cache hit, because
cache keys never contain `run_id`); and `Manifest.run_id_on(day)` takes the date explicitly, so
`plan_run` can freeze one from the same clock reading it records as `planned_at` and a run
started seconds before midnight cannot straddle two directories.

---

## 6. Open questions

1. ~~YAML or TOML?~~ **Resolved:** YAML, with a strict loader and no implicit typing.
2. ~~Should `aoi.zones` resolve from a checked-in registry, or take inline geometry?~~ **Resolved:**
   a checked-in registry, so runs are comparable and names stable — `aoi.registry`, a YAML of
   `name → [w, s, e, n]` relative to the manifest (`examples/zones.yaml`).
3. ~~Do we version the manifest schema itself, so old manifests keep parsing?~~ **Resolved:** yes —
   `schema_version` at the top, `1.0`; any other value is refused.
4. ~~Should `run_id` be user-supplied or derived from the manifest hash?~~ **Resolved:** both:
   `{label}-{YYYYMMDD}-{hash[7:15]}` (§5) — the date added 2026-09-14, for sorting only.
5. `aoi.geometry` — a polygon file — appears in the example on the site but is not modelled;
   `extra="forbid"` rejects it. Add it when a consumer needs it.
6. ~~`EMITL1BOBS` is a local collection name only: CMR has no such short name — the OBS file is
   the second asset of an `EMITL1BRAD.001` record.~~ **Resolved:** the manifests, the reader
   registry and the index all say `EMITL1BRAD`; the geometry role is
   `{collection: EMITL1BRAD, asset: OBS, var: obs}` and `patterns` lists only the OBS asset, so
   the 1.85 GB RAD file is never indexed or fetched ([12 §5](12-data-access.md), question 7).
   Two neighbouring facts fixed at the same time (verified against CMR 2026-09-02):
   `EMITL2AMASK` is published at collection version `002`, so the mask role pins
   `version: "002"` — the live case for the pin in [02 §5](02-granule-index.md); and
   `EMITL2BFRCOV.001` ships per-fraction GeoTIFFs (`FRCOVBARE`, `FRCOVPV`, `FRCOVNPV`, each with
   an `UNC` twin, plus `FRCOVQC`), so the frcov role names `asset: FRCOVBARE` — the reader for
   those files is not built.
7. The zone registry's contents are not in the manifest hash, so moving a zone's box keeps the
   `run_id`. The frozen index still changes, and provenance records it; whether run identity
   should track the registry the way it tracks `@ref:` enumerations is a one-line change in
   `Manifest.document()` if wanted.
