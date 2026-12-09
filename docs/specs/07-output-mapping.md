# 07 — Output Mapping

**Status:** draft · **Depends on:** [00](00-overview.md), [04](04-cost-functions.md) ·
**Depended on by:** [10](10-provenance.md)

How finished bands become the image people look at, without the archive losing the data behind it.

---

## 1. The problem this solves

A mineral class is meaningless on screen until something turns it into colour. That mapping is a
real part of the product: it gets argued over, tuned, and versioned far more often than the
algorithm underneath. It deserves a first-class hook rather than living inside a writer.

But there is a failure mode to avoid, and we have a worked example of it.

### What AMD did

AMD's delivered rasters are `*.colors.tiff` — 4-band RGBA, with the class already rendered. The
colormap exists, in `configs/config.yml`:

```yaml
colors:
  #      R,   G,   B,   A
  -3: [128, 128, 128,   0]   # "fake NaN" -> fully transparent
  -2: [128, 128, 128, 255]   # Tetracorder NaN
   1: [220,   5,  12, 255]   # pyrite
   2: [174, 118, 163, 255]   # goethite
```

It never travels with the product. Three consequences followed:

1. **Nothing downstream can restyle.** MMGIS receives pixels, not classes.
2. **Nothing downstream can recount.** Statistics over a rendered image are meaningless.
3. **The `counts` product was dropped.** The coastal mask is `gdal_rasterize -b 4 -burn 0` —
   band 4, i.e. alpha. It cannot apply to a single-band counts raster, so `gdal.sh` skips it:
   `# Skip counts for now, doesn't work`. A whole product was lost to an RGBA assumption baked
   into the pipeline.

The lesson is not "don't render colour" — the image genuinely is the deliverable people look at.
It is that rendering must not be the *only* thing emitted.

---

## 2. The rule

> **The mapper is a presentation layer over a data product that still ships.**

Publish writes both, from the same block, in the same run:

| Artifact | Content | Consumer |
|---|---|---|
| **Data** | class indices, counts, agreement, score — as the schema's aggregations deliver them, or a `Reducer` plugin declares. A categorical band embeds a colour table derived from its enumeration | analysis, reprocessing, statistics, restyling |
| **Image** | RGBA rendering via `OutputMapper` | MMGIS, QGIS, anyone looking at a map |
| **Legend** | class table or ramp stops, `{name}_legend.json`. Every categorical band gets one, rendered or not (§3) | both — makes the image interpretable and the data joinable |
| **Class table** | `classes.json` when one table covers every categorical layer; `classes.{layer}.json` per layer when they carry different enumerations, with a per-band colour table and a per-asset `classification:classes` ([13 §3](13-snapshot-schema.md)) | analysis, joining a class id to a name |

The legend is authoritative in the STAC item's `classification` extension; the COG's colour table
and the JSON sidecar are derived from it. Every class entry also carries `count`, the tile's cells
holding that class (0 where none do), so a reader can show only the classes a product contains
without reading a raster. The table is still listed in full, because it defines what the values
mean. `count` is the extension's own field from v2.0.0; v1.1.0, which items declare, permits it as
an extra property. v2.0.0 itself is not adopted: its `name` pattern refuses the spaces in
Tetracorder class names. That single requirement is what stops us
recreating a situation where the only record of what a colour means lives in a config file on
someone's cluster account.

---

## 3. Config for the ordinary cases

Most mappings are a lookup table or a ramp and must never require code. These are declared in the
manifest and validated at plan time, so a missing class or a bad domain fails before compute is
provisioned.

### Categorical

```yaml
outputs:
  mineral_id:
    mapper: categorical
    layer: mineral_1                       # the categorical layer; its enumeration is the legend
    colors:
      pyrite:   [220,   5,  12]
      goethite: [174, 118, 163]
      hematite: [209, 187, 215]
    nodata: transparent
    on_unmapped: fail                      # fail | grey | transparent
```

`on_unmapped: fail` is the default deliberately. A class that appears in the data but not the
colormap is a real error — silently rendering it grey is how a mineral goes missing from a map
without anyone noticing.

The setting governs all three places a class gets a colour: the image, the legend and the data
COG's embedded colour table are resolved under the same `on_unmapped`, so `grey` is grey in each.
In the colour table `transparent` and an uncoloured class under `fail` are black, because a TIFF
colour table carries no alpha. A categorical band no render covers resolves as `grey`, as its
default legend does (below). The STAC `classification:classes` entry is the exception: it gives a
`color_hint` only to a class the colours name.

