# 04 — Cost Functions and Plugin Contracts

**Status:** draft · **Depends on:** [00](00-overview.md), [01](01-grid-tiling.md) ·
**Depended on by:** [05](05-ancillary-data.md), [07](07-output-mapping.md), [08](08-execution.md)

The five science hooks, their contracts, how they are registered and resolved, and how the
framework decides where to run them. The two *access* hooks — `GranuleSource` and `GranuleReader` —
are a separate tier and live in [12](12-data-access.md): they add a data source rather than
changing an answer.

---

## 1. Why five hooks and not one

The decisions a mosaic makes have wildly different cost profiles and run at different stages.
Collapsing them into one interface forces the cheapest to pay the price of the most expensive.

| Hook | Stage | Granularity | Cost | Decides |
|------|-------|-------------|------|---------|
| `GranuleFilter` | 1 plan | per granule | µs, no IO | Which granules are candidates |
| `PixelMask` | 3 resolve | per granule × block | vectorized | Which pixels are eligible |
| `Scorer` | 3 resolve | per tile × epoch × block | vectorized | **Which observation wins** |
| `Reducer` | 4 reduce | per tile × block | N = #epochs | How epochs collapse through time |
| `OutputMapper` | 5 publish | per tile | presentation | What the result looks like |

The first four decide *which observation wins*; the fifth decides *what it looks like*.
`OutputMapper` is specified in [07](07-output-mapping.md) and only summarized here.

Two consequences worth stating:

- **Rejecting early is free.** A `GranuleFilter` prunes before a byte is read. The same predicate
  applied at pixel level costs a download, a regrid, and a scoring pass.
- **Masking is not ranking.** `PixelMask` returns a boolean; it never expresses preference. Mixing
  the two is how "this pixel is unusable" quietly becomes "this pixel is merely worse".

---

## 2. `GranuleFilter`

Runs against the index in the plan stage, before any pixel IO.

```python
class GranuleFilter(Protocol):
    def keep(self, granules: GranuleFrame) -> BoolArray:
        """Vectorized over the whole candidate frame. True = keep."""

    def describe(self) -> str:
        """One line for the run report, e.g. 'cloud_fraction <= 0.5'."""
```

`GranuleFrame` is the index as a dataframe: `granule_id`, `datetime`, `footprint`,
`cloud_fraction`, `build_version`, `collection`, asset URIs, the source's verbatim `attributes`, plus
whatever else the index carries.

### Exclusions must be reported by reason

V002's cloud filter is:

```python
if 'Total Cloud Fraction' in feat['properties'] and feat['properties'][...] <= max_cloud_fraction:
```

A granule whose record *lacks* the key is dropped silently — indistinguishable from "too cloudy",
with no warning and no count. That is data loss with no signal.

**Requirement.** The filter chain records, per filter, how many granules it removed and why, into
the run report. Missing metadata is an explicit policy in the manifest
(`on_missing: reject | keep | fail`), never the accidental result of a truth-test. Default is
`fail` at plan time — loudly, while it is cheap to fix.

### Temporal range lives here — and it is not just start/end

The "limit the temporal range" requirement is a `GranuleFilter`, not pipeline code. EMIT-AMD
applies none at all and hands every observation ever acquired to the stacker. For a versioned
annual product the range must be declared, pinned, and recorded.

Two distinct capabilities, and only the first is obvious:

| Filter | Expresses |
|---|---|
| `start` / `end` | An absolute interval — the mission window, or one delivery year |
| `month_in: [8, 9, 10, 11]` | A **recurring seasonal** window |

The seasonal form matters because the useful window recurs annually: taking August–November
scenes over the Western US avoids peak vegetation without discarding whole years. A start/end
range cannot express that, and building it out of many disjoint intervals is miserable.

### Vintage agreement is checked, not assumed

Reprocessing of the entire catalog begins ~Sept 2026 and takes ~75 days, regenerating every
mineral map against Tetracorder 6 with updated reflectance — **and the mineral classes shift**.
For that window the archive is mixed-vintage, and an unpinned run will silently blend two
incompatible products into a result that looks entirely plausible.

The check is on the **class table**, not the build number: plan-time validation fails if the
frozen index's granules carry class tables that disagree by fingerprint, unless the manifest
explicitly opts in. `build_version` is filterable and reported, but one collection already spans
eight builds, so pinning one is not the guard. See [02 §3](02-granule-index.md).

---

## 3. `PixelMask`

Runs in resolve's read path, before an observation reaches the stack, so a masked pixel never
enters it. Regrid does not see masks ([03 §5](03-regrid-glt.md)). Masks compose by
conjunction: a pixel is eligible only if every mask in the chain admits it.

### Two coordinate spaces

Some masks are naturally expressed in **map geometry** (this location is water) and some in
**sensor geometry** (this detector column is unreliable). The contract must admit both, because
the second cannot be expressed after regridding has discarded the source column.

```python
class PixelMask(Protocol):
    space: Literal["map", "sensor"] = "map"
    required_roles: tuple[str, ...] = ()
    required_aux:   tuple[str, ...] = ()      # map-space only - see below

    def valid(self, obs: ObsWindow, aux: AuxAccessor) -> BoolArray:
        """(H, W) bool. True = usable.
        space="map"    -> obs is on the block grid, post-GLT.
        space="sensor" -> obs is in raw (downtrack, crosstrack) geometry, pre-GLT.
        """
```

Sensor-space masks are applied to the sensor window before the gather through the GLT; map-space
masks to the block after it ([12 §2](12-data-access.md)). Neither touches the GLT, which is why the
mask spec is not in its key. (Sensor masks *could* be evaluated in map space by thresholding GLT
band 1, which holds the source column — but that is a trick, and it fails for any mask needing raw
values rather than raw indices. Applying them on the sensor window is honest and simpler.)

**Only a map-space mask may declare `required_aux`.** Aux is on the block grid by definition
([05 §1](05-ancillary-data.md)), so a sensor-space mask — which sees `(downtrack, crosstrack)` —
could not use it even if it were handed one; `validate_static` refuses the combination and
resolve passes such a mask `NullAux`. A map-space mask's aux enters the **masked observation**
key as well as the snapshot key ([06 §2](06-caching.md)): a mask that thresholds a water raster
is determined by that raster, and neither `pixel_mask_spec` nor `mask_plugin_version` would
notice it changing.

### Built-in EMIT masks

Instrument knowledge belongs in `stratum_emit`, not in user config. Per the science lead at the Mines tag-up:

The `ref:` column is what a manifest writes; the class is where the code lives. They are
connected by an entry point in the plugin's `pyproject.toml`, and `stratum plugins list` prints
the live mapping for the installed environment — which is the authority, since a deployment may
carry plugins this table does not know about.

