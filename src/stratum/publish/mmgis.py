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
  categorical. It is registered in MMGIS's own STAC catalogue - a collection of one item whose
  asset is the mosaic, listing the classes by name - and drawn as a `stac-collection:` layer
  with an explicit colour table for the classes the mosaic holds. MMGIS builds the legend from
  that table and names its entries, and what the Identifier reads, from the collection. The
  colours are the mosaic's own table, or by class name where that table paints every class
  alike. A band holding more classes than a colour table can carry is left a plain COG layer,
  drawn by its embedded table, with no legend.
- any other band is continuous: stretched between the 2nd and 98th percentile of a decimated
  read of the mosaic, which is the stretch the preview uses.

The token is read from the environment and is never written to a log, an error or a file.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import math
import re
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
#: How far past its native zoom MMGIS may stretch a basemap before the map stops zooming.
OVERZOOM = 4
#: The zoom a data layer stays drawn to, stretched from its native zoom: street level, so the
#: data does not vanish while the basemap under it still has detail.
DATA_MAX_ZOOM = 18
#: A legend longer than this is left off: the granule band of a continental run has thousands of
#: classes, and a legend nobody can scroll is not one.
LEGEND_LIMIT = 400
#: An explicit colour map rides in the query string of every tile request, about 42 encoded
#: bytes a class, and a load balancer, Node and the tile server each stop reading headers at
#: 16 KB. 312 classes (12.8 KB) were drawn through all three; this leaves room for a cookie.
COLORMAP_LIMIT = 320
_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://jl-0.github.io/Stratum/mmgis")
#: The asset key MMGIS asks its tile server for (`assets=asset`), whatever the item calls it.
STAC_ASSET = "asset"
_COG = "image/tiff; application=geotiff; profile=cloud-optimized"
_STAC_EXTENSIONS = ["https://stac-extensions.github.io/classification/v2.0.0/schema.json",
                    "https://stac-extensions.github.io/item-assets/v1.0.0/schema.json"]
#: The tools a mission this publisher creates starts with: MMGIS's own three, the legend wide
#: enough for a mineral name (and closed at load: it covers the map), and the Identifier, which
#: names the class under the cursor.
TOOLS: tuple[dict[str, Any], ...] = (
    {"name": "Layers", "icon": "layers", "js": "LayersTool"},
    {"name": "Legend", "icon": "map-legend", "js": "LegendTool",
     "variables": {"width": 375, "displayOnStart": False, "showHeadersInLegend": False}},
    {"name": "Info", "icon": "information-variant", "js": "InfoTool"},
    {"name": "Identifier", "icon": "map-marker", "js": "IdentifierTool"},
)


class MMGISError(RuntimeError):
    """MMGIS refused a request, or could not be reached. Never carries the token."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code                # the HTTP status, when there was one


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


def stac_id(run_id: str, m: Mosaic) -> str:
    """The MMGIS STAC collection a categorical mosaic is registered as. Stable per (run,
    period, asset), like the layer's uuid, and plain enough to sit in a URL path."""
    return re.sub(r"[^a-z0-9]+", "_", f"{run_id}_{m.period}_{m.asset}".lower()).strip("_")


def in_stac(m: Mosaic) -> bool:
    """True if the mosaic is published through MMGIS's STAC catalogue: a categorical band that
    holds a class. The catalogue is where MMGIS reads what a class id is called, for the
    legend where the classes fit in a colour table and for a reading off the map either way."""
    return m.classes is not None and len(_class_colours(m)) > 0


def _interval(m: Mosaic, collection: Mapping[str, Any]) -> tuple[str, str | None]:
    """When the mosaic is of: its period where that is two dates, else the run's extent."""
    found = re.fullmatch(r"(\d{4})(\d{2})(\d{2})_(\d{4})(\d{2})(\d{2})", m.period)
    if found:
        y1, m1, d1, y2, m2, d2 = found.groups()
        return f"{y1}-{m1}-{d1}T00:00:00Z", f"{y2}-{m2}-{d2}T00:00:00Z"
    span = (collection.get("extent", {}).get("temporal", {}).get("interval") or [[None, None]])[0]
    return span[0] or "1970-01-01T00:00:00Z", span[1]