**A render names a delivered band.** The target (`layer`, else the entry's name) must be a band
the product delivers and a snapshot layer of the matching kind, which is where a categorical band
gets its class table. The band may come from the built-in reducer or from a `Reducer` plugin that
delivers it under a layer's name ([04 §5](04-cost-functions.md)). A layer with `aggregate: none`
and no plugin delivering it is carried, not delivered, and cannot be rendered. Checked at plan time.

### Product-wide colours

```yaml
outputs:
  colors: "@ref:colors-usgs-1995.yaml"     # or an inline mapping, class name -> [r, g, b]
```

`outputs.colors` colours a class the same way in every categorical band of the product: the data
COG's colour table, every categorical render that names no `colors` of its own, and the default
legends below. A render's own `colors` still wins for that render. The file is a YAML mapping
beside the manifest, resolved like a classes `@ref:`. Its content enters the manifest hash, so
recolouring under the same path is a new run, and `plan.json` carries the colours themselves, so no
worker reads the file.

The table is shared, so it may name classes a band's class table lacks — another layer's, another
product's. Those names are dropped for that band rather than refused. A render's own `colors` keeps
the strict rule: a name not in its table is a plan-time error.

### Default legends

Every categorical delivered band with a class table that no render covers still gets
`{band}_legend.json`, coloured as its data COG is (`outputs.colors`, else the deterministic
palette; a class the colours leave out is grey). No image is written for it. Without a legend a
viewer has no way to know the band holds classes, and draws class ids as a ramp.

A categorical render **named differently from its layer** — `mineral_id` over `mineral_1`, as in
the example above — writes its legend under both names, `mineral_id_legend.json` and
`mineral_1_legend.json`, with identical content. The data band is what a viewer draws, and it
looks the legend up by the band's name.

### Continuous

```yaml
  depth_1:
    mapper: continuous
    ramp: viridis
    domain: [0.0, 0.15]
    clip: true                             # else out-of-domain -> nodata
```

### Confidence-driven alpha

```yaml
  mineral_1:
    alpha_from:
      band: mineral_1_agreement
      domain: [0.3, 0.8]
      range: [60, 255]
```

This generalizes what AMD did by hand — alpha 0 for nodata — into something more useful:
**low-agreement pixels fade rather than asserting a confident colour they have not earned.** For a
mode-through-time product where support varies enormously with revisit, that is close to a
requirement, and it is painful to retrofit once rendering is hard-coded.

Available mappers: `categorical`, `continuous`, `threshold` (classed breaks), `composite`
(three bands → RGB).

---

## 4. A callable for the elaborate cases

The escape hatch is the same plugin mechanism as the other four hooks, so a custom mapper is
versioned, entry-point registered, and hashed into provenance like anything else.

```python
class OutputMapper(Protocol):
    outputs: tuple[ImageSpec, ...]

    def render(self, bands: BandStack, aux: AuxAccessor) -> RGBAArray:
        """(H, W, 4) uint8. Free to consult any finished band, and aux."""

    def legend(self) -> Legend:
        """Class table or ramp stops. Sidecar + STAC. Not optional."""
```

`bands` is every band the reduction delivered — derived from the schema, or declared by a
`Reducer` plugin — so a mapper can reason across them:

```python
class ConfidenceShaded:
    """Class colour, hillshaded by terrain, faded by agreement."""
    outputs = (ImageSpec("mineral_1_shaded", "RGBA"),)

    def render(self, bands, aux):
        rgb = self.table[bands["mineral_1"]]
        rgb = rgb * hillshade(aux.raster("dem"))[..., None]
        alpha = np.interp(bands["mineral_1_agreement"], [0.3, 0.8], [60, 255])
        return np.dstack([rgb, alpha]).astype("uint8")

    def legend(self):
        return Legend.categorical(self.table, note="shaded by terrain")
```

Cases config cannot express: blending where minerals co-occur, hillshading against a DEM pulled
through `aux`, bivariate maps of class against confidence.

---

## 5. Rendering is derived, not authoritative

Because the image is a pure function of the data product plus the mapper, **re-rendering never
re-runs the pipeline.** `stratum render --run <id> --mapper <ref>` reads published data blocks and
writes a new image. Consequences worth designing for:

- Colour debates cost seconds, not a rebuild — which is the same iteration argument that motivates
  the GLT cache, one layer up.
- MMGIS can be given a different rendering of the same archival product without forking it.
- The mapper version is part of the *image's* identity, not the data's, so restyling does not
  invalidate the data cache.

---

### Publishing to a map server

`stratum mmgis publish` (`stratum.publish.mmgis`) hands a mosaicked run to an MMGIS instance.
It is a derived view like a rendering, and it writes configuration and catalogue entries only:

| Rule | Why |
|---|---|
| No raster is copied. Each mosaic becomes one MMGIS tile layer whose `url` is the mosaic's own durable name, read in place through MMGIS's TiTiler proxy | The mosaic is already the file a tile server wants ([§7](#7-open-questions) q3); a second copy is a second thing to keep in step |
| A run owns one header in the mission's layer tree and nothing else. Publishing again replaces that header's layers; every other layer, tool and setting is left as it was | A mission holds other people's layers |
| A mission the publisher creates starts with a `Basemaps` header (imagery shown, OpenStreetMap hidden) and four tools - Layers, Legend, Info, Identifier - written once and never touched again | A new MMGIS mission has no basemap, and layers on a blank map cannot be judged; the Identifier is what names the class under the cursor |
| What a new mission starts with is written twice: in the request that creates it and again over the configuration read back | MMGIS merges a new mission over its template and keeps the template's list entries in front, so a view arrives as `[0, 0, 0, lat, lon, zoom]` and tools as duplicates of the template's **[observed]** |
| A layer is named for its asset alone, with the period added only when the run has several. The run is named once, by the header | A layer's name is all a legend or a layer list shows of it, and a run id in front of every one makes them unreadable. Two runs in one mission then share layer names, which MMGIS allows: it requires unique uuids, not names |
| Layer and header uuids are derived from (run, period, asset) | A republish updates a layer in place rather than adding a twin, and a header renamed by hand is still found |
| How a layer is drawn comes from the asset, never its key: `classification:classes` on the collection asset makes it categorical (nearest resampling, a legend of the classes the mosaic holds), anything else is continuous with one stretch - the 2nd and 98th percentile of a decimated read, the preview's stretch | The same rule the preview follows ([§2](#2-the-rule)) |
| A categorical mosaic is registered in MMGIS's own STAC catalogue, through MMGIS's `/stac` proxy: one collection per (run, period, asset), its id derived from them, listing the classes by name under `item_assets.asset`, and holding one item whose asset - keyed `asset`, the key MMGIS asks its tile server for - is the mosaic's durable name. The layer is a `stac-collection:` layer. A republish replaces both documents | The collection is where MMGIS reads class names from, for the legend and for a value read off the map; a legend typed into the layer is a second copy of the class table |
| A categorical layer always carries an explicit colour table for the classes the mosaic holds - the mosaic's embedded table when that distinguishes them, colours by class name when it does not (a run whose colour file names none of its classes publishes one grey). A listed class carries the same colour as its `color_hint` | MMGIS builds the legend from the layer's colour table and lists only what the table draws, so the collection may name every class while the legend shows those on the map. One grey is not a map |
| The colour table is bounded (`COLORMAP_LIMIT`). A band holding more classes than that is still registered, with its class names and no colours, and is drawn as a `turbo` ramp over its class ids. It has no class legend; the names are for a reading off the map | The table rides in every tile request's query string; a granule band has thousands of classes, and a mosaic's embedded table of that size was observed to draw as nothing. MMGIS names a reading from the collection's classes |
| `--no-stac` registers nothing and leaves a categorical layer a plain COG layer with its own legend, each entry carrying the pixel value it stands for (bounded by `LEGEND_LIMIT`) | An MMGIS that does not read a legend from a collection, or whose catalogue the token may not write |
| `--about` takes a Markdown file. It becomes the header's description, which MMGIS's Information button renders; a table in it whose first cell names layers in backticks (a name or an `fnmatch` pattern) supplies each layer's description, a later row overriding an earlier one. Without a note a layer keeps the product's own one-line description | One file describes the run and its layers, and the product's generic line ("best over valid epochs") says little to a reader of the map |
| Every layer asks the tile server for `nearest` resampling, continuous ones included | A mosaic is cut on the map's tile grid, so a map tile is one block of one overview and interpolation changes nothing; but a `bilinear` request for a tile overhanging the mosaic's edge makes TiTiler read the full-resolution data under it, which measured 8-26 s a tile at zoom 5 and over two minutes at zoom 3, against half a second |
| A data layer's `maxZoom` is at least 18 (`DATA_MAX_ZOOM`), stretched from its native zoom | A layer that stops at native zoom plus four vanishes while the basemap still has detail |
| The API token is read from `MMGIS_TOKEN` and appears in no log, error or file | It can rewrite a mission |

Not done: a time-enabled layer (one collection per layer holding an item per period, where today
each period is its own collection and layer), removing the collection of a layer a later publish
drops, registering continuous layers, and the RGBA renderings, which MMGIS does not need when it
can style the data band.

## 6. Lumping resolves through the product's own class table

AMD's `hashmap` keys on raw position — `goethite: [3, 5, 6, 7, 8]`. Positions shift when the
reference matrix gains, loses or deduplicates rows, so a table keyed on them **silently reassigns
minerals on a version bump**, with no error.

The fix is not a better external table. It is to stop maintaining an external table at all:
**every delivered granule embeds its own class table** ([11 §9](11-types.md)), so the authority
travels with the data and cannot drift from the pixels it describes.

Lumping is therefore expressed against **semantic attributes**, resolved per granule at plan time,
and applied at the gather in resolve so snapshots hold product classes
([13 §3](13-snapshot-schema.md)). The file is the categorical layer's `classes`:

```yaml
# classes/cm-v1.yaml
match_on: [library, record, group]     # attributes from the embedded table
classes:
  - {id: 1, name: goethite, members: [{library: sprlb06, record: 882,  group: 1},
                                      {library: splib06, record: 5736, group: 1}]}
  - {id: 3, name: pyrite,   members: [{library: splib06, record: 2568, group: 1}]}
```

Nothing here names a positional index, so the same lumping file survives a vintage change. What
changes between vintages is which integers those attributes resolve *to*, and that resolution is
recomputed per run from the granules actually being read.

**Requirements:**

1. Lumping matches on declared attributes, never on the raw pixel value.
2. Resolution happens at plan time against the granules' embedded tables; an entry matching zero
   or multiple rows is a **plan-time error**, not a runtime surprise. Measured on the delivered
   file, `(library, record, group)` uniquely resolves 292 of 294 entries, so the ambiguous handful
   surface as errors to be reconciled explicitly rather than guessed.
3. The mosaic publishes **its own** class table — the enumeration, with its explicit ids — which is
   the legend requirement in §2 arrived at from the other direction. Ids are never renumbered
   ([13 §5](13-snapshot-schema.md)).

None of this is Tetracorder-specific: the framework matches attributes it was told to match, and
`stratum_emit` supplies only the knowledge that `/mineral_metadata` is where EMIT keeps its table.

---

## 7. Open questions

1. ~~Should the legend format be a STAC `classification:classes` extension entry, a GDAL colour
   table embedded in the COG, or a standalone JSON?~~ **Resolved:** STAC `classification:classes` is
   authoritative. The GDAL colour table in the COG and the JSON sidecar are derived from it at
   publish.
2. ~~Does MMGIS want RGBA COGs, or single-band-plus-colour-table COGs it styles itself?~~
   **Resolved:** both. The data COG for a categorical layer embeds a colour table derived from the
   enumeration, so a viewer that styles single-band rasters can use it directly, and the RGBA
   rendering ships beside it.
3. ~~Overviews/pyramids: build them in publish, or leave to the MMGIS tiling step?~~ **Resolved:**
   both, at two scales. Each per-tile COG carries its own internal overviews (`formats: [cog]`).
   The merge a map server needs is a separate run-level step, `stratum mosaic`
   (`stratum.publish.mosaic`): one COG per layer and period, reprojected to EPSG:3857 on the
   GoogleMapsCompatible tile grid with 256-pixel blocks, so a slippy-map tile at any zoom is one
   internal block of one file. It is written to `products/{run}/mosaic/{start}_{end}/{asset}.tif`
   and recorded as a collection asset with the `overview` role beside the tile asset's own roles,
   class counts summed over the tiles. Categorical bands and RGBA renderings resample nearest,
   continuous bands average - the same rule as the per-tile overviews. An `acquired` band
   (units `s since 1970-01-01 UTC`) resamples nearest too, in both places: it is float64 with
   NaN nodata, but its value is an identifier - the granule's acquisition second, the key into
   `granules.json` ([10 §3](10-provenance.md)) - and the mean of two of them names no granule.
   It is recognised by its units, not its dtype. So is any band whose units are `code` or
   `class` (`types.IDENTIFIER_UNITS`): `mineral_joint_from` is uint16 0/1/2 with no nodata,
   which by dtype is a count, and averaged across a 0 | 2 boundary it reads 1. A plugin that
   delivers a code or a class id in anything but the categorical convention (uint16, nodata
   65535) declares it with those units; no list of band names is kept. The per-tile files remain
   the deliverable; the mosaic is derived from them and can be rebuilt at any time.