| `ref:` | Class | Space | Needs | Behaviour |
|---|---|---|---|---|
| `edge_trim` | `EdgeTrim` | sensor | — | Drop the outer **7 columns** each side (5 minimum). Every column is a different detector; the outermost are unreliable. |
| `slit_dust` | `SlitDust` | sensor | — | Drop 2–3 columns at cross-track centre. Mostly cleaned up upstream; off by default. |
| `l2a_standard` | `L2AStandard` | map | `mask` role | Flags chosen by name: `cloud`, `cirrus`, `water`, `spacecraft`, `dilated_cloud`, `spectf_cloud`; the default four are AMD's `filter-clouds-1-4` semantics. A flag the granule's mask does not carry fails (V003 has no spacecraft flag). `spectf_buffer: N` also drops cells whose "SpecTf-Buffer Distance" is in [0, N] sensor pixels; −1 in that band means no cloud within the product's cap |
| `soil_fraction` | `SoilFraction` | map | `frcov` role | Require soil fraction ≥ threshold. See §4. |
| `cos_i` | `CosineI` | map | `cos_i` alias (L1B OBS band 8, 0-based) | Require cos(i) ≥ `min_cos_i` (0.3); non-finite is invalid. `i` is the angle between the sun and the local surface normal, so this drops sun-grazed slopes as well as low sun. `alias` renames the band it reads. |
| `landcover` | `Landcover` | map | an **aux** alias | Drop cells whose land cover cannot carry a surface mineral signal — open water, built-up, closed canopy. Classes are named, not numbered; `codes` defaults to ESA WorldCover's and **must** be passed for any other product ([05 §7](05-ancillary-data.md) question 4). |
| `region` | `Region` | map | a **vector aux** alias | Drop cells by whether a declared vector source covers them ([05 §2](05-ancillary-data.md)): `drop: inside` for outlines of ground to leave out (lakes, reservoirs), `drop: outside` for an outline of the ground to keep (a land outline, so a coastline removes open ocean). `drop` is required. |

**No along-track trimming.** EMIT is a push-broom collecting one continuous strip; granule
boundaries in the along-track direction are a download convenience with no physical meaning, so
top/bottom edges are sound. Trimming them would discard good data.

AMD's flag semantics (`Cloud flag`, `Cirrus flag`, `Water flag`, `Spacecraft Flag`, optionally
`Dilated Cloud Flag`) remain expressible directly in config. The science team's additions — snow,
high vegetation — enter as further chain entries, several needing aux data rather than the L2A mask.

---

## 4. `Scorer` — the cost function proper

```python
class Scorer(Protocol):
    capability: Literal["streaming", "stack", "tile"]   # absent -> "streaming"
    halo: int = 0
    required_roles: tuple[str, ...] = ()
    required_aux:   tuple[str, ...] = ()
    # optional, read with getattr(..., ()):
    # required_layers: tuple[str, ...] = ()   snapshot layers read through obs.layer(name)
    # outputs: tuple[BandSpec, ...] = ()      per-cell values emit() delivers (below)
    # def emit(self, obs, aux) -> Mapping[str, Array]

    def score(self, obs: ObsWindow, aux: AuxAccessor) -> FloatArray:
        """Higher wins. NaN marks a cell this observation may not occupy."""
```

A class that declares no `capability` is a streaming scorer. `required_layers`, `outputs` and
`emit` are optional and not members of the runtime-checkable `Protocol` (declaring them there would
make them mandatory); every name in `required_layers` must be a snapshot layer that is not the
scorer's own output, which `stratum validate` and the resolve context both check.

### What the scorer writes: the snapshot schema

A scorer decides *which observation wins*. It does not decide what is recorded about the winner —
that is the **snapshot schema**, declared once in the manifest and constant for the run
([13](13-snapshot-schema.md)). The framework takes the argmax of `score()`, gathers every layer the
schema declares from the winning observation, resolves categorical layers into the product's
enumeration, and writes the snapshot. A scorer therefore works with any schema and a schema with
any scorer.

```python
class MinViewZenith:
    capability = "streaming"
    required_roles = ("geometry",)

    def score(self, obs, aux):
        return -obs["view_zenith"]
```

The framework adds two layers to every snapshot without being asked:

| Layer | Content |
|---|---|
| `score` | The winning score. Non-optional — "why did this pixel win?" must be answerable ([03 §2](03-regrid-glt.md)). |
| `valid` | Whether any observation occupied the cell at all ([11 §2](11-types.md)) |

**Selection semantics are unchanged.** `score()` ranks, the framework takes the argmax and gathers
the schema's layers from the winning row. In `stack` mode the score is `(N, H, W)` and the gather is
along axis 0.

**Cost is in layer count, not observation count.** In streaming mode the framework holds the running
best score plus the layers of the current best, so memory is `O(block × n_layers)` and independent
of how many observations overlap. Snapshot width is cheap; it does not reintroduce the memory
profile that block decomposition exists to avoid. Storage is not free, though — these are cached
artifacts, so declare what the reduction needs and not more.

The schema's `layers_hash` enters the snapshot cache key ([06 §2](06-caching.md)): changing what a
snapshot holds changes the artifact; changing how it is aggregated does not.

### Scorer-emitted layers

Schema layers copy existing bands from the winning observation. A layer the scorer *computes* — how
many looks agreed on the winning class, the vote share behind it, a per-look quality figure — comes
from two optional members and a schema spelling:

```python
    outputs: tuple[BandSpec, ...] = ()

    def emit(self, obs, aux) -> Mapping[str, Array]:
        """A value for each declared output, computed from the same obs score() saw."""
```

```yaml
snapshot:
  layers:
    mode_votes: {kind: continuous, source: scorer.mode_votes, aggregate: {method: best}}
```

| Aspect | Rule |
|---|---|
| Spelling | `source: scorer.<output>`. `scorer.` is a reserved prefix in the one namespace ([13 §2](13-snapshot-schema.md)): no role or alias may be named `scorer` or start with `scorer.`. |
| What a layer may be | One band. `outputs` entries are `BandSpec`s with unique names and dtype `float32` or `float64`. **Continuous:** the layer declares `kind: continuous`, no `bands`, no `classes`, and `dtype` omitted or equal to the output's; the planner fills the layer's `dtype` from the `BandSpec`. **Categorical** *(built 2026-10-29)*: `kind: categorical` with `classes: layer:<name>`, naming a categorical layer read from a role. The output's values are product ids of that layer's enumeration - what `obs.layer(name)` gives the scorer - so the layer shares its class table and needs no remap: a scorer never sees a raw class, which is what a per-granule remap would be for. Stored `uint16`; NaN, a negative value or anything at or above 65535 becomes the categorical nodata. This is how a `stack` scorer delivers a consensus class, such as each group's mode, rather than only the class of the look it selected. |
| When `emit` runs | Iff the schema has at least one `scorer.*` layer — a scorer whose outputs nobody declared is never asked — and then once per `score()` call, immediately after it, with the **same `obs` object** and no other call on the instance in between. A scorer may therefore memoise work in `score()` (keyed on `id(obs)`) and reuse it in `emit()`. On an empty `stack` block neither is called. |
| Return | A mapping with **exactly** the declared output names; a missing or extra name is a `ValueError`. Values are numeric arrays; masked values become NaN. |
| Shapes: streaming | `(H, W)` per call — a per-observation value. The framework records it wherever that observation takes the cell, so the snapshot holds the winner's value. |
| Shapes: stack | `(N, H, W)` is per observation and the framework keeps the winning row. `(H, W)` is **per cell** — a property of the whole stack, such as the weighted vote count of the modal class — and is taken as-is. Anything else is a `ValueError` naming both accepted shapes. |
| Where written | Only at cells some observation won; NaN elsewhere. `valid` is the snapshot's contract, and reduce masks on it anyway. |
| Reduce, publish | A scorer layer is a continuous layer like any other: aggregated by its declared `aggregate`, delivered as `<layer>` and `<layer>_n`, renderable, usable as `alpha_from`. Nothing downstream knows where it came from. |
| Cache identity | Through `layers_hash` only ([06 §2](06-caching.md)): `LayerSpec.identity()` already carries the layer's name, source and dtype, so adding, renaming, re-sourcing or re-typing a scorer layer moves every snapshot key. The code of `emit()` is covered by `scorer_version` exactly as `score()`'s is. A run without scorer layers has the keys it had before this existed. |

**A whole-stack property is allowed (decided).** A `stack` scorer may emit a per-cell value that
belongs to no single observation. It does not blur the scorer/reducer split: the value is still
recorded per epoch, beside the winner, and how it aggregates through time is the reducer's business
like every other layer.

