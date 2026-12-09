## Thornton Quarry without land cover or fractional cover (method C)

The CONUS 2024 run over one tile around Thornton Quarry, Illinois, with **two things removed**:
the land-cover mask, and the fractional-cover product (FRCOV) as an input. Everything else is
the same method, inputs and year.

**Why this exists.** Both removed inputs take their idea of "urban" from the same place, the
ESA WorldCover map, and WorldCover classes a working quarry's bare rock as built-up:

- The CONUS run drops every cell WorldCover classes as water or built-up.
- FRCOV is fill wherever its own quality flag is set, and that flag is set to *urban* from the
  same WorldCover class. A look with no FRCOV value cannot be scored on bare-ground fraction,
  so it is dropped.

Removing the land-cover mask alone therefore leaves most of the pit empty. This run reads no
FRCOV at all, so nothing here consults WorldCover. Compare the three Thornton and CONUS 2024
headers over the pit to see each filter's effect.

**What it shows.** The pit fills in, and it is group 2 `carbonate_dolomite`. Over this tile:

| Run | Cells delivered | Cells with a mineral ID | Dolomite cells |
|---|---|---|---|
| CONUS 2024 | 60% | 184,474 | 1,580 |
| Land cover removed | 71% | 177,550 | 4,241 |
| Land cover and FRCOV removed (this run) | 93% | 238,219 | 23,239 |

The CONUS run delivers 7% of the dolomite this run does, and 77% of the cells with any
mineral ID.

Five scenes covered the tile in 2024. Roads, rooftops and other built surfaces are delivered
here; open water is still dropped by the L2A water flag.

### How a cell is decided

1. **Looks.** Every overpass of the cell in the year is a look. A look is dropped where it is
   cloud (the SpecTf classifier, with a two-pixel margin), cirrus, water (the L2A flag), the
   swath edge, or steeply shadowed terrain. Land cover and fractional cover are not consulted.
   Scenes more than 80% cloudy are not read at all.
2. **Vote.** Each group is voted on separately: the class most looks agree on is that group's
   consensus.
3. **Gate.** Looks carrying both consensus classes are preferred. A look carrying only one is
   kept as a fallback with a heavy penalty.
4. **Score.** The surviving looks are ranked on nine measures, equally weighted: band depth,
   fit, band-depth uncertainty, cloud probability, scene cloudiness, solar zenith, view zenith,
   path length and air mass. Each measure is the look's rank within the cell, so no measure
   dominates by its units.
5. **Select.** The best-ranked look supplies everything delivered for the cell.

### Reading the layers

| Layer | What it shows |
|---|---|
| `mineral_1`, `mineral_2` | The selected look's class for the group: group 1 is the strongest absorption near 1 µm, group 2 the strongest near 2 µm |
| `depth_1`, `depth_2` | Band depth of that group's class in the selected look. Deeper means a stronger absorption |
| `granule_1` | Which scene was selected, numbered in time order: low numbers are early in the year |
| `acquired_1` | When the selected scene was acquired |
| `selection_penalty` | The selected look's score across the nine measures. Lower is better |
| `agreement` | The share of usable looks that carried the consensus classes. 1 means every look agreed |
| `mode_count` | How many usable looks carried the consensus classes |
| `n_valid` | Usable looks after masking: how many overpasses the cell was decided from |
| `n_observed` | Whether any overpass reached the cell, before masking |
| `n_epochs` | Periods that delivered a value. This run has one period, so it is 1 wherever there is data |
| `*_agreement`, `*_runner_up` | Agreement and second-placed class across periods. This run has one period, so these carry nothing new |
| `*_n` | Periods behind the value beside it. This run has one period, so it is 1 wherever there is data |

Each row above is also what that layer's own Information button shows.
