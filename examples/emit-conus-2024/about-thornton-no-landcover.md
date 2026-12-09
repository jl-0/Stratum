## Thornton Quarry without the land-cover mask (method C)

The CONUS 2024 run over one tile around Thornton Quarry, Illinois, with **one rule removed**:
the land-cover mask. Everything else is the same method, inputs and year.

**Why this exists.** The CONUS run drops every cell the ESA WorldCover map classes as water or
built-up. WorldCover classes a working quarry's bare rock as built-up, so most of this pit is
empty in the CONUS run, although EMIT's own mineral product identifies dolomite across it.
Compare this header with the CONUS 2024 header over the pit: the cells that appear only here
are the ones land cover removed.

**What it shows.** Removing the rule brings back 15% more cells over this tile, but most of
the pit floor stays empty. A second input drops it: the fractional-cover product (FRCOV) is
fill over about two thirds of the pit, and this method needs a bare-ground fraction for every
look it scores. So two things remove quarry rock, not one. Where both inputs allow a cell, the
pit is group 2 `carbonate_dolomite`.

Five scenes covered the tile in 2024. Roads, rooftops and other built surfaces are delivered
here wherever FRCOV has a value; open water is still dropped by the L2A water flag.

### How a cell is decided

1. **Looks.** Every overpass of the cell in the year is a look. A look is dropped where it is
   cloud (the SpecTf classifier, with a two-pixel margin), cirrus, water (the L2A flag), the
   swath edge, or steeply shadowed terrain. Land cover is not consulted. Scenes more than 80% cloudy are not read at all.
2. **Vote.** Each group is voted on separately: the class most looks agree on is that group's
   consensus.
3. **Gate.** Looks carrying both consensus classes are preferred. A look carrying only one is
   kept as a fallback with a heavy penalty.
4. **Score.** The surviving looks are ranked on ten measures, equally weighted: band depth,
   fit, band-depth uncertainty, cloud probability, scene cloudiness, bare-ground fraction,
   solar zenith, view zenith, path length and air mass. Each measure is the look's rank within
   the cell, so no measure dominates by its units.
5. **Select.** The best-ranked look supplies everything delivered for the cell.

### Reading the layers

| Layer | What it shows |
|---|---|
| `mineral_1`, `mineral_2` | The selected look's class for the group: group 1 is the strongest absorption near 1 µm, group 2 the strongest near 2 µm |
| `depth_1`, `depth_2` | Band depth of that group's class in the selected look. Deeper means a stronger absorption |
| `granule_1` | Which scene was selected, numbered in time order: low numbers are early in the year |
| `acquired_1` | When the selected scene was acquired |
| `bare`, `pv`, `npv` | Fractional cover of the selected look: bare ground, green vegetation and dry vegetation, each 0 to 1 |
| `selection_penalty` | The selected look's score across the ten measures. Lower is better |
| `agreement` | The share of usable looks that carried the consensus classes. 1 means every look agreed |
| `mode_count` | How many usable looks carried the consensus classes |
| `n_valid` | Usable looks after masking: how many overpasses the cell was decided from |
| `n_observed` | Whether any overpass reached the cell, before masking |
| `n_epochs` | Periods that delivered a value. This run has one period, so it is 1 wherever there is data |
| `*_agreement`, `*_runner_up` | Agreement and second-placed class across periods. This run has one period, so these carry nothing new |
| `*_n` | Periods behind the value beside it. This run has one period, so it is 1 wherever there is data |

Each row above is also what that layer's own Information button shows.
