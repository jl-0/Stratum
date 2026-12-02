# CONUS 2024

The two CONUS 2023 runs of `../emit-conus-2023/`, for calendar 2024. Each manifest is its 2023
counterpart with the year, the run id and the budget changed and nothing else, so the two years
are the same method over the same box and can be compared.

| Manifest | Method | Run id |
|---|---|---|
| `manifest.yaml` | Contender C: one look per cell, chosen by the mode-gated selector | `cm-c-conus-2024` |
| `manifest-groups.yaml` | Each mineral group picks its own look (`select: group`) | `cm-groups-conus-2024` |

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
