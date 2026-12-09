"""Prepare the two water outlines a land-cover-free run reads (05 section 2).

    pixi run python scripts/prepare-water.py GSHHS_f_L1.shp HydroLAKES_polys_v10.shp OUT_DIR \
        [--bbox W S E N]

Writes `OUT_DIR/conus-land.fgb` and `OUT_DIR/conus-lakes.fgb`, both EPSG:4326 FlatGeobuf with a
spatial index:

    conus-land.fgb    GSHHG full-resolution level 1: the land side of the coast (lakes are land
                      at this level). A manifest drops what lies OUTSIDE it - open ocean.
    conus-lakes.fgb   HydroLAKES: lakes and reservoirs of 10 ha and more, islands cut out. A
                      manifest drops what lies INSIDE it.

Sources, neither redistributed here:

    GSHHG 2.3.7 (LGPL)       https://www.soest.hawaii.edu/pwessel/gshhg/  gshhg-shp-2.3.7.zip,
                             GSHHS_shp/f/GSHHS_f_L1.shp
    HydroLAKES v1.0 (CC-BY)  https://www.hydrosheds.org/products/hydrolakes

Both are clipped to the box and CUT INTO PIECES. A run burns an outline one tile at a time and
reads the features whose bounds touch the tile, so one polygon the size of a continent - or of
Lake Superior - would be read and rasterised whole for every tile under it. A piece is split
until it is small in vertices; a rectangle of open land stays one five-point polygon however
large, which is why the whole interior costs nothing.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pyogrio
import shapely

CONUS = (-125.5, 24.0, -66.0, 50.0)        # the CONUS manifests' box, with a margin
MAX_VERTICES = 4000                        # a piece larger than this is split again
MIN_SIDE = 0.25                            # degrees: never split below about half a tile


def pieces(geom: shapely.Geometry) -> list[shapely.Geometry]:
    """`geom` as polygons no larger than MAX_VERTICES, split along the longer side of its
    bounds. Halving means each cut works on half the vertices of the last."""
    out: list[shapely.Geometry] = []
    stack = [geom]
    while stack:
        g = stack.pop()
        if g.is_empty:
            continue
        w, s, e, n = g.bounds
        if shapely.get_num_coordinates(g) <= MAX_VERTICES or max(e - w, n - s) <= MIN_SIDE:
            out += [p for p in shapely.get_parts(g) if p.geom_type == "Polygon"]
            continue
        if e - w >= n - s:
            mid = (w + e) / 2
            halves = ((w, s, mid, n), (mid, s, e, n))
        else:
            mid = (s + n) / 2
            halves = ((w, s, e, mid), (w, mid, e, n))
        stack += [shapely.clip_by_rect(g, *box) for box in halves]
    return out


def prepare(src: Path, dst: Path, bbox: tuple[float, float, float, float]) -> int:
    meta, _, wkb, _ = pyogrio.raw.read(str(src), bbox=bbox, columns=[])
    if "4326" not in str(meta["crs"]) and "WGS 84" not in str(meta["crs"]):
        raise SystemExit(f"{src} is {meta['crs']}, not WGS 84 longitude/latitude")
    geoms = shapely.make_valid(shapely.from_wkb(wkb))
    cut = [p for g in shapely.clip_by_rect(geoms, *bbox) for p in pieces(g)]
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.unlink(missing_ok=True)
    pyogrio.raw.write(str(dst), geometry=np.array(shapely.to_wkb(cut), dtype=object),
                      field_data=[], fields=[], crs="EPSG:4326", geometry_type="Polygon",
                      driver="FlatGeobuf")
    print(f"{dst}: {len(geoms)} feature(s) in the box -> {len(cut)} piece(s), "
          f"{dst.stat().st_size / 1e6:.1f} MB")
    return len(cut)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("land", type=Path, help="GSHHS_f_L1.shp")
    parser.add_argument("lakes", type=Path, help="HydroLAKES_polys_v10.shp")
    parser.add_argument("out", type=Path, help="directory to write the two .fgb files into")
    parser.add_argument("--bbox", type=float, nargs=4, default=CONUS,
                        metavar=("W", "S", "E", "N"))
    args = parser.parse_args()
    prepare(args.land, args.out / "conus-land.fgb", tuple(args.bbox))
    prepare(args.lakes, args.out / "conus-lakes.fgb", tuple(args.bbox))


if __name__ == "__main__":
    main()