def stac_documents(run_id: str, m: Mosaic, *, label: str, bbox: Sequence[float] | None,
                   collection: Mapping[str, Any] | None = None,
                   ) -> tuple[dict[str, Any], dict[str, Any]]:
    """The collection and its one item that register a categorical mosaic with MMGIS.

    The collection names every class the mosaic's table lists (those it holds only, for a
    table longer than a legend may be), each with the colour it is drawn in where it is drawn.
    The item's asset is the mosaic, under the key MMGIS asks for.
    """
    ident = stac_id(run_id, m)
    colours = _class_colours(m)
    listed = [c for c in m.classes or ()
              if len(m.classes or ()) <= LEGEND_LIMIT or int(c["value"]) in colours]
    classes = []
    for c in listed:
        value = int(c["value"])
        entry: dict[str, Any] = {"value": value, "name": str(c.get("name", value))}
        for key in ("title", "description"):
            if c.get(key):
                entry[key] = str(c[key])
        if value in colours and len(colours) <= COLORMAP_LIMIT:    # past it, a ramp is drawn
            entry["color_hint"] = "{:02x}{:02x}{:02x}".format(*colours[value][:3])
        classes.append(entry)
    west, south, east, north = [float(v) for v in bbox] if bbox is not None else (-180.0, -90.0, 180.0, 90.0)
    start, end = _interval(m, collection or {})
    asset = {"type": _COG, "roles": ["data"], "title": m.asset}
    title = f"{label} / {m.asset}" + (f" {m.period}" if m.period else "")
    return ({
        "type": "Collection", "stac_version": "1.0.0", "stac_extensions": list(_STAC_EXTENSIONS),
        "id": ident, "title": title,
        "description": m.description or f"{m.asset} of Stratum run {run_id}",
        "license": str((collection or {}).get("license") or "proprietary"),
        "extent": {"spatial": {"bbox": [[west, south, east, north]]},
                   "temporal": {"interval": [[start, end]]}},
        "item_assets": {STAC_ASSET: {**asset, "classification:classes": classes}},
        "links": [],
    }, {
        "type": "Feature", "stac_version": "1.0.0", "stac_extensions": [], "id": ident,
        "collection": ident, "bbox": [west, south, east, north],
        "geometry": {"type": "Polygon", "coordinates": [[
            [west, south], [east, south], [east, north], [west, north], [west, south]]]},
        "properties": {"datetime": start, "start_datetime": start,
                       **({"end_datetime": end} if end else {})},
        "assets": {STAC_ASSET: {**asset, "href": m.href}},
        "links": [],
    })


def layer_notes(about: str | None) -> list[tuple[str, str]]:
    """What a write-up says of each layer: the rows of any Markdown table whose first cell names
    layers in backticks (`depth_1`, or a pattern such as `depth_*`), paired with the second
    cell. One file therefore describes both the run and its layers."""
    notes = []
    for line in (about or "").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.lstrip().startswith("|") or len(cells) < 2 or not cells[1]:
            continue
        notes += [(pattern, cells[1]) for pattern in re.findall(r"`([^`]+)`", cells[0])]
    return notes


def layer_note(asset: str, notes: Sequence[tuple[str, str]]) -> str | None:
    """The note for one layer. A later row overrides an earlier one, so a table can describe a
    family (`depth_*`) and then its exceptions (`*_n`)."""
    found = [text for pattern, text in notes if fnmatch.fnmatchcase(asset, pattern)]
    return found[-1] if found else None


