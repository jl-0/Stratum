# 05 — Ancillary Data

**Status:** draft · **Depends on:** [01](01-grid-tiling.md), [04](04-cost-functions.md) ·
**Depended on by:** [06](06-caching.md)

How a cost function reaches data that has nothing to do with EMIT's grid.

> **Not the granule path.** `AuxAccessor` covers everything that is *not* an observation — DEMs,
> landcover, claim polygons. Granules themselves arrive through `GranuleSource`, `AssetStore` and
> `GranuleReader` ([12](12-data-access.md)). The two paths make the same promise to a plugin
> author — already on your block's grid, already windowed, already cached — and share nothing else.

---

## 1. The contract

A scorer will want a DEM, a snow index, a landcover raster, mining-claim polygons. None of it
arrives on our grid, in our CRS, or at our resolution.

> **The block grid is the contract.** Everything `AuxAccessor` returns is already windowed to the
> block, already on the block's exact grid and CRS, and already cached. A scorer never does
> geometry, never sees a CRS, never resamples anything.

If a plugin author has to think about projections, the framework has failed. This is the single
rule that keeps cost functions readable — and readable cost functions are the entire point.

---

## 2. Readers dispatch on shape

| Source shape | Operation | Must be declared |
|---|---|---|
| Raster, different CRS/resolution | Warp to block grid | **Resampling method** |
| Vector polygons/lines | Rasterize, burning an attribute (or 1 when none is named) | **All-touched vs centre**; the field, if any |
| Vector, as geometry | Clip to the block plus a margin; hand the plugin the features | Margin |
| Vector, distance to nearest | Distance transform onto the block grid | Cutoff distance |
| Swath / irregular points | KD-tree — the same path as [03](03-regrid-glt.md) | Max distance |
| Date-keyed table, no geometry | Scalar lookup; no gridding | Nearest vs interpolated |

### Resampling is declared, never defaulted

Bilinear-interpolating a landcover class and nearest-neighbouring a DEM are both wrong, and
**neither raises an error**. They quietly produce a cost surface nobody can explain later.

```yaml
aux:
  dem:
    uri: s3://.../copernicus-dem-30m.tif
    kind: continuous
    resampling: bilinear
  landcover:
    uri: s3://.../worldcover-2021.tif
    kind: categorical
    resampling: nearest          # `mode` when downsampling
  snow:
    uri: s3://.../snow/{date}.tif
    kind: categorical
    resampling: nearest
    temporal: nearest            # nearest | previous | epoch - see below
    max_age: P3D
  ndvi:
    uri: s3://.../ndvi/{date}.tif
    kind: continuous
    resampling: bilinear
    temporal: epoch              # one resolution per epoch, not per granule
  claims:
    uri: s3://.../mining-claims.parquet
    kind: vector
    burn: claim_type
    all_touched: true
  lakes:
    uri: lakes.fgb               # no `burn`: every feature marks its cells 1
    kind: vector
    all_touched: true
```

`kind` and `resampling` are both required. The reader refuses to guess: a categorical source with
a continuous resampling method is a plan-time error, not a runtime surprise.

### A vector is burned, and how is declared too

A vector source takes no `resampling`. It takes `all_touched`, which is required for the same
reason: `true` marks every cell a feature touches and `false` only the cells whose centre it
covers, and along every shoreline those are different masks that neither raise. `burn` names an
integer field whose value (1..255) a feature marks its cells with; left out, every feature marks
its cells 1, which is all an outline with no useful attributes needs. 0 always means "no feature
here". Features are burned in file order, and parts in the order listed, later over earlier.

`temporal` says how a date-keyed source is resolved. `nearest` and `previous` are relative to the
date the plugin passes — usually the granule's acquisition time — within `max_age`. `epoch`
resolves at the epoch's start and is read with `epoch=obs.epoch`, so a monthly climatology against
monthly epochs is one warp per epoch rather than one per granule.

---

## 3. The accessor

```python
aux.raster("dem")                          # (H, W), block grid, cached
aux.raster("snow", date=obs.granule.datetime)
aux.raster("ndvi", epoch=obs.epoch)          # resolved once per epoch - temporal: epoch
aux.vector("claims")                       # rasterized to block grid
aux.features("claims")                     # the geometries, clipped to this block, block CRS
aux.distance("mines")                      # (H, W) distance to the nearest feature, cached
aux.table("climate_index").at(date)        # scalar, no gridding
aux.granule_index                          # the frozen index, for stack-level reasoning
```

