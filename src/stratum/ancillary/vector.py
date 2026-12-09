"""Vector aux sources: features burned onto the tile's grid (05 section 2).

The vector twin of `warp_to_tile`. A source of polygons or lines becomes one uint8 raster per
tile - 0 where no feature lies, the burned value where one does - and from the tile cache onward
it is indistinguishable from a warped categorical raster: cached per tile, windowed per block.

Only the features that can touch the tile are read (a bounding-box query, which a format with a
spatial index answers without scanning the file), so a continental source costs a tile what the
tile holds.
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
from rasterio.warp import transform_bounds, transform_geom

#: The burned raster is uint8 and 0 means "no feature", so a burned value is 1..255.
BURN_MIN, BURN_MAX = 1, 255


class VectorError(RuntimeError):
    """A vector source could not be read or burned as declared."""


def vector_problem(path: Path | str, burn: str | None) -> str | None:
    """Why `path` cannot be burned as declared, or None. Opens the file's header only.

    Checked at plan time and again as the run stages the source, so a missing CRS or a misspelt
    `burn` field fails before compute is provisioned (05 section 5).
    """
    import pyogrio

    try:
        info = pyogrio.read_info(str(path))
    except Exception as e:      # noqa: BLE001 - pyogrio raises its own DataSourceError family
        return f"could not be read as a vector source: {e}"
    if not info.get("crs"):
        return "has no CRS, so it cannot be burned onto the grid (05 section 2)"
    if burn is not None:
        fields = [str(f) for f in info["fields"]]
        if burn not in fields:
            return f"has no field {burn!r} to burn; it has {fields or 'no fields'}"
        dtype = np.dtype(info["dtypes"][fields.index(burn)])
        if dtype.kind not in "iu":
            return (f"field {burn!r} is {dtype.name}, and a burned value is an integer "
                    f"{BURN_MIN}..{BURN_MAX}")
    return None


def _shapes(path: Path | str, tile: Any, burn: str | None) -> list[tuple[Any, int]]:
    """`(geometry, value)` for every feature of `path` whose bounds touch `tile`, in the tile's
    CRS and in file order."""
    import pyogrio
    import shapely

    crs = pyogrio.read_info(str(path))["crs"]
    w, s, e, n = tile.bounds
    same = _same_crs(crs, tile.grid.crs)
    box = (w, s, e, n) if same else transform_bounds(tile.grid.crs, crs, w, s, e, n)
    _, _, wkb, fields = pyogrio.raw.read(str(path), bbox=tuple(box),
                                         columns=[burn] if burn else [])
    values = fields[0] if burn else np.ones(len(wkb), dtype="int64")
    out = []
    for blob, value in zip(wkb, values, strict=True):
        if blob is None:
            continue
        if not BURN_MIN <= int(value) <= BURN_MAX:
            raise VectorError(f"{path}: field {burn!r} holds {int(value)}, and a burned value "
                              f"must be {BURN_MIN}..{BURN_MAX} (0 means no feature)")
        geom = shapely.geometry.mapping(shapely.from_wkb(blob))
        out.append((geom if same else transform_geom(crs, tile.grid.crs, geom), int(value)))
    return out


def _same_crs(a: str, b: str) -> bool:
    from rasterio.crs import CRS

    return CRS.from_user_input(a) == CRS.from_user_input(b)


def burn_to_tile(paths: Sequence[Path | str], tile: Any, *, burn: str | None,
                 all_touched: bool) -> np.ndarray:
    """One (rows, cols) uint8 array on `tile`'s exact grid: 0 where no feature lies, else the
    feature's `burn` field (1 when no field is named).

    `all_touched` is declared, never defaulted, for the reason resampling is: `True` marks every
    cell a feature touches and `False` only cells whose centre it covers, and for a mask those
    are different answers along every shoreline. Parts are burned in the order given and, within
    a part, features in file order - later over earlier, as a raster mosaic composites.
    """
    from rasterio.features import rasterize

    if not paths:
        raise VectorError("burn_to_tile was given no sources")
    shapes = [shape for path in paths for shape in _shapes(path, tile, burn)]
    rows, cols = tile.shape
    if not shapes:
        return np.zeros((rows, cols), dtype="uint8")
    return rasterize(shapes, out_shape=(rows, cols), transform=tile.transform, fill=0,
                     all_touched=all_touched, dtype="uint8")


__all__ = ["BURN_MAX", "BURN_MIN", "VectorError", "burn_to_tile", "vector_problem"]