def mmgis_layer(run_id: str, m: Mosaic, *, label: str, bbox: Sequence[float] | None,
                visible: bool = False, colormap: str = "viridis",
                stac: bool = True, dated: bool = False,
                notes: Sequence[tuple[str, str]] = ()) -> dict[str, Any]:
    """One mosaic as an MMGIS tile layer. `notes` (see `layer_notes`) supplies the description
    its Information button shows; without a note it is the product's own one-line description. With `stac=False` a categorical mosaic stays a plain
    COG layer carrying its own legend, for an MMGIS whose STAC catalogue cannot be written.

    The layer is named for its asset alone: the header above it already names the run, and a
    long name is all a legend or a layer list shows of it. `dated` adds the period, which a
    run of several periods needs to tell its layers apart. Two runs in one mission therefore
    share layer names; uuids, not names, are what MMGIS requires to be unique."""
    name = m.asset + (f" {m.period}" if dated and m.period else "")
    layer: dict[str, Any] = {
        "name": name,
        "uuid": layer_uuid(run_id, m.period, m.asset),
        "type": "tile",
        "description": layer_note(m.asset, notes) or m.description,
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
        "maxZoom": max(DATA_MAX_ZOOM, m.native_zoom + OVERZOOM),
        "cogBands": [1],
        "time": {"enabled": False, "type": "requery", "compositeTile": False,
                 "refreshIntervalEnabled": False},
        "variables": {},
    }
    if bbox is not None:
        layer["boundingBox"] = [float(v) for v in bbox]
    if m.classes is None:
        lo, hi = m.stretch or (0.0, 1.0)
        # Nearest, not bilinear. A mosaic is cut on the map's own tile grid, so a map tile is
        # one block of one overview and there is nothing to interpolate; and for a tile that
        # overhangs the mosaic's edge TiTiler answers a bilinear request by reading the full-
        # resolution data under it - minutes per tile when zoomed out, for the same picture.
        layer |= {"cogResampling": "nearest", "cogTransform": True, "cogMin": lo, "cogMax": hi,
                  "cogColormap": colormap}
        return layer

    # Never average a class id. Where the colours are the mosaic's own table nothing is sent:
    # TiTiler applies an embedded table unasked. Otherwise they travel on every tile request,
    # so only the classes present are sent - and past COLORMAP_LIMIT not even those, because
    # the URL would be refused. Such a band (a continental run's granule ids) is drawn as a
    # ramp over its ids instead: a mosaic's own table of thousands of entries was seen to draw
    # as nothing, and neighbouring scenes only need telling apart, not naming by colour.
    colours = _class_colours(m)
    layer["cogResampling"] = "nearest"
    ramp = {"cogTransform": True, "cogMin": min(colours, default=0),
            "cogMax": max(colours, default=1), "cogColormap": "turbo"}
    if stac and in_stac(m):
        # Read through the collection `stac_documents` registers, which is where MMGIS finds
        # the class names. A colour table that fits is always sent, even where it repeats the
        # mosaic's own: MMGIS builds the legend from it, so the legend lists what is drawn and
        # no more. A ramp has no class legend; the names still answer a reading off the map.
        del layer["cogBands"]
        layer |= {"sourceType": "stac-collection", "url": f"stac-collection:{stac_id(run_id, m)}",
                  "throughTileServer": False}
        if len(colours) > COLORMAP_LIMIT:
            return layer | ramp
        layer |= {"cogTransform": False,
                  "cogColormapJson": json.dumps({str(k): list(v) for k, v in sorted(colours.items())},
                                                separators=(",", ":"))}
        return layer
    if len(colours) > COLORMAP_LIMIT:
        return layer | ramp
    embedded = all(m.palette.get(value) == rgba for value, rgba in colours.items())
    if not embedded:
        layer["cogColormapJson"] = json.dumps({str(k): list(v) for k, v in sorted(colours.items())},
                                              separators=(",", ":"))
    names = {int(c["value"]): str(c.get("name", c["value"])) for c in m.classes}
    if 0 < len(colours) <= LEGEND_LIMIT:
        layer["variables"]["legend"] = [
            {"color": "#{:02x}{:02x}{:02x}".format(*rgba[:3]), "strokecolor": "#000000",
             "shape": "square", "value": names[value], "propertyValue": value}
            for value, rgba in sorted(colours.items())]
    return layer


