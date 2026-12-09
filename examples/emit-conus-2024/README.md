# CONUS 2024

The two CONUS 2023 runs of `../emit-conus-2023/`, for calendar 2024. Each manifest is its 2023
counterpart with the year, the run id and the budget changed and nothing else, so the two years
are the same method over the same box and can be compared.

| Manifest | Method | Run id |
|---|---|---|
| `manifest.yaml` | Contender C: one look per cell, chosen by the mode-gated selector | `cm-c-conus-2024` |
| `manifest-groups.yaml` | Each mineral group picks its own look (`select: group`) | `cm-groups-conus-2024` |
| `manifest-groups-no-landcover.yaml` | The groups run without WorldCover or FRCOV; water by vector outline | `cm-groups-conus-2024-nolc` |
| `manifest-thornton-*.yaml` | One tile around Thornton Quarry, Illinois: the experiments behind the row above | `cm-c-thornton-2024-*` |

The inputs are the reprocessed archive, as for 2023: L2B MIN, L1B OBS and FRCOV at V002, the L2A
mask at V003. CMR lists 7,638 granules of each over the box for 2024, against 4,813 for 2023
(counted 2026-12-02), so expect roughly 1.6 times the 2023 work.

## Open water

Both years now reject cells the land-cover map does not cover (`on_missing: reject` on the
`landcover` mask). ESA WorldCover holds no data over open ocean, and a cell without land cover
was kept; the L2A water flag is a reflectance threshold at 1000 nm, which bright water (glint,
haze) passes. The 2023 runs made before this change carry mineral identifications offshore, in
the Gulf of Mexico and off Baja California among other places. A 2023 run made after it will
differ from those there.

## Without the land-cover map

`manifest-groups-no-landcover.yaml` exists to show what the filtered runs remove. At Thornton
Quarry, south of Chicago, ESA WorldCover classes the dry pit floor as built-up, and part of it
as water, and the CONUS runs dropped it although L2B identifies dolomite across it. Removing
the land-cover mask alone (`manifest-thornton-no-landcover.yaml`) brought little back, because
FRCOV is fill wherever its own quality flag says urban and that flag is taken from the same
WorldCover class; a run that reads FRCOV at all loses the same ground. With both removed
(`manifest-thornton-no-landcover-no-frcov.yaml`) the tile delivers 93% of its cells against
60%, and 23,239 dolomite cells against 1,580.

Water then needs another source, and the L2A flag is not enough inland: it flags none of the
reservoir north of that pit. `manifest-thornton-water-outline.yaml` drops water by a vector
outline instead ([05 section 2](../../docs/specs/05-ancillary-data.md)), and the CONUS manifest
does the same with two prepared files - a coastline and a lake inventory:

```bash
# once; the sources are named in the script and are not redistributed here
pixi run python scripts/prepare-water.py GSHHS_f_L1.shp HydroLAKES_polys_v10.shp \
    examples/emit-conus-2024/water
```

`water/` is git-ignored and is staged with the manifest's directory by `make
cloud-run-detached`. The run masks no built-up ground and **no snow**: FRCOV's quality flag was
the only snow screen.

## Running

```bash
pixi run stratum validate -m examples/emit-conus-2024/manifest.yaml
make cloud-run-detached MANIFEST=examples/emit-conus-2024/manifest.yaml ARGS=--dry-run
make cloud-run-detached MANIFEST=examples/emit-conus-2024/manifest.yaml

make cloud-run-detached MANIFEST=examples/emit-conus-2024/manifest-groups.yaml ARGS=--dry-run
make cloud-run-detached MANIFEST=examples/emit-conus-2024/manifest-groups.yaml
```

The two runs share GLTs: the second regrids nothing the first already has.

## What is not known yet

- **Cost and duration.** Neither run has been planned. The dry run prints the estimate; the
  budget was sized to admit the granule count, not from a measurement.
- **How much `on_missing: reject` removes on land.** WorldCover covers all land, so it should be
  nothing, but that has not been measured on a tile.
