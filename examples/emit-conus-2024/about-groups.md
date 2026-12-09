## Each group on its own (groups method)

A mosaic of calendar **2024** over the conterminous United States, built by Stratum from the
reprocessed archive (L2B minerals, L1B observation geometry and fractional cover at V002, the
L2A mask at V003). Cells are about 60 m.

5,929 of the year's 7,638 scenes were used; the rest were more than 80% cloudy.

EMIT's mineral product reports two answers per pixel: **group 1**, the strongest absorption
near 1 µm (iron oxides and other electronic features), and **group 2**, the strongest near
2 µm (clays, carbonates, sulfates, micas). This mosaic decides the two groups
**independently**: each picks its own best scene, so `mineral_1` and `mineral_2` of one cell
may come from different dates.

### How a cell is decided

1. **Looks.** Every overpass of the cell in the year is a look. A look is dropped where it is
   cloud (the SpecTf classifier, with a two-pixel margin), cirrus, water, built-up land, the
   swath edge, or steeply shadowed terrain. Scenes more than 80% cloudy are not read at all.
2. **Score.** Each look is ranked on ten measures, equally weighted: band depth, fit,
   band-depth uncertainty, cloud probability, scene cloudiness, bare-ground fraction, solar
   zenith, view zenith, path length and air mass. Band depth, fit and uncertainty are taken
   from the group being decided, so a look can rank well for one group and poorly for the
   other.
3. **Weighted vote.** Each group is voted on separately, and a look's vote counts for its
   quality (one minus its penalty), not for one. The class with the most weight is that
   group's consensus.
4. **Select.** Among the looks holding the consensus, the best-ranked one supplies that
   group's delivered values. There is no gate tying the two groups together.

### Reading the layers

Layers come in pairs, `_1` for group 1 and `_2` for group 2.

| Layer | What it shows |
|---|---|
| `mineral_*` | The group's consensus class: the class with the most vote weight. `_1` is the strongest absorption near 1 µm, `_2` the strongest near 2 µm |
| `look_*` | The group's class in the selected look. It equals the consensus except where no look holding the consensus could be selected |
| `depth_*` | Band depth of the group's class in the selected look. Deeper means a stronger absorption |
| `fit_*` | How well the selected look's spectrum fits the library spectrum, 0 to 1. Higher is better |
| `unc_*` | Band-depth uncertainty of the selected look. Lower is better |
| `granule_*` | Which scene was selected for the group, numbered in time order: low numbers are early in the year |
| `acquired_*` | When the group's selected scene was acquired |
| `penalty_*` | The selected look's score across the ten measures. Lower is better |
| `cloud_prob_*` | Cloud probability of the selected look, from the SpecTf classifier |
| `votes_*` | Vote weight behind the consensus class: the summed quality of the looks that carried it |
| `voters_*` | Total vote weight cast in the cell, over every class |
| `count_*` | How many looks carried the consensus class |
| `vote_share_*` | The consensus class's share of the vote weight. 1 means every look agreed |
| `runner_up_*` | The second-placed class in the vote |
| `bare`, `pv`, `npv` | Fractional cover of group 1's selected look: bare ground, green vegetation and dry vegetation, each 0 to 1 |
| `n_valid` | Usable looks after masking: how many overpasses the cell was decided from |
| `n_observed` | Whether any overpass reached the cell, before masking |
| `n_epochs` | Periods that delivered a value. This run has one period, so it is 1 wherever there is data |
| `*_agreement`, `*_runner_up` | Agreement and second-placed class across periods. This run has one period, so these carry nothing new |
| `*_n` | Periods behind the value beside it. This run has one period, so it is 1 wherever there is data |

Each row above is also what that layer's own Information button shows.

### Changed since the 2023 run

Cells the land-cover map does not cover (open ocean) are now dropped. The 2023 run kept them,
which let bright water through as mineral identifications.