def run_header(run_id: str, mosaics: Sequence[Mosaic], *, label: str | None = None,
               bbox: Sequence[float] | None = None,
               visible: Sequence[str] = (), stac: bool = True,
               about: str | None = None) -> dict[str, Any]:
    """The run's header: everything this publisher owns in a mission's layer tree. `about` is
    Markdown, and is what the header's Information button shows in MMGIS's layer list; a table
    in it that names layers also describes each layer (`layer_notes`)."""
    label = label or run_id
    notes = layer_notes(about)
    dated = len({m.period for m in mosaics}) > 1
    return {
        "name": label, "uuid": header_uuid(run_id), "type": "header",
        "description": (about or "").strip() or f"Stratum run {run_id}",
        "visibility": True, "controlled": False,
        "sublayers": [mmgis_layer(run_id, m, label=label, bbox=bbox, visible=m.asset in visible,
                                  stac=stac, dated=dated, notes=notes)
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
            raise MMGISError(f"{method} {path}: HTTP {e.code} {detail}".rstrip(), e.code) from None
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

    def _stac_put(self, made: str, existing: str, doc: Mapping[str, Any]) -> None:
        """Create, or replace what is there. Through MMGIS's `/stac` proxy, which lets a
        write through for a token whose owner may write STAC data."""
        try:
            self._call("POST", made, doc)
        except MMGISError as e:
            if e.code != 409:
                raise
            self._call("PUT", existing, doc)

    def register(self, collection: Mapping[str, Any], item: Mapping[str, Any]) -> None:
        """Put a collection and its item in MMGIS's STAC catalogue, replacing an earlier
        publish of the same ones."""
        from urllib.parse import quote

        at = f"/stac/collections/{quote(str(collection['id']), safe='')}"
        self._stac_put("/stac/collections", at, collection)
        self._stac_put(f"{at}/items", f"{at}/items/{quote(str(item['id']), safe='')}", item)


# The basemaps a mission this publisher creates starts with - the two the preview viewer offers.
# The browser fetches them itself, so MMGIS's own tile server is not involved. (name, url, top
# native zoom, shown at first)
BASEMAPS: tuple[tuple[str, str, int, bool], ...] = (
    ("Imagery",
     "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
     19, True),
    ("OpenStreetMap", "https://tile.openstreetmap.org/{z}/{x}/{y}.png", 19, False),
)


def basemap_header() -> dict[str, Any]:
    """A header of plain XYZ basemaps. Written once, when the mission is created; after that it
    is the mission owner's to change or delete, and no publish touches it again."""
    return {
        "name": "Basemaps", "uuid": str(uuid.uuid5(_NAMESPACE, "basemaps/")), "type": "header",
        "description": "", "visibility": True, "controlled": False,
        "sublayers": [{
            "name": name, "uuid": str(uuid.uuid5(_NAMESPACE, f"basemaps/{name}")), "type": "tile",
            "description": "", "visibility": shown, "initialOpacity": 1,
            "url": url, "tileformat": "wmts", "minZoom": 0, "maxNativeZoom": native,
            "maxZoom": native + OVERZOOM,
            "time": {"enabled": False, "type": "requery", "compositeTile": False,
                     "refreshIntervalEnabled": False},
            "variables": {},
        } for name, url, native, shown in BASEMAPS],
    }


def new_mission_config(bbox: Sequence[float] | None, zoom: int = 5) -> dict[str, Any]:
    """What a mission this publisher creates starts with, merged over MMGIS's own template:
    Earth's radius (the template's is Mars's), a view on the run, basemaps to draw under it -
    a new mission otherwise has none, and the run's layers would sit on a blank map - and the
    tools a class map is read with."""
    lat, lon = ((bbox[1] + bbox[3]) / 2, (bbox[0] + bbox[2]) / 2) if bbox else (0.0, 0.0)
    return {"msv": {"view": [str(lat), str(lon), str(zoom)],
                    "radius": {"major": "6378137", "minor": "6356752"}},
            "layers": [basemap_header()], "tools": [dict(t) for t in TOOLS]}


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
            label: str | None = None, visible: Sequence[str] = (),
            stac: bool = True, about: str | None = None) -> dict[str, Any]:
    """Publish `run_id`'s mosaics under one header of `mission`, creating the mission if it is
    not there. Returns the header written. With `client=None` nothing is sent: the header is
    built and returned, which is the dry run. `stac=False` registers nothing in MMGIS's STAC
    catalogue and leaves every layer a plain COG layer."""
    mosaics = read_mosaics(products, run_id, href_base=href_base, layers=layers)
    if not mosaics:
        raise ValueError(f"run {run_id!r} has no mosaics - build them first: "
                         f"stratum mosaic --run {run_id}")
    collection = products.collection(run_id)
    bbox = (collection.get("extent", {}).get("spatial", {}).get("bbox") or [None])[0]
    label = label or collection.get("title") or run_id
    header = run_header(run_id, mosaics, label=label, bbox=bbox, visible=visible, stac=stac,
                        about=about)
    if client is None:
        return header
    # Before the layers that read them, so a layer never names a collection that is not there.
    for m in mosaics:
        if stac and in_stac(m):
            log.info("registering %s", stac_id(run_id, m))
            client.register(*stac_documents(run_id, m, label=label, bbox=bbox,
                                            collection=collection))
    if mission not in client.missions():
        log.info("creating mission %s", mission)
        start = new_mission_config(bbox)
        client.add_mission(mission, start)
        # MMGIS merges what it is given over its template and, for lists, keeps the template's
        # entries in front: the view came back as [0, 0, 0, lat, lon, zoom] and the map opened
        # at 0, 0, and the tools would follow the template's three as duplicates. Upsert
        # replaces, so both are set again here.
        config = client.config(mission)
        config["msv"] = {**config.get("msv", {}), "view": start["msv"]["view"]}
        config["tools"] = start["tools"]
    else:
        config = client.config(mission)
    client.upsert(mission, merge_header(config, header))
    return header


__all__ = [
    "COLORMAP_LIMIT",
    "LEGEND_LIMIT",
    "MMGIS",
    "STAC_ASSET",
    "TOKEN_ENV",
    "TOOLS",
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
    "stac_documents",
    "stac_id",
]