Still open:

- `runner_up_score` is framework-knowable — the selection loop has it — and may belong as a
  built-in source beside `acquired` rather than as plugin output. `acquired` already settled
  `source_granule` (2026-10-07): to the second it names the granule, and `granules.json` maps it back
  ([13 §2](13-snapshot-schema.md), [10 §3](10-provenance.md)).
- Per-candidate evidence, the strongest motivating case for classify-last, needs a decision about
  representation (one band per candidate? a ragged structure?) that is premature without a reducer
  that consumes it. An output is one band per cell, so `emit()` cannot carry it.

**Consequence to accept knowingly:** classify-last — aggregating per-candidate evidence across
epochs and classifying the aggregate, rather than voting on labels — is still **not expressible**.
A reducer cannot recover evidence a snapshot never stored, and a scorer output is a single band.

### Execution modes

`capability` is a promise about what the scorer needs to see, and it determines both memory
behaviour and where the work runs.

| Capability | Called | Memory | Enables | Example |
|---|---|---|---|---|
| `streaming` | once per granule | O(block) | memory independent of N | min view zenith |
| `stack` | once with all observations | O(block × N) | cross-observation reasoning | median, consensus |
| `tile` | once per whole tile | O(tile × N) | global spatial context | segmentation |

`streaming` is the V002 shape: a running best-score array, updated granule by granule, memory
independent of how many observations exist. That property is worth preserving and the framework
must keep it available.

`stack` is the AMD shape: nothing is discarded, so any reduction is expressible. It is what
mode-through-time needs, and block decomposition ([01](01-grid-tiling.md)) is what keeps it
affordable.

`tile` is the escape hatch. It routes to Batch and gives up block parallelism.

**Built:** `streaming` and `stack`. `tile` is refused by `stratum validate` ("a later slice") and by
the resolve context (`NotImplementedError`); any other value is refused as not a capability.

#### `stack`, as built

| Aspect | Rule |
|---|---|
| N | Every observation whose GLT reaches the block's halo window and whose read is not empty, in candidate order `(datetime, granule_id)` — exactly the set the snapshot key's `obs_keys` names. A look the masks emptied is still a row; its `valid` row is all false. |
| Reads | One granule at a time, through the same read path as streaming, sensor and map masks applied per observation. Each result's block window is written into row *i* of `(N, H, W[, B])` buffers and the per-granule arrays are dropped. No granule is read twice and no full granule is ever held. |
| What is kept | The roles the scorer's `required_roles` name (whole); an alias it names whose role is not kept (that one band, copied, so an 11-band array is not pinned by a one-band view); every schema layer's value; `valid`; `interpolated`. Aliases of a kept role are views of it. A continuous layer with no `bands` subset whose `source` is a kept role or alias holds no buffer of its own: its value *is* that band, so `obs.layer(name)` is served from the kept one. `obs[name]` for anything else raises `KeyError`, as it does for an undeclared name in streaming. |
| Dtype | A buffer takes the first row's dtype and is promoted (`np.result_type`, value-preserving) when a later row brings a wider one — granules of different product versions need not agree — so no row is truncated by the buffer before the gather casts it. |
| Read-only | Every kept buffer is read-only before the scorer sees it: one buffer backs `obs[...]`, every `obs.at(i)` view and the gather, so a write would change what the snapshot records. |
| The call | `score(obs, aux)` once per block. Return `(N, H, W)`, row *i* for `obs.granules[i]`; anything else is a `ValueError`. Cast to `float32` with masked → NaN, as streaming. |
| Argmax | Candidates are `valid & ~isnan(score)`. The highest candidate score wins; equal maxima go to the lowest row, the earliest look — what streaming's strict `>` yields. The maximum is found first and matched second, so a best of `-inf` still picks a candidate and never an invalid row 0. |
| Gather | Every schema layer from the winning row at won cells, cast to the layer's dtype; the empty-layer band count rule is streaming's. |
| Empty block | N = 0: `score()` is not called and the snapshot is the all-nodata one streaming writes. |
| Halo | Buffers are the halo window; the score and argmax run over it; the result is trimmed to the core. Seam invariance holds by the same argument as streaming. |
| Memory | `O(N × halo block × kept bytes per cell)`. `block_size` is the knob; the plan report prints the peak ([08 §2](08-execution.md)). |

The invariant that guards it: a stack scorer that loops `for o in obs` over a streaming scorer
writes snapshot files byte-identical to that streaming scorer's, ties, NaN, `-inf`, halo and masks
included.

### `ObsWindow`

Bands are addressed by role-derived alias, never index, so a scorer is portable across
instruments — the manifest maps aliases to bands per collection.

```python
obs["view_zenith"]        # (H, W) float, this block only
obs.granule.datetime      # metadata
obs.granule.cloud_fraction
obs.grid                  # this block's transform and CRS
obs.coords.lon            # every cell's centre; also .lat, and .x/.y in the grid CRS
obs.epoch                 # the epoch being resolved
obs.n                     # observation count — 1 when streaming, N when stacked
obs.layer("mineral_1")    # a snapshot layer's gathered value: product ids for a categorical layer
obs.layer_classes("mineral_1")   # that layer's product class table: class NAME -> the id above
```

In `stack` mode the same accessors return a leading observation axis: `(N, H, W)`, and
`obs.granule` is `None` — also at N = 1, so a stack scorer cannot silently depend on it;
`obs.granules` holds all N. To work per observation without giving up the stack:

```python
for o in obs:             # each o is obs.at(i): (H, W) views of row i, o.granule set, o.n == 1
    ...
obs.at(-1)                # the latest look
```

These are views of the kept rows — no copy and no re-read. `obs.layer(name)` exists in both modes
and only for scorers: layers are gathered after the map masks run, so a mask calling it gets
`KeyError`. A mode over classes is a mode over **product ids**; with `classes: source` those are the
raw keys. `obs.layer_classes(name)` is the categorical layer's product class table, the same in
both modes, so a scorer takes class **names** as parameters and resolves them to ids itself
([13 §3](13-snapshot-schema.md)); hard-coding an id would silently mean another class in the next
vintage.

### Shipped scorers

Same convention as the masks above: `ref:` is what a manifest writes, the class is where the code
lives, and `stratum plugins list` is the authority for the installed environment.

| `ref:` | Class | Needs | Picks |
|---|---|---|---|
| `min_view_zenith` | `MinViewZenith` | `geometry` | The most nadir look. V002 parity. |
| `max_band_depth` | `MaxBandDepth` | `mineral_depth` | The deepest absorption feature. A trial scorer, not a product one — it is the wrong bias for a base map, and it exists because a directory of L2B granules with no OBS beside them is the common local case. |
| `prefer_bare_earth` | `PreferBareEarth` | `frcov`, `solar_zenith` | The best-exposed, best-lit look. **No view-zenith term.** |
| `bare_earth_nadir` | `BareEarthNadir` | `frcov`, `solar_zenith`, `view_zenith` | The same, plus a nadir term. `nadir_weight: 0` reproduces `prefer_bare_earth`. |
| `low_vegetation_nadir` | `LowVegetationNadir` | `pv`, `solar_zenith`, `view_zenith` | Bare earth defined as green vegetation at most `max_pv` (0.40), ignoring NPV. Cover is `1 - PV`; same tie-breakers as `bare_earth_nadir`; `vegetated_weight` grades a greener look instead of refusing it. |
| `mode_gated_select` | `ModeGatedSelect` | two categorical snapshot layers (`required_layers`); per weighted metric, the bands below | **`stack`.** The best look among those agreeing with the cell's joint (group 1, group 2) mode. See below. |
| `matched_filter` | `MatchedFilter` | a reflectance role whose reader reports per-band `wavelength` (`EMITL2ARFL`) | **A continuous output, not a pick.** A continuum-removed matched filter for a packaged target spectrum against a local, overlap-blended background; the score is only how much background stands behind each estimate. `halo = 2 × stride`. See below. |
| `cleanest_nadir` | `CleanestNadir` | `geometry`, **aux** `slope` + `snow` | Nadir-preferring, penalised for steep terrain, rejecting snow. **Cannot run yet**: it calls `aux.raster("snow", date=…)` and `temporal` date-keying is refused ([05 §2](05-ancillary-data.md)). |

