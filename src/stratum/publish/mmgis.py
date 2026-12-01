"""Publish a run's layer mosaics to an MMGIS instance (07 section 5).

MMGIS draws a cloud-optimised GeoTIFF through its TiTiler proxy, reading it where it lies, so
publishing copies no raster: each mosaic `stratum mosaic` built becomes one MMGIS tile layer whose
`url` is the mosaic's own `s3://` name. What this module writes is configuration - a header in a
mission's layer tree, holding one layer per mosaic - over MMGIS's Configure API.

A run owns its header and nothing else. Publishing again replaces that header's layers and leaves
every other layer, tool and setting of the mission as it was, and a layer's uuid is derived from
(run, period, asset), so a republish updates a layer in place rather than adding a twin.

How a layer is drawn comes from the mosaic itself, never from its name:

- a band that carries a class table (`classification:classes` on the collection asset) is
  categorical. A mosaic with a colour table is drawn by it - TiTiler applies an embedded table
  without being asked - and the MMGIS legend lists the classes the mosaic actually holds, in
  those colours. One without, or whose table paints every class alike, is given an explicit
  colour map for the same classes, coloured by class name.
- any other band is continuous: stretched between the 2nd and 98th percentile of a decimated
  read of the mosaic, which is the stretch the preview uses.

The token is read from the environment and is never written to a log, an error or a file.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from stratum.preview import render
from stratum.preview.catalog import Products

log = logging.getLogger(__name__)

TOKEN_ENV = "MMGIS_TOKEN"
URL_ENV = "MMGIS_URL"

#: Web-mercator circumference over a 256-pixel tile: the cell size of zoom 0, in metres.
_ZOOM0 = 2 * math.pi * 6378137.0 / 256
#: How far past its native zoom MMGIS may stretch a layer before the map stops zooming.
OVERZOOM = 4
#: A legend longer than this is left off: the granule band of a continental run has thousands of
#: classes, and a legend nobody can scroll is not one.
LEGEND_LIMIT = 400
#: An explicit colour map rides in the query string of every tile request, about 45 encoded
#: bytes a class, and a request line much past 8 KB is refused somewhere along the way.
COLORMAP_LIMIT = 160
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://jl-0.github.io/Stratum/mmgis")


class MMGISError(RuntimeError):
    """MMGIS refused a request, or could not be reached. Never carries the token."""


# ------------------------------------------------------------------------------------ the layers
@dataclass(frozen=True)
class Mosaic:
    """One mosaic as the publisher needs it: where it is, and what was read out of it."""

    asset: str
    period: str
    href: str                      # the durable name MMGIS's tile server opens
    title: str
    description: str
    native_zoom: int
    classes: tuple[dict[str, Any], ...] | None      # None for a continuous band
    palette: dict[int, tuple[int, int, int, int]]   # the COG's own colour table; may be empty
    stretch: tuple[float, float] | None             # continuous bands only


def layer_uuid(run_id: str, period: str, asset: str) -> str:
    """Stable per (run, period, asset), so publishing twice is an update."""
    return str(uuid.uuid5(_NAMESPACE, f"{run_id}/{period}/{asset}"))


def header_uuid(run_id: str) -> str:
    return str(uuid.uuid5(_NAMESPACE, f"{run_id}/"))


def read_mosaics(products: Products, run_id: str, *, href_base: str | None = None,
                 layers: Sequence[str] | None = None) -> list[Mosaic]:
    """The run's data mosaics, each opened once for its zoom, colour table and stretch.

    `href_base` is the products directory as MMGIS's tile server names it. It defaults to the
    products root's own URI, which is right for a bucket; a local root has no name another
    machine can open, so it must be given.
    """
    import rasterio

    base = (href_base or products.uri).rstrip("/")
    if not href_base and not products.workspace.remote:
        raise ValueError(
            f"{products.uri} is a local directory, which an MMGIS tile server cannot open. "
            "Publish from the bucket the products were written to, or pass --href-base with "
            "the URL prefix the server reads them from.")
    wanted = set(layers or ())
    found = [m for m in products.mosaics(run_id) if "data" in (m.get("roles") or ())]
    missing = wanted - {m.get("stratum:asset") for m in found}
    if missing:
        raise ValueError(f"run {run_id!r} has no mosaic for: {', '.join(sorted(missing))}")
    out = []
    with products.gdal_env():
        for m in found:
            asset = str(m["stratum:asset"])
            if wanted and asset not in wanted:
                continue
            classes = m.get("classification:classes")
            path = products.gdal_path(m["href"])
            with rasterio.open(path) as src:
                zoom = round(math.log2(_ZOOM0 / abs(src.transform.a)))
                try:
                    palette = {int(k): tuple(v) for k, v in src.colormap(1).items()}
                except ValueError:
                    palette = {}
            out.append(Mosaic(
                asset=asset, period=str(m.get("stratum:period", "")),
                href=f"{base}/{m['href']}", title=asset,
                description=str(m.get("description", "")), native_zoom=zoom,
                classes=tuple(classes) if classes is not None else None, palette=palette,
                stretch=None if classes is not None else render.measure(path, size=1024)))
    return out


def _hashed_colour(name: str) -> tuple[int, int, int, int]:
    """A colour for a class nothing else colours. Stable, so a legend does not reshuffle."""
    h = hashlib.sha256(name.encode()).digest()
    return (64 + h[0] % 160, 64 + h[1] % 160, 64 + h[2] % 160, 255)


def _class_colours(m: Mosaic) -> dict[int, tuple[int, int, int, int]]:
    """Colour per class the mosaic holds: its own table, else the class's hint, else a hash.
    Class 0 is the reserved "nothing identified" and is left undrawn.

    A table that gives every class it holds the SAME colour is not used: that is what a run
    publishes when its colour file names none of its classes, and a map in one grey says
    nothing. Those classes are coloured by name instead.
    """
    held = [c for c in m.classes or () if int(c["value"]) != 0 and c.get("count") != 0]
    painted = {m.palette[int(c["value"])] for c in held if int(c["value"]) in m.palette}
    palette = m.palette if len(painted) > 1 or len(held) <= 1 else {}
    out = {}
    for c in held:
        value = int(c["value"])
        if value in palette:
            out[value] = palette[value]
        elif c.get("color_hint"):
            hint = str(c["color_hint"]).lstrip("#")
            out[value] = (int(hint[0:2], 16), int(hint[2:4], 16), int(hint[4:6], 16), 255)
        else:
            out[value] = _hashed_colour(str(c.get("name", value)))
    return out


def mmgis_layer(run_id: str, m: Mosaic, *, label: str, bbox: Sequence[float] | None,
                visible: bool = False, colormap: str = "viridis") -> dict[str, Any]:
    """One mosaic as an MMGIS tile layer."""
    name = f"{label} / {m.asset}" + (f" {m.period}" if m.period else "")
    layer: dict[str, Any] = {
        "name": name,
        "uuid": layer_uuid(run_id, m.period, m.asset),
        "type": "tile",
        "description": m.description,
        "visibility": visible,
        "initialOpacity": 1,
        # A COG read through MMGIS's TiTiler proxy. `wmts` is the XYZ row order; left unset
        # MMGIS assumes TMS and asks for every row upside down.
        "sourceType": "COG",
        "url": m.href,
        "throughTileServer": True,
        "tileformat": "wmts",
        "minZoom": 0,
        "maxNativeZoom": m.native_zoom,
        "maxZoom": m.native_zoom + OVERZOOM,
        "cogBands": [1],
        "time": {"enabled": False, "type": "requery", "compositeTile": False,
                 "refreshIntervalEnabled": False},
        "variables": {},
    }
    if bbox is not None:
        layer["boundingBox"] = [float(v) for v in bbox]
    if m.classes is None:
        lo, hi = m.stretch or (0.0, 1.0)
        layer |= {"cogResampling": "bilinear", "cogTransform": True, "cogMin": lo, "cogMax": hi,
                  "cogColormap": colormap}
        return layer

    # Never average a class id. Where the colours are the mosaic's own table nothing is sent:
    # TiTiler applies an embedded table unasked. Otherwise they travel on every tile request,
    # so only the classes present are sent - and past COLORMAP_LIMIT not even those, because
    # the URL would be refused; the layer is then drawn by whatever table the mosaic has.
    colours = _class_colours(m)
    layer["cogResampling"] = "nearest"
    embedded = all(m.palette.get(value) == rgba for value, rgba in colours.items())
    if not embedded and len(colours) <= COLORMAP_LIMIT:
        layer["cogColormapJson"] = json.dumps({str(k): list(v) for k, v in sorted(colours.items())},
                                              separators=(",", ":"))
    elif not embedded:
        return layer
    names = {int(c["value"]): str(c.get("name", c["value"])) for c in m.classes}
    if 0 < len(colours) <= LEGEND_LIMIT:
        layer["variables"]["legend"] = [
            {"color": "#{:02x}{:02x}{:02x}".format(*rgba[:3]), "strokecolor": "#000000",
             "shape": "square", "value": names[value]}
            for value, rgba in sorted(colours.items())]
    return layer


def run_header(run_id: str, mosaics: Sequence[Mosaic], *, label: str | None = None,
               bbox: Sequence[float] | None = None,
               visible: Sequence[str] = ()) -> dict[str, Any]:
    """The run's header: everything this publisher owns in a mission's layer tree."""
    label = label or run_id
    return {
        "name": label, "uuid": header_uuid(run_id), "type": "header",
        "description": f"Stratum run {run_id}", "visibility": True, "controlled": False,
        "sublayers": [mmgis_layer(run_id, m, label=label, bbox=bbox, visible=m.asset in visible)
                      for m in mosaics],
    }


# ------------------------------------------------------------------------------------ the client
class MMGIS:
    """The few Configure API calls a publish needs. One instance per MMGIS."""

    def __init__(self, url: str, token: str, *, timeout: float = 60.0) -> None:
        if not url.startswith(("http://", "https://")):
            raise MMGISError(f"{url!r} is not an http(s) URL")
        self.url = url.rstrip("/")
        self._token = token
        self.timeout = timeout

    def _call(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        request = urllib.request.Request(
            f"{self.url}{path}", method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json",
                     **({} if body is None else {"Content-Type": "application/json"})})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                text = reply.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:300]
            raise MMGISError(f"{method} {path}: HTTP {e.code} {detail}".rstrip()) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise MMGISError(f"{method} {path}: cannot reach {self.url} "
                             f"({type(e).__name__}: {getattr(e, 'reason', e)})") from None
        try:
            doc = json.loads(text)
        except ValueError:
            raise MMGISError(f"{method} {path}: not JSON - is {self.url} an MMGIS? "
                             f"{text[:120]!r}") from None
        # The Configure API answers 200 and says "failure" in the body.
        if isinstance(doc, dict) and doc.get("status") == "failure":
            raise MMGISError(f"{method} {path}: {doc.get('message') or doc}")
        return doc

    def missions(self) -> list[str]:
        return list(self._call("GET", "/api/configure/missions").get("missions", ()))

    def add_mission(self, mission: str, config: Mapping[str, Any]) -> None:
        self._call("POST", "/api/configure/add", {"mission": mission, "config": dict(config)})

    def config(self, mission: str) -> dict[str, Any]:
        from urllib.parse import urlencode

        doc = self._call("GET", "/api/configure/get?" + urlencode({"mission": mission,
                                                                    "full": "true"}))
        return dict(doc["config"])

    def upsert(self, mission: str, config: Mapping[str, Any]) -> None:
        self._call("POST", "/api/configure/upsert", {"mission": mission, "config": dict(config)})


def new_mission_config(bbox: Sequence[float] | None, zoom: int = 5) -> dict[str, Any]:
    """What a mission this publisher creates starts with, merged over MMGIS's own template:
    Earth's radius (the template's is Mars's) and a view on the run."""
    lat, lon = ((bbox[1] + bbox[3]) / 2, (bbox[0] + bbox[2]) / 2) if bbox else (0.0, 0.0)
    return {"msv": {"view": [str(lat), str(lon), str(zoom)],
                    "radius": {"major": "6378137", "minor": "6356752"}}}