Sources are addressed by their **manifest alias**, not by URI. That keeps plugins portable across
deployments and is what makes the declaration in §5 enforceable.

A plugin that wants its own geometry has it: `obs.coords` is every cell's centre, in the grid CRS
and in lon/lat ([11 §5](11-types.md)), and `features` hands over raw geometries. `distance` exists
because distance-to-nearest is the common case and is worth caching like a warp; anything more
exotic is a few lines of Shapely in the scorer, against declared sources.

---

## 4. Warp once, slice many

A DEM is static. Warping it per block per epoch per granule would repeat identical work thousands
of times.

Aux sources are warped **once per (source, tile, grid, resampling)**, content-addressed exactly
like a GLT, with blocks reading windows out of the cached result. Cost is paid on first touch and
never again — and, like GLTs, the cache is shared across runs and experiments
([06](06-caching.md)).

Time-varying sources key on the resolved date as well, so `snow/{date}.tif` produces one cached
warp per distinct date actually used, not per granule.

---

## 5. Declaration is mandatory

Sources are declared up front, and the accessor **refuses undeclared URIs**.

Three things this buys:

1. The planner validates existence and readability **before provisioning compute** — a typo in a
   DEM path fails in the plan stage, not in 4,000 concurrent workers.
2. Aux can be fetched and warped once, ahead of the workers, so resolve never blocks on a cold
   fetch.
3. Source identity enters the cache key.

That third point is the load-bearing one:

> A scorer that quietly opens an undeclared raster produces a **cache key that lies.** Swap that
> file and every cached snapshot is silently stale, with no signal that anything changed.

Refusing undeclared reads is a small restriction that protects the reproducibility guarantee
everything else rests on. Sources are keyed by content — ETag or explicit version — so replacing a
file in place under a stable URI still invalidates correctly.

---

## 6. As built

`stratum/ancillary/` implements §1–§4 for rasters and for burned vectors. What is live, and
what a manifest is refused for, as of 2026-12-09:

| §3 call | State |
|---|---|
| `raster(alias)` | **Built.** Continuous and categorical, any source CRS and resolution. |
| `raster(alias, date=)` / `epoch=` | Refused by name — see `temporal` below. |
| `vector(alias)` | **Built** (2026-12-09). Polygons and lines, any source CRS. |
| `features`, `distance`, `table`, `granule_index` | Refused, naming this section. |

Decisions worth recording, because the code and this page would otherwise disagree.

**A vector is burned once per tile, not per block.** §2's table says "rasterize" and §4 says
warp once, slice many; a vector follows §4. The run burns each vector source onto each tile
where a raster would be warped, into the same uint8 tile raster a categorical source produces,
and from the tile cache onward the two are one code path: cached per tile, windowed per block.
Burning per block would reopen the source once per block. Only the features whose bounds touch
the tile are read - a bounding-box query through `pyogrio`, which a format with a spatial index
(FlatGeobuf, GeoPackage) answers without scanning the file. GeoJSON has no index and is read
whole for every tile, which is fine for a coastline or a hand-drawn region and wrong for a
continental lake inventory. A source must be **one file**: a Shapefile's sidecars are not
staged with it.

**`raster()` and `vector()` each refuse the other's kind.** They read the same tile raster, so
either could serve both. They do not, because a burned presence (0 or 1) and a class map are
different statements and a mask written for one would silently misread the other.

**A vector's key carries `burn` and `all_touched` in place of `resampling`.** Both decide the
raster. A raster source's key is unchanged.

**`stratum_emit.masks.Region` is the mask that reads one**: `{ref: region, alias: lakes, drop:
inside}` drops the cells a source covers, and `drop: outside` keeps only those - a land outline
used as a coastline. `drop` has no default.

**`temporal` is not built.** `nearest` and `previous` mean "the nearest date that *exists*",
which requires enumerating what exists — and a run never queries a catalogue
([02 §6](02-granule-index.md)). Honouring it means freezing an available-date list into the plan,
which is a sub-feature in its own right and has no consumer yet. `AuxSpec` still validates the
field; `validate_static` refuses a manifest that sets it.

