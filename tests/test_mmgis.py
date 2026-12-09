"""Publishing a run's mosaics to MMGIS (07 section 5): the layers built from a mosaic, and the
Configure API conversation, against a stand-in server that records what it was sent."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from click.testing import CliRunner
from test_preview import write_products

from stratum.cli import main
from stratum.preview.catalog import Products
from stratum.publish.mmgis import (
    MMGIS,
    MMGISError,
    header_uuid,
    merge_header,
    publish,
    read_mosaics,
    stac_id,
)
from stratum.publish.mosaic import run_mosaics

RUN = "run-a"
BASE = "s3://bucket/products"
TOKEN = "mmgis_test_0123456789abcdef"


@pytest.fixture
def products(tmp_path: Path) -> Products:
    write_products(tmp_path)
    p = Products.open(tmp_path)
    run_mosaics(p, RUN)
    return p


class FakeMMGIS:
    """Enough of the Configure API and the STAC proxy to publish against, and a record of
    every request."""

    def __init__(self, missions: dict[str, dict] | None = None) -> None:
        self.missions = dict(missions or {})
        self.collections: dict[str, dict] = {}
        self.items: dict[str, dict[str, dict]] = {}
        self.requests: list[tuple[str, str, str | None]] = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def _reply(self, doc, status: int = 200) -> None:
                body = json.dumps(doc).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _handle(self) -> None:
                size = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(size)) if size else None
                fake.requests.append((self.command, self.path, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._reply({"status": "failure", "message": "Unauthorized Token!"}, 401)
                route = self.path.split("?")[0]
                if route == "/api/configure/missions":
                    return self._reply({"status": "success", "missions": sorted(fake.missions)})
                if route == "/api/configure/add":
                    made = {"msv": {}, "layers": [], **body["config"]}
                    # As MMGIS 5.5.5 does: its template's lists stay in front of the ones given.
                    if "view" in made["msv"]:
                        made["msv"] = {**made["msv"], "view": ["0", "0", "0", *made["msv"]["view"]]}
                    made["tools"] = [{"name": "Layers"}, {"name": "Legend"}, {"name": "Info"},
                                     *body["config"].get("tools", [])]
                    fake.missions[body["mission"]] = made
                    return self._reply({"status": "success"})
                if route == "/api/configure/get":
                    mission = self.path.split("mission=")[1].split("&")[0]
                    return self._reply({"status": "success", "mission": mission,
                                        "config": fake.missions[mission], "version": 1})
                if route == "/api/configure/upsert":
                    if not body["config"].get("layers"):
                        return self._reply({"status": "failure", "message": "no layers"})
                    fake.missions[body["mission"]] = body["config"]
                    return self._reply({"status": "success"})
                # The STAC proxy: stac-fastapi's transactions, which refuse a second POST.
                parts = route.strip("/").split("/")
                if parts[:2] == ["stac", "collections"]:
                    if self.command == "POST" and len(parts) == 2:
                        if body["id"] in fake.collections:
                            return self._reply({"code": "ConflictError"}, 409)
                        fake.collections[body["id"]] = body
                        return self._reply(body, 201)
                    if self.command == "PUT" and len(parts) == 3:
                        fake.collections[parts[2]] = body
                        return self._reply(body)
                    held = fake.items.setdefault(parts[2], {})
                    if self.command == "POST" and parts[3:] == ["items"]:
                        if body["id"] in held:
                            return self._reply({"code": "ConflictError"}, 409)
                        held[body["id"]] = body
                        return self._reply(body, 201)
                    if self.command == "PUT" and len(parts) == 5:
                        held[parts[4]] = body
                        return self._reply(body)
                self._reply({"status": "failure", "message": "no such route"}, 404)

            do_GET = do_POST = do_PUT = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    fake = FakeMMGIS()
    yield fake
    fake.close()


# ------------------------------------------------------------------------------------ the layers
def test_a_local_root_needs_to_be_told_where_the_server_reads_from(products: Products) -> None:
    with pytest.raises(ValueError, match="href-base"):
        read_mosaics(products, RUN)


def test_a_layer_is_a_cog_read_in_place_through_the_tile_server(products: Products) -> None:
    header = publish(products, RUN, None, "M", href_base=BASE, stac=False)
    layers = {layer["name"]: layer for layer in header["sublayers"]}
    assert set(layers) == {"mineral_1", "depth_1"}
    for asset, layer in layers.items():
        assert layer["type"] == "tile" and layer["sourceType"] == "COG"
        assert layer["url"].startswith(f"{BASE}/{RUN}/mosaic/") and layer["url"].endswith(f"{asset}.tif")
        # XYZ rows; MMGIS's default for a tile layer is TMS.
        assert layer["throughTileServer"] is True and layer["tileformat"] == "wmts"
        assert 0 == layer["minZoom"] <= layer["maxNativeZoom"] < layer["maxZoom"]
        assert layer["maxZoom"] >= 18                          # still drawn at street level
        # Bilinear makes TiTiler read full resolution under a tile overhanging the mosaic.
        assert layer["cogResampling"] == "nearest"
        assert len(layer["boundingBox"]) == 4


def test_a_categorical_layer_is_never_averaged_and_lists_the_classes_it_holds(
        products: Products) -> None:
    header = publish(products, RUN, None, "M", href_base=BASE, layers=["mineral_1"], stac=False)
    (layer,) = header["sublayers"]
    assert layer["cogResampling"] == "nearest" and "cogTransform" not in layer
    table = [c for m in products.mosaics(RUN) if m["stratum:asset"] == "mineral_1"
             for c in m["classification:classes"] if c["value"] != 0 and c.get("count") != 0]
    assert table and {e["value"] for e in layer["variables"]["legend"]} == {c["name"] for c in table}
    # The pixel value an entry stands for, which is what a reading off the map is matched on.
    assert {e["propertyValue"] for e in layer["variables"]["legend"]} == {c["value"] for c in table}
    assert all(e["color"].startswith("#") and len(e["color"]) == 7
               for e in layer["variables"]["legend"])


def test_a_categorical_layer_is_read_through_a_stac_collection_that_names_its_classes(
        products: Products, server: FakeMMGIS) -> None:
    publish(products, RUN, MMGIS(server.url, TOKEN), "M", href_base=BASE)
    layers = {layer["name"]: layer
              for layer in server.missions["M"]["layers"][0]["sublayers"]}
    assert layers["depth_1"]["sourceType"] == "COG"             # a continuous band is not in STAC
    layer = layers["mineral_1"]
    (ident,) = server.collections
    assert layer["sourceType"] == "stac-collection" and layer["url"] == f"stac-collection:{ident}"
    assert layer["cogResampling"] == "nearest" and layer["cogTransform"] is False
    assert "legend" not in layer["variables"] and "cogBands" not in layer
    table = [c for m in products.mosaics(RUN) if m["stratum:asset"] == "mineral_1"
             for c in m["classification:classes"]]
    drawn = json.loads(layer["cogColormapJson"])
    assert set(drawn) == {str(c["value"]) for c in table if c["value"] != 0 and c.get("count") != 0}

    # The collection names every class; the colour of one that is drawn is the colour it is drawn in.
    collection = server.collections[ident]
    listed = collection["item_assets"]["asset"]["classification:classes"]
    assert {(c["value"], c["name"]) for c in listed} == {(c["value"], c["name"]) for c in table}
    for c in listed:
        if str(c["value"]) in drawn:
            assert c["color_hint"] == "{:02x}{:02x}{:02x}".format(*drawn[str(c["value"])][:3])
        else:
            assert "color_hint" not in c
    # One item, whose asset - under the key MMGIS asks for - is the mosaic where it lies.
    (item,) = server.items[ident].values()
    assert item["collection"] == ident and item["properties"]["datetime"]
    assert item["assets"]["asset"]["href"].startswith(f"{BASE}/{RUN}/mosaic/")
    assert item["assets"]["asset"]["href"].endswith("mineral_1.tif")
    # Registered before the mission's layers name it.
    paths = [path.split("?")[0] for _, path, _ in server.requests]
    assert paths.index("/stac/collections") < paths.index("/api/configure/upsert")

    # A second publish replaces both rather than failing on what is there.
    publish(products, RUN, MMGIS(server.url, TOKEN), "M", href_base=BASE)
    assert list(server.collections) == [ident] and len(server.items[ident]) == 1
    assert ("PUT", f"/stac/collections/{ident}") in {(m, p) for m, p, _ in server.requests}


def test_a_band_with_more_classes_than_a_colour_table_carries_is_drawn_as_a_ramp() -> None:
    """A granule band: thousands of ids. No table fits a tile URL, so it is drawn as a ramp -
    and still registered, because the collection is where a reading off the map gets its name."""
    from stratum.publish.mmgis import COLORMAP_LIMIT, Mosaic, in_stac, mmgis_layer, stac_documents

    def mosaic(n):
        classes = tuple({"value": i, "name": f"g{i}", "count": 1} for i in range(n + 1))
        return Mosaic("granule", "p", "s3://b/g.tif", "granule", "", 11, classes,
                      {i: (i % 255, 1, 2, 255) for i in range(1, n + 1)}, None)
    few, many = mosaic(COLORMAP_LIMIT), mosaic(COLORMAP_LIMIT + 1)
    assert in_stac(few) and in_stac(many)
    assert "cogColormapJson" in mmgis_layer(RUN, few, label=RUN, bbox=None)

    layer = mmgis_layer(RUN, many, label=RUN, bbox=None)
    assert layer["url"] == f"stac-collection:{stac_id(RUN, many)}"
    assert layer["cogResampling"] == "nearest" and "cogColormapJson" not in layer
    assert (layer["cogTransform"], layer["cogMin"], layer["cogMax"]) == (True, 1, COLORMAP_LIMIT + 1)
    assert layer["cogColormap"] == "turbo"
    classes = stac_documents(RUN, many, label=RUN, bbox=None)[0]["item_assets"]["asset"][
        "classification:classes"]
    assert {"value": 1, "name": "g1"} in classes         # named, and no colour: a ramp draws it
    assert not any("color_hint" in c for c in classes)

    plain = mmgis_layer(RUN, many, label=RUN, bbox=None, stac=False)
    assert plain["sourceType"] == "COG" and plain["cogColormap"] == "turbo"
    assert plain["variables"] == {}
    assert stac_id("Run-A.2", mosaic(1)) == "run_a_2_p_granule"


def test_a_table_that_paints_every_class_alike_is_replaced_by_colours_per_name() -> None:
    """A run whose colour file names none of its classes publishes one grey for all of them."""
    from stratum.publish.mmgis import Mosaic, mmgis_layer

    grey = (128, 128, 128, 255)
    classes = ({"value": 0, "name": "none", "count": 9}, {"value": 1, "name": "a", "count": 3},
               {"value": 2, "name": "b", "count": 0}, {"value": 3, "name": "c", "count": 5})
    def layer(palette):
        return mmgis_layer(RUN, Mosaic("m", "p", "s3://b/m.tif", "m", "", 11, classes, palette,
                                       None), label=RUN, bbox=None, stac=False)
    alike = layer({1: grey, 2: grey, 3: grey})
    sent = json.loads(alike["cogColormapJson"])
    assert set(sent) == {"1", "3"} and sent["1"] != sent["3"]       # held classes only
    assert [e["value"] for e in alike["variables"]["legend"]] == ["a", "c"]
    own = layer({1: (200, 0, 0, 255), 3: (0, 0, 200, 255)})
    assert "cogColormapJson" not in own                             # the mosaic's own table
    assert [e["color"] for e in own["variables"]["legend"]] == ["#c80000", "#0000c8"]


def test_a_continuous_layer_carries_one_stretch(products: Products) -> None:
    header = publish(products, RUN, None, "M", href_base=BASE, layers=["depth_1"])
    (layer,) = header["sublayers"]
    assert layer["cogTransform"] is True and layer["cogMin"] < layer["cogMax"]
    assert layer["cogColormap"] and "legend" not in layer["variables"]


def test_a_layer_the_run_has_no_mosaic_for_is_an_error(products: Products) -> None:
    with pytest.raises(ValueError, match="nope"):
        publish(products, RUN, None, "M", href_base=BASE, layers=["nope"])


def test_the_header_replaces_an_earlier_publish_and_nothing_else() -> None:
    other = {"name": "Basemap", "uuid": "b", "type": "tile"}
    old = {"name": "renamed by hand", "uuid": header_uuid(RUN), "type": "header", "sublayers": [1]}
    new = {"name": RUN, "uuid": header_uuid(RUN), "type": "header", "sublayers": [2, 3]}
    merged = merge_header({"tools": ["t"], "layers": [other, old]}, new)
    assert merged == {"tools": ["t"], "layers": [other, new]}
    assert merge_header({"layers": [other]}, new)["layers"] == [new, other]


# ------------------------------------------------------------------------------- the conversation
def test_publishing_creates_the_mission_then_is_idempotent(products: Products,
                                                           server: FakeMMGIS) -> None:
    client = MMGIS(server.url, TOKEN)
    publish(products, RUN, client, "Minerals", href_base=BASE)
    config = server.missions["Minerals"]
    assert config["msv"]["radius"]["major"] == "6378137"       # Earth, not the template's Mars
    # MMGIS's three tools and the Identifier, once each, the legend open at load.
    assert [t["name"] for t in config["tools"]] == ["Layers", "Legend", "Info", "Identifier"]
    assert config["tools"][1]["variables"] == {"width": 375, "displayOnStart": False,
                                               "showHeadersInLegend": False}
    lat, lon, zoom = config["msv"]["view"]                     # not behind the template's 0, 0, 0
    assert (float(lat), float(lon)) != (0.0, 0.0) and zoom == "5"
    # A new mission gets basemaps under the run: without them the layers sit on a blank map.
    header, basemaps = config["layers"]
    assert header["uuid"] == header_uuid(RUN) and len(header["sublayers"]) == 2
    assert basemaps["name"] == "Basemaps"
    assert [(b["name"], b["visibility"]) for b in basemaps["sublayers"]] == [
        ("Imagery", True), ("OpenStreetMap", False)]
    assert all("{z}" in b["url"] and "sourceType" not in b for b in basemaps["sublayers"])

    # After that the basemaps are the mission owner's: deleted by hand, they stay deleted.
    config["layers"].remove(basemaps)
    config["layers"].append({"name": "by hand", "uuid": "x", "type": "tile"})
    publish(products, RUN, client, "Minerals", href_base=BASE, layers=["depth_1"])
    assert [layer["name"] for layer in server.missions["Minerals"]["layers"]] == [RUN, "by hand"]
    assert len(server.missions["Minerals"]["layers"][0]["sublayers"]) == 1
    assert sum(path == "/api/configure/add" for _, path, _ in server.requests) == 1


def test_a_refusal_is_reported_without_the_token(products: Products, server: FakeMMGIS) -> None:
    with pytest.raises(MMGISError) as e:
        publish(products, RUN, MMGIS(server.url, "wrong-token-value"), "Minerals", href_base=BASE)
    assert "401" in str(e.value) and "wrong-token-value" not in str(e.value)


def test_an_unreachable_server_is_an_error_not_a_traceback(products: Products) -> None:
    with pytest.raises(MMGISError, match="cannot reach"):
        publish(products, RUN, MMGIS("http://127.0.0.1:9", TOKEN, timeout=2), "M", href_base=BASE)


# --------------------------------------------------------------------------------------- the CLI
def test_the_command_publishes_with_the_token_from_the_environment(
        products: Products, server: FakeMMGIS, tmp_path: Path) -> None:
    result = CliRunner().invoke(main, [
        "mmgis", "publish", "--root", str(tmp_path), "--run", RUN, "--mission", "Minerals",
        "--url", server.url, "--href-base", BASE, "--visible", "mineral_1"],
        env={"MMGIS_TOKEN": TOKEN})
    assert result.exit_code == 0, result.output
    assert "2 layer(s)" in result.output and TOKEN not in result.output
    on = {layer["name"]: layer["visibility"]
          for layer in server.missions["Minerals"]["layers"][0]["sublayers"]}
    assert sorted(on.values()) == [False, True]


def test_a_dry_run_prints_the_header_and_sends_nothing(products: Products, server: FakeMMGIS,
                                                       tmp_path: Path) -> None:
    result = CliRunner().invoke(main, [
        "mmgis", "publish", "--root", str(tmp_path), "--run", RUN, "--mission", "Minerals",
        "--href-base", BASE, "--dry-run"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["uuid"] == header_uuid(RUN)
    assert server.requests == []


def test_the_command_refuses_to_publish_without_a_token(products: Products, tmp_path: Path) -> None:
    result = CliRunner().invoke(main, [
        "mmgis", "publish", "--root", str(tmp_path), "--run", RUN, "--mission", "Minerals",
        "--url", "http://127.0.0.1:9", "--href-base", BASE], env={"MMGIS_TOKEN": ""})
    assert result.exit_code != 0 and "MMGIS_TOKEN" in result.output


def test_the_header_carries_the_write_up_its_information_button_shows() -> None:
    from stratum.publish.mmgis import run_header

    assert run_header(RUN, [])["description"] == f"Stratum run {RUN}"
    assert run_header(RUN, [], about="  ")["description"] == f"Stratum run {RUN}"
    assert run_header(RUN, [], about="## Method\n\nHow.\n")["description"] == "## Method\n\nHow."


def test_a_table_in_the_write_up_describes_each_layer_it_names() -> None:
    from stratum.publish.mmgis import layer_note, layer_notes

    notes = layer_notes(
        "## Method\n\n"
        "| Layer | What it shows |\n|---|---|\n"
        "| `mineral_1`, `mineral_2` | The class |\n"
        "| `depth_*` | Band depth |\n"
        "| `*_n` | How many looks |\n"
        "| Not a layer | ignored |\n")
    assert layer_note("mineral_2", notes) == "The class"
    assert layer_note("depth_1", notes) == "Band depth"
    assert layer_note("depth_1_n", notes) == "How many looks"      # a later row overrides
    assert layer_note("pv", notes) is None                         # the product's own line stays
    assert layer_notes(None) == []