def merge_header(config: Mapping[str, Any], header: Mapping[str, Any]) -> dict[str, Any]:
    """`config` with the run's header put in, replacing an earlier publish of the same run.

    Matched by uuid, so renaming the header in MMGIS does not orphan it. A new header goes on
    top. Nothing outside it is touched.
    """
    out = dict(config)
    layers = list(out.get("layers") or ())
    for i, existing in enumerate(layers):
        if existing.get("uuid") == header["uuid"]:
            layers[i] = dict(header)
            break
    else:
        layers.insert(0, dict(header))
    out["layers"] = layers
    return out


def publish(products: Products, run_id: str, client: MMGIS | None, mission: str, *,
            href_base: str | None = None, layers: Sequence[str] | None = None,
            label: str | None = None, visible: Sequence[str] = ()) -> dict[str, Any]:
    """Publish `run_id`'s mosaics under one header of `mission`, creating the mission if it is
    not there. Returns the header written. With `client=None` nothing is sent: the header is
    built and returned, which is the dry run."""
    mosaics = read_mosaics(products, run_id, href_base=href_base, layers=layers)
    if not mosaics:
        raise ValueError(f"run {run_id!r} has no mosaics - build them first: "
                         f"stratum mosaic --run {run_id}")
    collection = products.collection(run_id)
    bbox = (collection.get("extent", {}).get("spatial", {}).get("bbox") or [None])[0]
    header = run_header(run_id, mosaics, label=label or collection.get("title"), bbox=bbox,
                        visible=visible)
    if client is None:
        return header
    if mission not in client.missions():
        log.info("creating mission %s", mission)
        client.add_mission(mission, new_mission_config(bbox))
    client.upsert(mission, merge_header(client.config(mission), header))
    return header


__all__ = [
    "COLORMAP_LIMIT",
    "LEGEND_LIMIT",
    "MMGIS",
    "TOKEN_ENV",
    "URL_ENV",
    "MMGISError",
    "Mosaic",
    "header_uuid",
    "layer_uuid",
    "merge_header",
    "mmgis_layer",
    "new_mission_config",
    "publish",
    "read_mosaics",
    "run_header",
]