**Source identity: a content digest for a local file, ETag and size for a remote one**
(2026-11-17). A plan decides what a run would do, so it must not fetch what it only needs to
name. A local part is hashed (`sha256` of its bytes), as before. A remote part is asked for its
ETag and size in a one-byte range request — through the same session and redirects a download
uses — and its identity is `etag:<etag>:<size>`. A multipart ETag is not a content hash, but it
changes whenever the object is replaced, which is the property rule 4 of
[06 §3](06-caching.md) needs. A part whose server reports no ETag is the one case still staged
and hashed at plan time. A source of several parts is identified by the digest of its parts'
identities in order. Before this, every part was downloaded to be hashed: 157 files and 10 GB
for a land-cover source over the conterminous United States, to produce a plan.

**The run stages and warps, before its first stage; not the plan and not a worker.** Not a
worker, because the asset cache is node-local while the artifact cache is shared: a worker that
fetched aux itself would pull the whole source once per invocation, whereas a tile warped once
is read by every worker. Not the plan, because warping decides nothing. So whoever orchestrates
the run — `stratum run`, or `stratum orchestrate` in a task — stages each source some tile still
needs, checks its identity is still the one the plan keyed on (and stops if it is not), and
warps it in threads onto **the tiles the run resolves**, which is fewer than the area of
interest wherever no granule reaches. A source every tile already has warped is not downloaded.
A dry run does none of it.

**A declared alias enters the key whether or not it is read.** §5's promise is enforced through
the snapshot key, and that key is built *before* the scorer runs, so "what was actually read" is
not knowable. Declaring a source you never read therefore costs spurious misses. That is the
safe direction to err and the only computable rule.

**A source may be several files.** `uri` takes a list, composited later-over-earlier, each
contributing only where it has data; one that does not intersect a tile is skipped without being
read. This is not a convenience — a global product is delivered as a tile set, and an AOI wider
than one of those tiles cannot be covered otherwise. The digest that identifies the source is the
digest of its parts *in order*, so reordering is a different artifact. There is no globbing: the
URIs are written out, because discovering what a bucket holds is a listing, and §5 exists so that
nothing about a run depends on what a remote directory happened to contain.

**Schemes.** Aux is staged through `AssetStore`, so `https://` and `file://` work and `s3://` is
refused — the same limit granule assets have ([12 §4](12-data-access.md)).

---

## 7. Open questions

1. ~~Should `aux` support remote HTTP sources, or require staging into our bucket first?~~
   **Resolved:** staged, by the run before its first stage. From that point a run never depends
   on third-party uptime; a plan depends on it for one small request per remote part.
2. ~~Do we need vector→vector spatial joins (e.g. "distance to nearest mine"), or is rasterize-and-
   burn sufficient?~~ **Resolved:** the scorer can do it itself, and helpers cover the common cases.
   `obs.coords` gives every cell's centre in the grid CRS and in lon/lat; `aux.features(alias)`
   returns a declared vector source's geometries clipped to the block plus a margin, in the block
   CRS; `aux.distance(alias)` is a cached derived raster — distance from each cell to the nearest
   feature — keyed like a warp (§3). All three go through a declared alias, so cache keys stay
   honest.
3. ~~How do we express aux that varies per *epoch* rather than per granule — monthly snow
   climatology against monthly epochs?~~ **Resolved:** `temporal: epoch`. The source is resolved at
   the epoch's start and read with `aux.raster(alias, epoch=obs.epoch)`; the warp is keyed on the
   resolved date, so it is computed once per epoch and shared by every granule and block in it, and
   its key enters the snapshot key like any other aux read ([06 §2](06-caching.md)).
4. **A categorical aux source usually publishes its own legend, and `raster()` cannot reach it.**
   [observed] 2026-09-17: an ESA WorldCover v200 GeoTIFF carries
   `legend: '10 Tree cover / … / 80 Permanent water bodies / …'` as a TIFF tag, and a 256-entry
   colour table. So the authority for "which integer is water" exists **in the file**, exactly as
   a mineral product's class table does — and [11 §9](11-types.md) is emphatic that a product's
   own table is the one to read, because it cannot drift from the pixels it describes. But
   `AuxAccessor.raster()` returns a bare ndarray, so a `PixelMask` has no way to see it:
   `stratum_emit.masks.Landcover` therefore carries WorldCover's codes as a **default parameter**
   and a run that points the alias at NLCD or MCD12Q1 must pass that product's codes or silently
   exclude the wrong classes. Two ways out, neither built: preserve the source's tags through the
   warp and add an accessor for them (`aux.legend(alias)`), or declare the mapping in the manifest
   beside the source, where `validate_static` could at least check that every name a mask excludes
   is one the source declares. The second is cheaper and makes the cache key honest; the first is
   the one consistent with how class tables are handled everywhere else.