#### `mode_gated_select`

A `stack` scorer: with `epoch: P1Y` its argmax is one selected scene per cell for the year, and
`acquired` names it. Per block, over the N looks:

| Step | Rule | Parameters (default) |
|---|---|---|
| Key | Each look's (group 1, group 2) product-id pair from `layers`. `g2_mask_classes` first turns group 2 into `none` where it is a listed class, leaving group 1 alone. | `layers` (`[mineral_1, mineral_2]`), `key` (`joint`; `independent` votes each group alone), `g2_mask_classes` (`[]`) |
| Vote | A valid look votes when either group detects (id > 0) and neither holds a class in that group's `ignore` list; an ignored look still counts in `n_valid`. Under `independent` an ignored class abstains in its own group only and the look's other group still votes (it still never passes the gate, below). Under `joint`, a look detecting one group only votes `partial_vote_weight`. `vote_weight: score` scales every vote by the look's quality, 1 − penalty, so fewer but better looks can outvote more poorer ones, raised to `vote_power` to sharpen it (the averaged penalty spans little between looks); `min_count` still counts looks. `nondetect: vote` makes a valid look that saw nothing a voter for `none` (id 0), so one stray detection among looks that saw nothing loses; `abstain` lets only detections vote. | `ignore` (`{g1: [], g2: []}`), `partial_vote_weight` (0.01), `vote_weight` (`count`), `vote_power` (1), `nondetect` (`abstain`) |
| Mode | Most votes. Ties: `weighted` takes the key of the tied look with the lowest penalty + `partial_tie_penalty` if partial; `combine` the key of the look the Combine step puts first among the tied looks, with that penalty breaking the combination's own tie; `earliest`, `latest`; `nodata` leaves the cell unoccupied. A mode held by fewer than `min_count` looks leaves the cell unoccupied, or with `below_min_count: none` makes that group's answer `none` and gates on it, so the looks that saw nothing qualify. No voter: no gate. Under `independent` a suppressed mode (thin, or a `nodata` tie) costs only its own group: that group's `mode_N` is NaN and it gates nothing, and the cell is unoccupied only where both groups are suppressed; the class gathered from the selected look in the suppressed group is whatever that look holds, so `min_count` guarantees `scorer.mode_N` and not a layer gathered from the winning look (a one-look detection with the best geometry is delivered there, at `agreement` 1). | `tie_break` (`weighted`), `partial_tie_penalty` (0.05), `min_count` (1), `below_min_count` (`nodata`) |
| Gate | `hard`: a look off the mode may not occupy the cell (NaN). `soft`: it is ranked with `soft_penalty` added. A look holding an `ignore`d class never matches, also where the cell has no mode, so the hard gate never delivers an ignored class. The per-group `ignore` changes the vote only: where every look carrying one group's mode holds an ignored class in the other, the hard gate leaves the cell unoccupied (its `mode_N` is lost with it — scorer outputs are written where a look won), and the soft gate occupies it with the best look, ignored class included. Under `independent`, a look must carry each group's mode (a group with no voter imposes nothing), so a hard gate can leave a cell where no single look carries both unoccupied. | `gate` (`hard`), `soft_penalty` (10) |
| Penalty | Per metric a value in [0, 1], 0 best; a value the look cannot derive (below: id 0, grazing airmass, no `cloud_fraction`) scores 1. Fill in a band a weighted metric reads is not that case: required roles decide `valid`, so it removes the look from the vote and from selection, and a granule with no asset for the role is dropped at plan. `fixed` clips `(x - lo) / (hi - lo)` (flipped where higher is better); `rank` is the look's average rank among the cell's valid looks over (n − 1). Weighted sum with positive weights renormalised to 1. Under `combine: weighted`, score = −penalty. | `normalize` (`fixed`), `weights` (0.2 each), `bounds`, `aliases` |
| Combine | How the looks that pass the gate are ordered. `weighted`: by the penalty sum. `borda`, `copeland`, `hybrid`: each positively weighted metric is one unweighted ballot ranking only the looks that pass the gate, by its penalty. `borda`: most Borda points (a ballot gives its best of n candidates n − 1, its worst 0; tied penalties share the average). `copeland`: most pairwise wins (a pair goes to the look more ballots rank strictly better; an even split gives each 0.5). `hybrid`: Borda, then Copeland among the Borda-tied. Each then breaks a tie by the penalty sum, then the earliest observation. Score = −(the look's dense rank in that order), so only order is meaningful. Only under `gate: hard` (refused otherwise): under a soft gate every valid look is a candidate, and Borda is not independent of the looks on the ballot, so ranking all of them is not a ranking of the agreeing ones. | `combine` (`weighted`) |
| Select | `cell` (default): one look per cell, as above. `group`: each group picks its OWN look, so the two groups of a cell may come from different scenes. Per group the penalty reads that group's band alone for `bd_unc`, `fit` and `banddepth` (not the mean of the two), the vote and its tie-break use that penalty, and the group's look is the lowest-penalty valid look holding the group's answer - its mode, or `none` where the group has no voter. `gate` is unused: nothing links the groups. The score the framework sees ranks group 1's look first and every other valid look `soft_penalty` behind, so the schema's gathered layers and `acquired` are group 1's look. Needs `key: independent` and `combine: weighted` (refused otherwise). | `select` (`cell`) |
| Cloud vote | `cloud_vote_power` > 0 multiplies every look's vote by (1 − cloud probability) raised to it, in any `key` or `select`; a look with no cloud probability is not scaled. It makes the `cloud_prob` alias a required role whatever that metric's weight. | `cloud_vote_power` (0) |

| Metric | Reads (alias) | Better | Bounds |
|---|---|---|---|
| `bd_unc` | `mineral_unc`, `mineral_2_unc` (mean; a group with id 0 ignored) | low | [0, 0.03] |
| `fit` | `mineral_fit`, `mineral_2_fit` (same) | high | [0, 0.5] |
| `banddepth` | `mineral_depth`, `mineral_2_depth` (mean) | high | [0, 0.5] |
| `cloud_prob` | `cloud_prob` (V002 L2A MASK band 8) | low | [0, 1] |
| `scene_cloudiness` | the granule's `cloud_fraction`; `None` scores 1 | low | [0, 1] |
| `bare` | `frcov` | high | [0, 1] |
| `sza` / `vza` | `solar_zenith` / `view_zenith` (clipped to [0, 90]) | low | [0, 70] / [0, 30] |
| `path_length` | `path_length` (OBS band 0) | low | [402404, 452394] |
| `airmass` | 1/cos(sza) + 1/cos(vza); cos ≤ 1e-3 is missing | low | [2, 4] |

Every metric with a positive weight makes its aliases required, so a manifest lacking one fails
`stratum validate`; weight 0 drops the metric and its bands (V001 has no cloud probability:
`weights: {cloud_prob: 0}`). Class names in `ignore` and `g2_mask_classes` resolve through
`obs.layer_classes`; an unknown name fails at resolve. Emitted outputs, all `float32`: per cell
`mode_count` (looks on the mode), `mode_votes`, `n_voters`, `n_valid`, `agreement`
(`mode_count / n_valid`), `runner_up_count` (`joint` only), and `mode_1` / `mode_2` - each
group's consensus as a product id of that group's layer, `none` where valid looks voted for
nothing, NaN where the cell is dropped; per observation `selection_penalty` (the winner's is
recorded). `mode_1` / `mode_2` are delivered as categorical layers (`classes: layer:<group
layer>`). Under `independent` they are the per-group answer even where no single look carries both
modes; the classes gathered from the selected look are not. Under `select: group` the scorer
also emits, per group (`g1_`, `g2_`): `depth`, `fit`, `unc` and `cloud_prob` of the group's look
(NaN when the metric that reads the band has no weight; `fit` and `unc` NaN where the answer is
`none`), `penalty`, `acquired` (**`float64`**, in the `acquired` units, so publish lists its
granules as it does for the framework's own `acquired`), and the group's vote: `count` (looks on
the mode), `votes` (weighted), `voters`, `vote_share` (`votes` over all weighted votes cast in
the group) and `runner_up` (`examples/emit-conus-2023/manifest-groups.yaml`). With one epoch per year they are the
product, and the reduction is the identity (`examples/emit-cm-demo-sites/manifest-yearly-*.yaml`). `g2_mask_classes` rewrites the key, never the gathered layer: the
snapshot's group-2 layer holds the winner's raw class, and a manifest that must not deliver a
masked class lists it in that layer's `aggregate.ignore` (the cell then delivers nodata there).
Normalisation is fixed bounds or per-cell rank only: any statistic over
a window would depend on `block_size` and break block-wise = tile-wise.
`examples/emit-cmr-cuprite/manifest-mode-gated.yaml` is the worked manifest (one tile); the
demonstration sites run it at the external tool's defaults (`examples/emit-cm-demo-sites/manifest-mode-gated.yaml`)
and with `key: independent`, `gate: soft`, `normalize: rank` (`manifest-assistant-pick.yaml`). `manifest-yearly-hybrid.yaml` is the yearly reference with `combine: hybrid`, `tie_break: combine`.

#### `matched_filter`

A `streaming` scorer whose purpose is its emitted outputs: a per-look target affinity, reduced
through time by the schema (`aggregate: median`). Each look gets its own background, because
illumination and atmosphere differ per granule. Per observation, over the block's halo window:

| Step | Rule | Parameters (default) |
|---|---|---|
| Bands | The good bands (`good` band attribute) with `lo ≤ wavelength ≤ hi`. | `role` (`reflectance`), `lo`, `hi` (2000, 2300 nm) |
| Continuum | Divide every spectrum, and the target, by the straight line through the means of two shoulder intervals, as Tetracorder does for a feature. A per-pixel convex hull was rejected: it does not vectorise and the shoulders are what the library's diagnostics fix anyway. | `shoulders` (`[[2000, 2030], [2260, 2300]]`) |
| Background | One mean and covariance per window of a lattice anchored to the GRID origin (centres every `stride` cells; a window gathers the valid cells within `stride` of its centre), shrunk toward its diagonal. `trim` re-estimates without the window's most target-like cells. `k` projects onto the top-`k` MNF components (noise from spectral second differences, which duplicated gather cells cannot zero); `null` keeps them all, since the MF already weights each direction by the background's variance along it and truncation can drop the directions a rare target stands out in. A window with fewer than `min_n` valid cells is dropped. | `stride` (100), `shrink` (0.05), `trim` (0.01), `k` (`null`), `min_n` (500) |
| Score | `mf = sᵀΣ⁻¹(x−μ) / sᵀΣ⁻¹s`, `s = t − μ`, under each of the four windows covering the cell, blended with tent weights `(1 − |dr|/S)(1 − |dc|/S)` that sum to one, renormalised over the windows not dropped. | `target` (`topaz-mt-antero-5`) |

The lattice is anchored to the grid, not the block, so the output does not depend on
`block_size` (01 §3), and a core cell's farthest window gathers cells two strides away: `halo =
2 × stride`, which must stay under `block_size / 2`. Across a tile edge that halo is real data
because every per-tile artifact is padded by the scorer halo ([01 §4](01-grid-tiling.md)).

**`background: column`** *(built 2026-10-29)* replaces the lattice with one background per
**detector column**: each cell's spectrum is scored against the mean and covariance of the cells
of the same look gathered from the same sensor column, read from a snapshot layer with `source:
sensor_column` (`column_layer`, [13 §2](13-snapshot-schema.md)). Each cross-track spectrometer of a
push-broom responds slightly differently, so a background pooled across columns mixes them. A
column short of `min_n` valid cells pools its neighbours, up to `max_radius` (8) columns either
side; one still short is NaN. `trim` applies per column; `stride` and `k` do not. `halo` is 0 and
the statistics are those of the block window, so a smaller `block_size` estimates each column from
fewer cells and the answer then depends on it - set `block_size` to the tile's cell count. Synthetic
check (`tests/test_matched_filter.py`): with a per-column spectral ripple and noise level, the
column-to-column striping of `mf` is less than half the lattice's and its background spread lower,
with an implant recovered the same. On one real tile (Barstow, August 2025, `examples/emit-topaz-mf/README.md`) it lowered the background spread about 20 % but lowered two known hits more, so it is not the better detector there. Not built: statistics over the WHOLE scene's column (a
per-granule pass in sensor space before resolve) or pooled over every look of a tile (a `stack`
scorer holding every look's reflectance - all bands, since a role is read whole).

`mf` is about 0 over background and 1 for a cell of pure target. In between it is the target's
share of the cell's continuum brightness, not of its area: a fraction `a` of a target with
continuum `Ct` in a background of continuum `Cb` reads `a·Ct / (a·Ct + (1−a)·Cb)`, which is what
linear mixing becomes after dividing by the continuum. Emitted outputs, all `float32`, per
observation: `mf`, `band_depth_208` (the 2.08 µm feature's depth against Tetracorder's topaz
f1a shoulders, 2.030–2.060 and 2.120–2.150 µm — no statistics, a cross-check), `bg_n` (the
tent-weighted background cells behind `mf`). The score is `bg_n`, never `mf`, so the epoch does
not become a maximum over looks. Targets are packaged CSVs under `stratum_emit/targets/` (a
worker has the distribution, not the manifest's directory); `topaz-mt-antero-5` is splib06
record 5040 convolved to EMIT (`s06emitc`), the entry Tetracorder 6.00a identifies topaz with.
`examples/emit-topaz-mf/manifest.yaml` is the worked manifest.

### Worked examples

```python
class MinViewZenith:
    """V002 parity: the most nadir look wins."""
    capability = "streaming"
    required_roles = ("geometry",)

    def score(self, obs, aux):
        return -obs["view_zenith"]


class CleanestNadir:
    """Nadir-preferring, penalised for steep terrain, rejecting snow."""
    capability = "streaming"
    required_roles = ("geometry",)
    required_aux = ("slope", "snow")

    def score(self, obs, aux):
        s = -obs["view_zenith"] / 90.0
        s -= 0.5 * (aux.raster("slope") > 30)
        s[aux.raster("snow", date=obs.granule.datetime) > 0] = np.nan
        return s


class PreferBareEarth:
    """Prefer the observation that actually sees ground, under usable illumination.

    Thomas Monecke's decision-tree idea from the Mines tag-up: given several
    observations of a pixel, most of which are vegetation, take the one that
    isn't. Soil fraction comes from the already-orthorectified L2B FRCOV
    product, so it needs a warp onto the block grid and no KD-tree.
    """
    capability = "streaming"
    required_roles = ("frcov", "solar_zenith")

    def __init__(self, min_soil=0.80, hard_floor=0.65, sun_weight=0.25):
        ...

    def score(self, obs, aux):
        soil = np.clip(obs["frcov"], 0.0, 1.0)
        sun  = np.cos(np.radians(np.clip(obs["solar_zenith"], 0.0, 90.0)))
        s = soil + self.sun_weight * sun       # cover decides; light breaks ties
        s[soil < self.hard_floor] = np.nan     # unrecoverable; V002 used 0.65
        return s
```

```python
class MaxBandDepth:
    """The strongest absorption feature wins. Needs only the L2B depth role, so it
    runs over a directory of L2B files with no L1B OBS companion. Not nadir-preferring."""
    capability = "streaming"
    required_roles = ("mineral_depth",)

    def score(self, obs, aux):
        return obs["mineral_depth"]
```

`MaxBandDepth` exists because the most common local situation is a directory of L2B granules and
nothing else. It is shipped as `max_band_depth` and is a trial scorer, not a product one: it
prefers the deeper feature over the more nadir look, which is the wrong bias for a base map.

`BareEarthNadir` (`bare_earth_nadir`) is `PreferBareEarth` with a view-zenith term, because
`PreferBareEarth` has none at all — it reads `frcov` and `solar_zenith` only, so a further-off-nadir
look at marginally barer ground wins. **[observed] 2026-09-17**, tile `-235_75`, all of 2025,
24 granules, `min_soil: 0.65`:

| scorer | winner view zenith | winner solar zenith | group-1 cells classified |
|---|---|---|---|
| `min_view_zenith` | mean 6.83° | mean 34.2° | 1,075,203 |
| `prefer_bare_earth` | mean 8.40°, p95 10.36° | mean 27.9° | 1,075,998 |
| `bare_earth_nadir` (`nadir_weight: 0.10`) | mean 8.03°, p95 10.29° | mean 27.8° | 1,076,609 |

Ignoring nadir costs **+1.57° mean** against the best available look (p95 +4.77°, and 34 % of
cells take a >2° worse one) and buys **6.3° of illumination**. Adding the term recovers 0.36° of
that and drops the >2° fraction to 26 %, at no cost to illumination or coverage. The group-1
mineral label agrees on **99.4 %** of co-classified cells between `min_view_zenith` and
`prefer_bare_earth`, and **99.92 %** between `prefer_bare_earth` and `bare_earth_nadir` — so on
EMIT, whose swath spans only a few degrees of view zenith, this is a look-geometry and
tile-continuity knob and **not a correctness fix**. That is worth stating plainly, because the
intuition carried over from wide-swath airborne instruments is the opposite.

`nadir_weight: 0` reproduces `PreferBareEarth` exactly, and `sun_weight + nadir_weight > 1` is
refused: the tie-breakers may not outrank cover, which is the one thing they must not do.

The two thresholds are deliberate. `hard_floor=0.65` is V002's cutoff, chosen because grain-size
retrieval "completely falls apart" below it; `min_soil=0.80` is the higher bar recommended for
mosaicking. Keeping them separate lets the scorer *rank* between 0.65 and 0.80 rather than
discarding that range outright — which is the "don't destroy information" principle applied at the
smallest possible scale.

**Bare by PV alone: `low_vegetation_nadir`.** The science team's current position (24 Sep 2026)
is that NPV is not reliable enough to lean on, so bare-soil fraction — `1 - PV - NPV` in the
three-component unmixing — inherits an unreliable term. `LowVegetationNadir` tests photosynthetic
vegetation alone: a look is bare when PV is at most `max_pv` (0.40), and it ranks on `1 - PV`.
Above `max_pv` it is NaN, or graded by `vegetated_weight` exactly as `below_floor_weight` grades
here, with the same refusal of a weight that would let a green look outrank a bare one. A bare
look scores at least `1 - max_pv`, which is the value to give a vote's `min_count_unless_score`.

**Below the floor: veto or grade.** By default a look under `hard_floor` is NaN: it may not occupy
the cell. `below_floor_weight: w` keeps it instead, scored `w x` what it would otherwise have
scored, so it still ranks within the epoch and, under a `vote` with `weight: score`, still votes
across epochs at that fraction of a bare look's strength. `w` must satisfy
`(hard_floor + sun_weight + nadir_weight) x w < hard_floor`, so any look at or above the floor
still outranks any graded-down one; a larger `w` is refused. **[observed] 2026-09-24**: over
60 random granules of the US West 2025 run, only 17.5 % of observed pixels clear the 0.65 floor
(median granule 8 %, forested scenes under 3 %), so the veto is what made that map sparse.

> **Caveat to carry, now measured.** The current FRCOV is NPV-false-positive-prone — it reads some
> bare soil as non-photosynthetic vegetation — so this scorer is conservative in a way that will
> improve when FRCOV does. **[observed] 2026-09-15**, over the Cuprite 2 × 3 tile set: the median
> bare-soil fraction is **0.53**, and only 29.6 % of covered cells clear `hard_floor: 0.65`.
> Coverage falls from the baseline's 62.4 % of cells receiving a vote to 19.7 %, and the loss is
> at the observation level — 43 % of cells have any admissible observation, averaging 0.89 months
> against 3.60. Whether the cutoff belongs lower, or on bare + NPV together rather than on bare
> alone, is a science decision and is open
> ([examples/emit-cmr-cuprite](../../examples/emit-cmr-cuprite/README.md) §8).

### The score band is persisted

`build_obs_nc` computes the criteria array and then discards it — it declares four band names
(`GLT X`, `GLT Y`, `File Index`, `OBS val`) but allocates three bands.

**Requirement.** Resolve writes the winning score alongside the winning value. For a product whose
premise is defensible selection, "why did this pixel win?" must be answerable from the artifact.

---

## 5. `Reducer`

For everything the schema's aggregation vocabulary covers, the reduction is **declared, not
coded**: each layer names its method — `vote`, `median`, `inverse_variance` and the rest of
[13 §4](13-snapshot-schema.md) — and the framework's built-in reducer runs it when the manifest
has no `reducer:` block. Outputs, the raster schema, the STAC item and the `OutputMapper` contract
are all derived from the schema without running anything.

A `Reducer` plugin is for what the vocabulary cannot say. **Three are shipped, and each marks a
different limit of the vocabulary:**

| plugin | what no `aggregate` entry can say |
|---|---|
| `joint_mineral_vote` | combine two CATEGORICAL layers. `conditional_on` conditions a continuous layer on a categorical one, never one categorical on another |
| `spectral_abundance` | multiply a band depth by a per-constituent fraction **per epoch**, before anything collapses, and let one constituent reach SEVERAL output classes |
| `confirmed_mineral_vote` | weight a vote PER LAYER (score x that group's own Tetracorder fit, where `vote` has one weight per epoch), choose among the classes that clear `min_count` rather than blanking a thin winner, and deliver `none` - not nodata - where a cell was validly observed and nothing was confirmed. Meant for a short epoch (`P1D`), so the vote sees every look |

The second is also the answer to a limit of `Enumeration`, not just of `aggregate`: an enumeration
maps one raw class to exactly one product class with no weight — `classes.py:resolve` raises
`raw key N claimed by both A and B` — so there is nowhere to put a fraction and no way for a
mixture like `nHematit+fg-Goethit` to contribute 0.10 goethite *and* 0.05 hematite. A reducer can,
because it sees every epoch's winning class and its depth before the temporal collapse, which is
what "apply the abundance calculation a priori" means. **[observed] 2026-09-17**, tile `-235_75`:
466,258 cells carry both goethite and hematite abundance in exactly the 2.0 ratio those two
fractions imply. The delivered band is an **index**, not a mass fraction — the mass-fraction model
(mean optical path length, grain size, a quartz/feldspar term) is a further step and is not here.

Both take the same input:

```python
class Reducer(Protocol):
    outputs: tuple[BandSpec, ...]
    halo: int = 0

    def reduce(self, snaps: SnapshotStack, aux: AuxAccessor) -> dict[str, Array]:
        """snaps[layer] is (n_epochs, H, W); snaps.schema says what each layer is.
        Returns one array per declared output."""
```

A plugin declares its outputs up front for the same reason the schema does: so a bad declaration
fails at plan time.

### As built

Built for `halo: 0`. A plugin is resolved, constructed and checked at `validate_static` exactly as
a scorer is, its identity enters the product key, and it replaces the aggregation vocabulary
entirely — the schema still governs what a *snapshot* holds, the plugin governs what the *product*
delivers, and those are different questions.

| | |
|---|---|
| `outputs` | Required and non-empty, all `BandSpec`, names unique. They are the contract: publish stitches exactly these, so there is no schema to fall back on |
| `n_epochs` | Appended by the framework when a plugin does not declare it ([13 §4](13-snapshot-schema.md)). It is `snaps.valid.sum(axis=0)` — framework-knowable — so a plugin is not asked to remember it, and one that declares its own keeps it |
| `n_observed` | Always appended and computed by the framework from `snaps.observed`; a plugin that declares it is refused ([13 §4](13-snapshot-schema.md)) |
| `halo` | **Refused unless 0.** Snapshots are written at their block's *core* extent and their key excludes the halo ([06 §2](06-caching.md)), so a reducer needing neighbouring cells would have to read and stitch the surrounding blocks. Not built |
| `aux` | **Not built.** `reduce()` receives `NullAux`. Note the protocol declares no `required_aux`, so unlike a `Scorer` there is no channel to declare one, and `PlanContext.aux_to_read()` could not learn about it |
| Rendering | A render names a *delivered band* named after a snapshot layer, so a plugin band delivered under a layer's name renders like any other: `confirmed_mineral_vote` delivers `mineral_1` over the carried layer `mineral_1`. Every categorical band, rendered or not, gets a legend and a data COG colour table ([07 §3](07-output-mapping.md)). A plugin band with a name no layer has (`mineral_1_support`) is written as data only |
| Class tables | A categorical output rides on the product's existing class table. A plugin cannot introduce an enumeration, which is the pre-existing "one product, one table" limit ([13 §3](13-snapshot-schema.md)) rather than a new one |

`stratum.reduce` exports `vote` and `VoteParams` so a plugin can reuse the built-in kernel rather
than reimplementing the decision order above. `JointMineralVote` does exactly that: it votes each
mineral group through `vote()` and only the *combination* is its own, so a cell where one group
spoke gets precisely what the vocabulary would have delivered for that layer alone.

> **What this does not reach.** Classify-last, named above, is still out — not because of the
> reducer but because snapshots record only the winning observation. §4's scorer-emitted layers
> (`source: scorer.<output>`, `emit()`) carry one band per cell, not per-candidate evidence, and a
> reducer cannot recover evidence a snapshot never stored.

Mode-through-time, the Critical Minerals baseline, is a schema entry rather than a plugin:

```yaml
snapshot:
  layers:
    mineral_1:
      kind: categorical
      source: mineral
      classes: "@ref:classes/cm-v1.yaml"
      aggregate: {method: vote, min_count: 3, ignore: [none], tie_break: highest_score}
```

Parameters follow AMD's `stack:` block, which is the only working precedent:

| Parameter | Meaning | AMD equivalent |
|---|---|---|
| `min_count` | Suppress pixels whose modal class has fewer votes | `stack.mincount: 3` |
| `ignore` | Classes excluded from the tally, **by name** — `none` is the reserved "observed, nothing identified" class | `stack.ignore: [0, -4]` |
| `tie_break` | `earliest` \| `latest` \| `highest_score` \| `nodata` | *(absent)* |
| `weight` | `count` (default): each epoch adds 1 to its class. `score`: each epoch adds its winning score | *(absent)* |
| `min_weight` | Suppress pixels whose winning tally is below this. Meaningful under `weight: score` | *(absent)* |
| `min_count_unless_score` | Waive `min_count` for a winner holding at least one epoch that scored this high | *(absent)* |

### Decision order for `vote`, normatively

Snapshots all sit on the identical block grid, so nothing spatial remains to resolve. For one cell,
given the per-epoch value, `valid` and `score`:

1. **Discard** epochs where `valid` is false. The count remaining is `n_epochs`, and it is the
   denominator for `agreement`.
2. **Exclude** classes named in `ignore` from the tally. They stay counted in `n_epochs` —
   "observed, nothing identified" is evidence of observation, and conflating it with "never
   observed" fabricates agreement ([11 §2](11-types.md)). The categorical nodata (`65535`) on
   a valid epoch — a `scorer.<output>` layer whose scorer emitted NaN on a cell it won — is
   treated the same way: it is no class, so it is never tallied, and the epoch stays in
   `n_epochs`.
3. **Tally** the remaining values; take the class with the largest tally. Under `weight: count`
   each epoch adds 1; under `weight: score` it adds its winning `score`, which must be
   non-negative on every valid epoch or the reduction is refused.
4. **Suppress** to nodata if fewer than `min_count` epochs agree on the winner — unless one of
   them scored at least `min_count_unless_score` — or its tally is below `min_weight`. The
   waiver is what lets one good look stand on its own while a winner resting only on poor
   looks (vegetated weeks, graded down by the scorer) needs corroborating.
5. **On a tie**, apply `tie_break`:
   - `earliest` / `latest` — the tied class appearing in the earliest / latest epoch;
   - `highest_score` — the tied class holding the single highest `score` across its epochs;
   - `nodata` — refuse to choose; write nodata.

`agreement` is `modal_count / n_epochs`, so ignored-but-observed epochs lower it. That is
deliberate: goethite five times out of ten looks is less certain than goethite five times out of
five. Under `weight: score` it is the winner's tally over the summed score of every valid epoch,
ignored ones included, for the same reason.

**Why `weight: score` exists.** A scorer that vetoes (NaN) removes an observation from every
epoch it would have decided; one that grades lets the vote hear it at reduced strength. With
`bare_earth_nadir` grading vegetated looks down by `below_floor_weight` instead of refusing them,
one bare week outvotes several vegetated weeks, and a cell seen only through vegetation still
gets an answer, with an `agreement` that says how little it rests on. A count cannot express
that, because it treats a vegetated week and a bare one as equal evidence.

Note the asymmetry with `Scorer`. A scorer **ranks** and takes an argmax — one observation beats the
rest. A reducer **aggregates**; for a `vote` layer that is a tally, and no single epoch "wins". A
winner-take-all reducer is expressible (argmax over `snaps.score`) but is a different product, and a
less defensive one: a single well-scoring epoch takes the cell with no corroboration.

> **Open.** Whether AMD's `freq-N` is a frequency *rank* or a time *period* is unresolved, and it
> decides how much of mode-through-time is genuinely new. See the README's open questions.

### Reduce continuously where possible

At the Mines tag-up the science lead framed the whole problem as a Kalman filter — *"coming up with the
appropriate loss function that one applies… to get the right solution out"* — and named the goal
as *"a version of the world where we're not destroying all of that information,"* noting that
Tetracorder's binarized output has already discarded some of it.

That gives a direction on the open question of whether to take the mode over mineral IDs directly
or over something continuous first: **prefer reducing the continuous quantities — band depth, fit,
uncertainty — and classify at the end**, rather than voting over labels that have already thrown
information away. Two consequences:

- `vote` over labels stays as the baseline, because it is what AMD does and what we can validate
  against. It should not be the only aggregation the product uses.
- A classify-last reducer that aggregates band depths per candidate mineral and classifies the
  aggregate is the more principled version, and the design should not make it awkward. This is why
  a `Reducer` plugin receives the full snapshot stack, with its schema, rather than a single layer.

Both read the same snapshots; the difference is which layers the schema declares. That is the
abstraction earning its keep.

### Continuous bands

Mode applies to classes. A continuous layer — band depth, fit, uncertainty — needs a summary
statistic, and the choice is a science decision, not a default. Each row is a `method` in
[13 §4](13-snapshot-schema.md):

| Aggregation | Use when |
|---|---|
| `median` | Safe default; robust to a single bad epoch |
| `mean` | Outliers already excluded |
| `score_weighted` | The scorer's ordering is trusted |
| `inverse_variance` | An uncertainty layer exists — `group_N_band_depth_unc` does |
| `max` / `percentile` | Strongest expression rather than typical |
| `spread: std \| iqr` | Emitted *alongside* the estimate as a quality band |

Two requirements hold regardless of choice:

1. **Mask on `valid` before aggregating.** Cells an epoch never observed carry undefined values;
   a statistic over the raw stack silently folds them in.
2. **Publish the support count.** An estimate from two epochs and one from twelve must be
   distinguishable downstream.

#### Class-conditional aggregation

A band depth is the depth *of a specific mineral's absorption feature*. Averaging it across epochs
that identified **different** minerals produces a number with no meaning.

> **Requirement.** Where a continuous layer is conditional on a categorical one, the reducer resolves
> the class first and aggregates the continuous layer **only over concordant epochs** — those whose
> class matches the winner. In the schema that is `conditional_on` ([13 §4](13-snapshot-schema.md)). The concordant count `<layer>_n` and `n_epochs` are different numbers
> and both are published.

#### Classify last, where the snapshot allows it

Voting on labels discards information before the reduction begins: a class that placed second in
every epoch loses to one that placed first in a bare majority, leaving no trace. The better shape is
to reduce continuous evidence per candidate and classify the aggregate.

That requires the schema to hold per-candidate depths rather than only the winning label — a
decision about snapshot contents, not about the `Reducer`, and one that needs scorer-computed
layers (§4). The contract is
unchanged either way, which is the abstraction earning its keep, but it cannot be retrofitted onto
snapshots that only ever stored one label.

Limit worth stating: the upstream product is already binarised, so information is lost before
Stratum sees it. Reducing continuously recovers what survived; it does not recover what the
classifier discarded.

### Why this is pluggable at all

The clearest statement of the reason came from the science lead at the Mines tag-up: temporal stability is an
open geological hypothesis, and the right assumption depends on the question being asked —
*"if you're trying to make a base map, you probably don't care so much; if you're trying to look at
sand dunes, you care a lot."* No single temporal algorithm is correct for both, which is precisely
why the reducer is a plugin and not a setting.

### A single epoch reproduces V002

Over one epoch every aggregation is the identity — the vote has one voter, the median one value —
so a single-epoch run gives V002 semantics exactly with no special case. That is the check that
the abstraction is honest: the old behaviour must be a configuration of the new system, not a
special case beside it.

---

## 6. `OutputMapper` (summary)

Runs at publish time; turns finished bands into the rendered image. Full spec in
[07](07-output-mapping.md).

```python
class OutputMapper(Protocol):
    outputs: tuple[ImageSpec, ...]
    def render(self, bands: BandStack, aux: AuxAccessor) -> RGBAArray: ...
    def legend(self) -> Legend: ...
```

---

## 7. Registration and resolution

Standard Python entry points, so `stratum plugins list` can enumerate what an image or wheel
provides and the manifest refers to plugins by name. A `ref` anywhere in the manifest — scorer,
reducer, mask, filter, mapper, reader — is an entry-point name when one is registered, or
`module:Class` otherwise; every hook accepts both forms.

```toml
[project.entry-points."stratum.scorers"]
min_view_zenith = "stratum_emit.scorers:MinViewZenith"

[project.entry-points."stratum.reducers"]
classify_last = "stratum_emit.reducers:ClassifyLast"   # only for what the schema cannot say
```

A plugin is a **Python distribution**, never an infrastructure resource: a project writes a
`pyproject.toml` with these tables and no HCL at any point ([ADR-0003](../decisions/ADR-0003-image-build-and-digest.md)).
The EMIT plugins are packaged that way — `plugins/stratum-emit/`, its own distribution, installed
beside `stratum` — so the path a third party's package takes is the one ours takes, rather than a
claim about a path nothing exercises. Two routes into the image: a directory under `plugins/` named
as a path dependency of the workspace (pixi solves for its dependencies and the lock covers it), or
a built wheel dropped into `plugins/wheels/`, which needs no edit to any framework file but is
installed `--no-deps` and so cannot bring a dependency the environment lacks
([ADR-0003](../decisions/ADR-0003-image-build-and-digest.md)).

Two delivery paths, both recorded in provenance:

| Path | Mechanism | For | Built |
|---|---|---|---|
| **Production** | pinned in the container image, which a deployment names by digest | delivered products — reproducibility from an immutable digest | yes (2026-09-14) |
| **Iteration** | wheel URI in the manifest, fetched to `/tmp` at cold start | experiments — edit, publish, rerun in ~90s | no; `plugins.wheel` is modelled and **refused at validation** |

`plugins.wheel` is refused rather than ignored. Nothing reads the field, so a run that named a
wheel would resolve plugins from the installed environment anyway and record, in delivered
provenance, a plugin version the author never chose — a silent substitution, which is worse than
an absent feature. Validation says so by name instead.

Choosing among *registered* plugins is a manifest edit and needs no deploy. Adding a *new* class
means a new image, because resolution reads installed metadata — about a two-minute round trip
until the iteration path exists.

---

## 8. Validation at plan time

Every failure below is detected in the plan stage, before compute is provisioned:

- the named plugin resolves, and its version is recordable;
- `required_roles` are all present in the manifest's `inputs.roles`;
- `required_aux` are all declared in `aux` — an undeclared read is refused, because it produces a
  cache key that lies;
- `capability` and `halo` are consistent with the configured block size;
- the snapshot schema resolves: every layer `source` names a role or alias, every categorical
  layer's enumeration resolves once per contributing granule, `conditional_on` and `unc` name
  declared layers ([13](13-snapshot-schema.md));
- delivered outputs — derived from the schema, or declared by a `Reducer` plugin — are non-empty,
  uniquely named, and have a mapper if rendering is requested;
- filter `on_missing` policy is explicit.

---

## 9. Open questions

1. ~~Does `Scorer` need to see the *previous* epoch's snapshot?~~ **Resolved:** no. Epochs are
   independent, which is what makes resolve parallel.
2. ~~Should `Reducer` see per-epoch scores as well as values?~~ **Resolved: yes.**
   `SnapshotStack.score` is `(n_epochs, H, W)` and always populated ([11 §8](11-types.md)).
   `tie_break: highest_score` depends on it, and a winner-take-all reducer is expressible from it.
3. Is `tile` capability worth supporting in v1, or should it be deferred until something needs it?
4. `mode_gated_select` reads cloud probability as V002 L2A MASK band 8 (0-based) by index. The
   band's reported name has not been read from a delivered `EMIT_L2A_MASK_002_*` file; once it
   is, the example should select it with `match: {name: …}` and [11](11-types.md) should record
   it **[observed]**.
5. Under `mode_gated_select`'s `key: independent` with a hard gate, a cell where no single look
   carries both groups' modes has no winner. Whether that is the right reading of "independent"
   for a scorer that must pick one look, or whether each group should be selected separately
   (which a single-winner scorer cannot do), is for the science team.
