"""The command surface. Reference: docs/reference/cli.html.

Implemented in this slice: plan, run (local), exec, validate, status, report, preview, mosaic,
index build / query, plugins list / show, cache explain / diff. approve, reject, render, cache
stats / gc and index verify raise NotImplementedError naming their section; so does `-p/--patch`
(09 section 3) and any executor but local (08).

Exit codes: 0 ok; 1 invalid or failed; 2 valid but over budget (plan, run).
"""
from __future__ import annotations

import json
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import click

from stratum import __version__
from stratum.plugins import GROUPS, registered, resolve


def _guarded(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Run a command body; a NotImplementedError or a planning error becomes a clean message."""
    from stratum.access import SourceError
    from stratum.plan import PlanError

    try:
        return fn(*args, **kwargs)
    except NotImplementedError as e:
        raise click.ClickException(f"not implemented in this slice: {e}") from None
    except (PlanError, SourceError) as e:
        raise click.ClickException(str(e)) from None


def _todo(section: str) -> None:
    raise NotImplementedError(f"see docs/reference/cli.html#{section}")


def _set_asset_cache(path: str | None) -> None:
    """`--asset-cache` becomes `$STRATUM_ASSET_CACHE` for this process and every spawned
    worker, which is the one place `asset_cache_for` reads it (12 section 4)."""
    if path is not None:
        import os

        from stratum.access import ASSET_CACHE_ENV

        os.environ[ASSET_CACHE_ENV] = str(Path(path).expanduser().resolve())


def _preflight(doc: dict, executor: str, workers: int | None) -> bool:
    """Print the executor's preflight checks against a plan (08 section 1); True if any failed."""
    from stratum import console
    from stratum.executors.preflight import failed, preflight, render

    if executor == "slurm":
        return False
    checks = preflight(doc, executor, workers=workers)
    click.echo("\n" + console.render_markdown(render(checks, executor)), nl=False)
    return bool(failed(checks))


def _run_dir(run: str, root: str | None) -> Path:
    """`--run` is a run directory, or a run id under `{root}/runs/`."""
    p = Path(run)
    if p.is_dir():
        return p
    if root is not None and (Path(root) / "runs" / run).is_dir():
        return Path(root) / "runs" / run
    raise click.ClickException(f"{run!r} is neither a run directory nor a run id under "
                               f"{root or '<--root not given>'}/runs")


@click.group()
@click.version_option(__version__)
def main() -> None:
    """Stratum - cost-function-driven mosaics."""


# ------------------------------------------------------------------------------------------ plan
@main.command()
@click.option("-m", "--manifest", required=True, type=click.Path(exists=True))
@click.option("-p", "--patch", multiple=True)
@click.option("--out", type=click.Path())
@click.option("--asset-cache", type=click.Path(), default=None,
              help="Node-local directory the plan stages remote assets into (12 section 4); "
                   "default $STRATUM_ASSET_CACHE, else {root}/assets. Name the same one on run.")
@click.option("--executor", type=click.Choice(["local", "slurm", "aws"]), default="local",
              help="Which executor's preflight checks to run against the plan: disk and wall "
                   "time for local; credentials, the worker function and cost for aws.")
@click.option("--json", "as_json", is_flag=True, help="Print the plan summary as JSON.")
@click.option("--plain", is_flag=True, help="Unstyled output. Implied when stdout is not a terminal, or NO_COLOR is set.")
@click.option("-v", "--verbose", is_flag=True,
              help="Show INFO log records as well as warnings: which reader opened each role, the Earthdata auth path taken, index reuse.")
def plan(manifest: str, patch: tuple[str, ...], out: str | None, asset_cache: str | None,
         executor: str, as_json: bool, plain: bool, verbose: bool) -> None:
    """Resolve a manifest, freeze the granule set, write the work list, report the fan-out."""
    from stratum import console
    from stratum.plan import plan_run

    console.set_plain(plain)
    console.configure_logging(plain, verbose)
    _set_asset_cache(asset_cache)
    result = _guarded(plan_run, manifest, out, patch)
    if as_json:
        click.echo(json.dumps({"run_id": result.run_id, "run_dir": str(result.run_dir),
                               "counts": result.counts, "over_budget": result.over_budget,
                               "budget_problems": result.budget_problems}, indent=2))
    else:
        click.echo(console.render_markdown(result.report), nl=False)
        click.echo(f"\nplan written to {console.emphasis(str(result.run_dir))}")
    if result.over_budget:
        click.echo("OVER BUDGET: " + "; ".join(result.budget_problems), err=True)
        sys.exit(2)
    if not as_json and _preflight(result.document, executor, None):
        sys.exit(2)


@main.command()
@click.option("-m", "--manifest", type=click.Path(exists=True))
@click.option("-p", "--patch", multiple=True)
@click.option("--from-provenance", type=click.Path(exists=True))
@click.option("--executor", type=click.Choice(["local", "slurm", "aws"]), default="local")
@click.option("--workers", type=int, default=None,
              help="local: pool size, default one per core. aws: invocations in flight, "
                   "default $STRATUM_LAMBDA_CONCURRENCY else 32.")
@click.option("--out", type=click.Path(), help="Run directory; default {root}/runs/{run_id}.")
@click.option("--asset-cache", type=click.Path(), default=None,
              help="Node-local directory remote assets are staged into (12 section 4); "
                   "default $STRATUM_ASSET_CACHE, else {root}/assets.")
@click.option("--dry-run", is_flag=True, help="Equivalent to plan.")
@click.option("--plain", is_flag=True, help="Unstyled output. Implied when stdout is not a terminal, or NO_COLOR is set.")
@click.option("-v", "--verbose", is_flag=True,
              help="Show INFO log records as well as warnings: which reader opened each role, the Earthdata auth path taken, index reuse.")
def run(manifest: str | None, patch: tuple[str, ...], from_provenance: str | None,
        executor: str, workers: int | None, out: str | None, asset_cache: str | None,
        dry_run: bool, plain: bool, verbose: bool) -> None:
    """Plan and execute every stage."""
    from stratum import console
    from stratum.executors import (
        ExecutionError,
        executor_available,
        executor_suits_root,
        root_is_reachable,
        run_all,
    )
    from stratum.plan import BudgetExceeded, plan_run

    console.set_plain(plain)
    console.configure_logging(plain, verbose)
    _set_asset_cache(asset_cache)
    _guarded(executor_available, executor)
    if from_provenance is not None:
        _guarded(_todo, "run")  # --from-provenance re-runs a frozen index: 10 section 2
    if manifest is None:
        raise click.UsageError("-m/--manifest is required")
    _guarded(executor_suits_root, manifest, executor)
    _guarded(root_is_reachable, manifest)
    result = _guarded(plan_run, manifest, out, patch)
    click.echo(console.render_markdown(result.report), nl=False)
    if result.over_budget:
        click.echo(console.warn("OVER BUDGET: ") + "; ".join(result.budget_problems), err=True)
        if result.refused:
            sys.exit(2)
    if _preflight(result.document, executor, workers):
        raise click.ClickException("preflight failed; nothing was dispatched")
    if dry_run:
        return
    try:
        execution = run_all(result.run_dir, workers, executor)
    except BudgetExceeded as e:
        click.echo(str(e), err=True)
        sys.exit(2)
    except ExecutionError as e:
        raise click.ClickException(str(e)) from None
    click.echo("")
    click.echo(console.rule("execution"))
    rows = [(stage, s["items"], s["hits"], f"{s['seconds']:.2f}")
            for stage, s in execution["stages"].items()]
    total = sum(s["seconds"] for s in execution["stages"].values())
    rows.append(("total", sum(r[1] for r in rows), sum(r[2] for r in rows), f"{total:.2f}"))
    click.echo(console.summary_table(rows, ("stage", "items", "hits", "seconds")))
    click.echo("")
    click.echo(f"{console.ok('finished')}  {console.emphasis(result.run_id)}")
    click.echo(f"products  {result.document['products_dir']}")


@main.command()
@click.option("--bundle", required=True,
              help="s3://bucket/prefix/ holding the manifest and the files beside it.")
@click.option("-m", "--manifest", required=True,
              help="The manifest's path inside the bundle.")
@click.option("--workers", type=int, default=None, help="Invocations in flight; as for run.")
@click.option("--dry-run", is_flag=True, help="Plan and preflight; dispatch nothing.")
@click.pass_context
def orchestrate(ctx: click.Context, bundle: str, manifest: str, workers: int | None,
                dry_run: bool) -> None:
    """Run a staged manifest from inside the deployment: `run --executor aws`, detached.

    What a task runs so that a run does not depend on the machine that started it (08 section
    1). It copies the bundle out of the bucket, loads the Earthdata credential the way a worker
    does, and then is `stratum run` - the same plan, the same dispatch, the same Finalize.
    """
    from stratum.executors.aws import AwsExecutorError, fetch_bundle
    from stratum.executors.awslambda import HandlerError, load_credentials
    from stratum.storage import StorageError

    try:
        root = fetch_bundle(bundle)
        load_credentials()
    except (AwsExecutorError, HandlerError, StorageError) as e:
        raise click.ClickException(str(e)) from None
    path = root / manifest
    if not path.is_file():
        raise click.ClickException(f"the bundle {bundle} holds no {manifest}")
    ctx.invoke(run, manifest=str(path), executor="aws", workers=workers, dry_run=dry_run,
               plain=True, verbose=True)


@main.command("exec")
@click.option("--plan", "plan_dir", required=True, type=click.Path(exists=True))
@click.option("--stage", required=True,
              type=click.Choice(["regrid", "resolve", "reduce", "publish"]))
@click.option("--index", "item", required=True, type=int)
@click.option("--asset-cache", type=click.Path(), default=None,
              help="Node-local directory remote assets are staged into (12 section 4); "
                   "default $STRATUM_ASSET_CACHE, else {root}/assets.")
def exec_(plan_dir: str, stage: str, item: int, asset_cache: str | None) -> None:
    """The single worker entrypoint: one work item of one stage (08 section 1)."""
    from stratum.executors import exec_item

    _set_asset_cache(asset_cache)
    result = _guarded(exec_item, plan_dir, stage, item)
    click.echo(json.dumps(result, sort_keys=True))


@main.command()
@click.option("--run", "run_id", required=True, help="Run directory, or run id under --root.")
@click.option("--root", type=click.Path(), default=None)
@click.option("--failed", is_flag=True, help="List failed work items with their errors.")
def status(run_id: str, root: str | None, failed: bool) -> None:
    """Per-stage progress of a run, from the work lists and their results files."""
    from stratum.plan import STAGES, read_results, read_work

    run_dir = _run_dir(run_id, root)
    click.echo(f"run directory: {run_dir}")
    click.echo(f"{'stage':8} {'items':>6} {'done':>6} {'ok':>6} {'failed':>6} {'hits':>6}")
    for stage in STAGES:
        try:
            n = len(read_work(run_dir, stage))
        except FileNotFoundError:
            click.echo(f"{stage:8} (no work list)")
            continue
        results = read_results(run_dir, stage) or []
        ok = sum(1 for r in results if r.get("ok"))
        bad = [r for r in results if not r.get("ok")]
        hits = sum(1 for r in results if r.get("hit"))
        click.echo(f"{stage:8} {n:6} {len(results):6} {ok:6} {len(bad):6} {hits:6}")
        if failed:
            for r in bad:
                click.echo(f"  [{r['index']}] {r.get('error')}")


@main.command()
@click.option("--run", "run_id", required=True, help="Run directory, or run id under --root.")
@click.option("--root", type=click.Path(), default=None)
def report(run_id: str, root: str | None) -> None:
    """Print the run report (report.md)."""
    from stratum.plan import REPORT_NAME

    path = _run_dir(run_id, root) / REPORT_NAME
    if not path.is_file():
        raise click.ClickException(f"no {REPORT_NAME} under {path.parent}")
    click.echo(path.read_text(), nl=False)


@main.command()
@click.option("--run", "run_id", required=True)
def approve(run_id: str) -> None:
    """Release a run paused at the budget gate (08 section 3)."""
    _guarded(_todo, "approve")


@main.command()
@click.option("--run", "run_id", required=True)
def reject(run_id: str) -> None:
    """Cancel a run paused at the budget gate (08 section 3)."""
    _guarded(_todo, "approve")


@main.command()
@click.option("--run", "run_id", required=True)
@click.option("--mapper", required=True)
def render(run_id: str, mapper: str) -> None:
    """Re-render from published data without re-running the pipeline (07 section 5)."""
    _guarded(_todo, "render")


# ----------------------------------------------------------------------------------------- cache
# --------------------------------------------------------------------------------------- preview
@main.command()
@click.option("--root", default=".", type=click.Path(),
              help="Storage root, or the products directory itself. May be an s3:// prefix.")
@click.option("--port", type=int, default=8787, help="0 asks the OS for a free port.")
@click.option("--host", default="127.0.0.1", show_default=True,
              help="Loopback by default: the server has no authentication.")
@click.option("--open/--no-open", "open_browser", default=True,
              help="Open the viewer in a browser once the server is up.")
def preview(root: str, port: int, host: str, open_browser: bool) -> None:
    """Serve a map of a published products tree.

    Reads the STAC that publish already wrote (07 section 6), so the run picker is the run
    directories and the layer picker is the assets each item declares. Renders tiles with
    rasterio, which is what makes it work over `gtiff` output as well as `cog`.
    """
    import webbrowser

    from stratum.preview.catalog import Products
    from stratum.preview.server import serve

    products = Products.open(root)
    runs = products.run_ids()
    if not runs:
        raise click.ClickException(
            f"no published runs under {products.uri} - point --root at a storage root "
            f"(the directory holding products/) or at the products directory itself")

    httpd = serve(products, host=host, port=port)
    url = f"http://{host}:{httpd.server_address[1]}/"
    click.echo(f"{products.uri}\n{len(runs)} run(s): {', '.join(runs)}\n\n  {url}\n")
    click.echo("Ctrl-C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        click.echo("")
    finally:
        httpd.server_close()


# ---------------------------------------------------------------------------------------- mosaic
@main.command()
@click.option("--root", default=".", type=click.Path(),
              help="Storage root, or the products directory itself. May be an s3:// prefix.")
@click.option("--run", "run_id", required=True, help="A published run id under the products root.")
@click.option("--layer", "layers", multiple=True,
              help="Only this asset (repeatable). Default: every data and visual raster.")
@click.option("--period", "periods", multiple=True,
              help="Only this period directory, e.g. 20250101_20251231 (repeatable).")
@click.option("--force", is_flag=True, help="Rebuild mosaics that already exist.")
@click.option("--workers", type=int, default=2, show_default=True,
              help="Layers built at once; each also uses every core inside GDAL.")
def mosaic(root: str, run_id: str, layers: tuple[str, ...], periods: tuple[str, ...],
           force: bool, workers: int) -> None:
    """Merge a published run's tiles into one web-mercator COG per layer.

    Reads the run's STAC items, writes `products/{run}/mosaic/{period}/{asset}.tif` and records
    each on the run's `collection.json`. The file a map server - the preview, or MMGIS through
    TiTiler - reads one block of per map tile, at any zoom.
    """
    import logging
    import os
    import time

    from stratum.preview.catalog import Products
    from stratum.publish.mosaic import ECS_METADATA_ENV, run_mosaics

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    products = Products.open(root)
    if products.workspace.remote and not os.environ.get(ECS_METADATA_ENV):
        # Streaming a run's tiles out of the bucket to a laptop and the mosaics back up is
        # gigabytes each way per layer. The task does it inside the region.
        raise click.ClickException(
            f"{products.uri} is a bucket: build its mosaics in AWS, not here -\n\n"
            f"  make cloud-mosaic RUN={run_id}\n\n"
            f"`stratum mosaic` runs against a bucket only inside the ECS task.")
    if run_id not in products.run_ids():
        raise click.ClickException(f"no published run {run_id!r} under {products.uri}")
    started = time.monotonic()
    try:
        results = run_mosaics(products, run_id, layers=layers or None, periods=periods or None,
                              force=force, workers=workers)
    except ValueError as e:
        raise click.ClickException(str(e)) from None
    for job, status in results:
        click.echo(f"{status:8} {job.rel}  ({len(job.sources)} tile(s))")
    built = sum(s == "built" for _, s in results)
    failed = [job.rel for job, s in results if s == "failed"]
    click.echo(f"{built} built, {len(results) - built - len(failed)} already present, "
               f"{len(failed)} failed, {time.monotonic() - started:.0f}s")
    if failed:
        raise click.ClickException(f"{len(failed)} layer(s) failed; re-run to build them: "
                                   + ", ".join(failed))


# ----------------------------------------------------------------------------------------- mmgis
@main.group()
def mmgis() -> None:
    """Publish to an MMGIS instance (07 section 5)."""


@mmgis.command("publish")
@click.option("--root", default=".", type=click.Path(),
              help="Storage root, or the products directory itself. May be an s3:// prefix.")
@click.option("--run", "run_id", required=True, help="A published, mosaicked run id.")
@click.option("--mission", required=True,
              help="The MMGIS mission to publish into. Created if it does not exist.")
@click.option("--url", envvar="MMGIS_URL", default=None,
              help="The MMGIS base URL, e.g. http://10.0.0.5:8888. Default: $MMGIS_URL.")
@click.option("--layer", "layers", multiple=True,
              help="Only this asset (repeatable). Default: every data mosaic the run has.")
@click.option("--label", default=None,
              help="The header the run's layers sit under. Default: the collection's title, "
                   "else the run id.")
@click.option("--visible", multiple=True, help="An asset to switch on at load (repeatable).")
@click.option("--href-base", default=None,
              help="The products directory as MMGIS's tile server names it. Default: the "
                   "products root's own s3:// URI.")
@click.option("--stac/--no-stac", default=True,
              help="Register each class layer in MMGIS's STAC catalogue, which is where MMGIS "
                   "reads the class names from (default). --no-stac writes plain COG layers "
                   "carrying their own legends, for an MMGIS that cannot read one from STAC.")
@click.option("--about", type=click.Path(exists=True, dir_okay=False, path_type=Path), default=None,
              help="A Markdown file describing the run: what the header's Information button "
                   "shows. A table in it whose first column names layers in backticks "
                   "(`depth_1`, `depth_*`) also describes each layer. Default: one line "
                   "naming the run.")
@click.option("--dry-run", is_flag=True,
              help="Print the header that would be written and send nothing.")
def mmgis_publish(root: str, run_id: str, mission: str, url: str | None,
                  layers: tuple[str, ...], label: str | None, visible: tuple[str, ...],
                  href_base: str | None, stac: bool, about: Path | None, dry_run: bool) -> None:
    """Add a run's layer mosaics to an MMGIS mission, one layer per mosaic.

    No raster is copied: each layer points MMGIS's TiTiler at the mosaic where it lies, so the
    MMGIS task needs read access to the bucket. The run's layers go under one header, which a
    second publish replaces; the rest of the mission is left alone. The API token is read from
    $MMGIS_TOKEN and must be allowed to edit the mission's configuration.
    """
    import json as _json
    import logging
    import os

    from stratum.preview.catalog import Products
    from stratum.publish.mmgis import MMGIS, TOKEN_ENV, MMGISError, publish

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    products = Products.open(root)
    if run_id not in products.run_ids():
        raise click.ClickException(f"no published run {run_id!r} under {products.uri}")
    client = None
    if not dry_run:
        token = os.environ.get(TOKEN_ENV, "")
        if not url or not token:
            raise click.ClickException(
                f"publishing needs the MMGIS URL (--url or $MMGIS_URL) and an API token in "
                f"${TOKEN_ENV}. Use --dry-run to see what would be written.")
        client = MMGIS(url, token)
    try:
        header = publish(products, run_id, client, mission, href_base=href_base,
                         layers=layers or None, label=label, visible=visible, stac=stac,
                         about=about.read_text() if about else None)
    except (ValueError, MMGISError) as e:
        raise click.ClickException(str(e)) from None
    if dry_run:
        click.echo(_json.dumps(header, indent=2))
        return
    for layer in header["sublayers"]:
        click.echo(f"published {layer['name']}  ->  {layer['url']}")
    click.echo(f"{len(header['sublayers'])} layer(s) under {header['name']!r} in mission "
               f"{mission!r} at {url}")


@main.group()
def cache() -> None:
    """Content-addressed artifacts (06 section 6)."""


@cache.command("explain")
@click.argument("key", type=click.Path(exists=True))
def cache_explain(key: str) -> None:
    """Print the .inputs.json that produced KEY (an artifact path, its directory or the sidecar)."""
    from stratum.cache import CacheRoot

    path = Path(key)
    try:
        doc = CacheRoot(path.parent).explain(path)
    except FileNotFoundError as e:
        raise click.ClickException(str(e)) from None
    click.echo(json.dumps(doc, indent=2, sort_keys=True))


@cache.command("diff")
@click.argument("key_a", type=click.Path(exists=True))
@click.argument("key_b", type=click.Path(exists=True))
def cache_diff(key_a: str, key_b: str) -> None:
    """Which inputs differ between two artifacts - the answer to "why did this miss?"."""
    from stratum.cache import CacheRoot

    try:
        diff = CacheRoot(Path(key_a).parent).diff(Path(key_a), Path(key_b))
    except FileNotFoundError as e:
        raise click.ClickException(str(e)) from None
    if not diff:
        click.echo("identical inputs")
    for field, (a, b) in diff.items():
        click.echo(f"{field}: {a!r} -> {b!r}")


@cache.command("stats")
def cache_stats() -> None:
    _guarded(_todo, "cache")


@cache.command("gc")
def cache_gc() -> None:
    _guarded(_todo, "cache")


# ----------------------------------------------------------------------------------------- index
@main.group()
def index() -> None:
    """The granule index: built ahead of a run, never queried live (12 section 5)."""


@index.command("build")
@click.option("-m", "--manifest", required=True, type=click.Path(exists=True))
@click.option("--collection", multiple=True, help="Restrict to these collections.")
@click.option("--since", type=click.DateTime(), default=None,
              help="Refresh an existing index: fetch only rows revised since this instant (a "
                   "local source: file mtime) and merge them in; every other row is kept.")
def index_build(manifest: str, collection: tuple[str, ...], since: datetime | None) -> None:
    """Populate inputs.index_location from inputs.source: a local directory, or CMR scoped to
    the manifest's AOI and time range (12 section 5). Metadata only - no pixel is fetched.
    With --since the revised rows replace their earlier versions in the existing index."""
    from stratum.index import read_index
    from stratum.manifest import load_manifest
    from stratum.plan import build_index_from_manifest

    m = load_manifest(manifest)
    src = m.inputs.source
    if src is not None:
        click.echo(f"source: {src.kind}" + (f" ({src.provider})" if src.provider else ""))
    path = _guarded(build_index_from_manifest, m, collections=collection or None, since=since)
    frame = read_index(path)
    click.echo(f"wrote {path}: {len(frame)} row(s), {frame['granule_id'].nunique()} granule(s)")
    for name, rows in frame.groupby("collection", sort=True):
        versions = ", ".join(sorted(set(rows["collection_version"].astype(str))))
        sums = sum(1 for c in rows["checksums"] if c)
        click.echo(f"  {name:14} {len(rows):6} row(s)  version {versions or '-':6}  "
                   f"{sums} with checksums  {rows['datetime'].min():%Y-%m-%dT%H:%M} .. "
                   f"{rows['datetime'].max():%Y-%m-%dT%H:%M}")
    if len(frame):
        click.echo(f"time span: {frame['datetime'].min().isoformat()} .. "
                   f"{frame['datetime'].max().isoformat()}")


@index.command("query")
@click.option("--index", "index_path", required=True, type=click.Path(exists=True),
              help="An inputs.index_location directory, or a parquet file.")
@click.option("--bbox", default=None, help="W,S,E,N in degrees.")
@click.option("--start", type=click.DateTime(), default=None)
@click.option("--end", type=click.DateTime(), default=None)
@click.option("--collection", multiple=True)
@click.option("--limit", type=int, default=10, help="Rows to print.")
def index_query(index_path: str, bbox: str | None, start: datetime | None, end: datetime | None,
                collection: tuple[str, ...], limit: int) -> None:
    """Ad-hoc query against a built index: a count and the first rows."""
    from stratum.index import query_index, read_index

    box = None
    if bbox:
        parts = [float(v) for v in bbox.split(",")]
        if len(parts) != 4:
            raise click.UsageError("--bbox is W,S,E,N")
        box = (parts[0], parts[1], parts[2], parts[3])
    from pathlib import Path as _P

    from stratum.index import INDEX_FILE

    target = _P(index_path)
    if target.is_dir():
        target = target / INDEX_FILE
    frame = query_index(read_index(target), bbox=box, start=start, end=end,
                        collections=collection or None)
    click.echo(f"{len(frame)} row(s), {frame['granule_id'].nunique()} granule(s)")
    for _, row in frame.head(limit).iterrows():
        w, s, e, n = row["bbox"]
        click.echo(f"{row['granule_id']:34} {row['collection']:12} "
                   f"{row['datetime'].isoformat()}  [{w:.3f}, {s:.3f}, {e:.3f}, {n:.3f}]  "
                   f"build {row['build_version'] or '-'}")


@index.command("verify")
@click.option("-m", "--manifest", required=True, type=click.Path(exists=True))
def index_verify(manifest: str) -> None:
    _guarded(_todo, "index")


# --------------------------------------------------------------------------------------- plugins
@main.group()
def plugins() -> None:
    """What this environment provides."""


@plugins.command("list")
@click.option("--kind", type=click.Choice(sorted(GROUPS)), default=None)
def plugins_list(kind: str | None) -> None:
    for k, group in GROUPS.items():
        if kind is not None and k != kind:
            continue
        found = registered(k)
        click.echo(f"{k:8} ({group})")
        for name, target in sorted(found.items()):
            click.echo(f"  {name:20} {target}")
        if not found:
            click.echo("  (none)")


_SHOWN = ("capability", "halo", "required_roles", "required_aux", "required_layers", "space",
          "outputs", "collections")


@plugins.command("show")
@click.argument("ref")
@click.option("--kind", type=click.Choice(sorted(GROUPS)), default=None,
              help="Which registry to look the name up in; tried in turn when omitted.")
def plugins_show(ref: str, kind: str | None) -> None:
    """Resolve REF (entry-point name or module:Class) and print what it declares."""
    from stratum.resolve import plugin_version

    kinds = [kind] if kind else list(GROUPS)
    cls = None
    for k in kinds:
        try:
            cls = resolve(k, ref)
            kind = k
            break
        except (LookupError, ImportError, AttributeError):
            continue
    if cls is None:
        raise click.ClickException(f"{ref!r} does not resolve as any of {kinds}")
    click.echo(f"ref:      {ref}")
    click.echo(f"kind:     {kind}")
    click.echo(f"class:    {cls.__qualname__}")
    click.echo(f"module:   {cls.__module__}")
    click.echo(f"version:  {plugin_version(cls)}")
    # A plugin may set a declaration in __init__ (from its parameters), so read them off an
    # instance built with the defaults when there is one; the class otherwise.
    try:
        source: Any = cls()
    except Exception:  # noqa: BLE001 - a plugin needing arguments is shown from its class
        source = cls
    for attr in _SHOWN:
        if hasattr(source, attr):
            value = getattr(source, attr)
            if attr == "outputs" and all(hasattr(b, "name") for b in value or ()):
                value = tuple(b.name for b in value)
            click.echo(f"{attr + ':':18}{value!r}")
    doc = (cls.__doc__ or "").strip().splitlines()
    if doc:
        click.echo(f"doc:      {doc[0]}")


# -------------------------------------------------------------------------------------- validate
@main.command()
@click.option("-m", "--manifest", required=True, type=click.Path(exists=True))
@click.option("-p", "--patch", multiple=True)
def validate(manifest: str, patch: tuple[str, ...]) -> None:
    """Everything spec 09 section 5 checks without data, and nothing else."""
    from pydantic import ValidationError

    from stratum.manifest import load_manifest, validate_static

    try:
        m = _guarded(load_manifest, manifest, patch)
    except ValidationError as e:
        raise click.ClickException(f"{manifest} is not a valid manifest:\n{e}") from None
    except (ValueError, TypeError) as e:
        raise click.ClickException(f"{manifest}: {e}") from None
    problems = validate_static(m)
    if problems:
        click.echo(f"{manifest}: {len(problems)} problem(s)")
        for p in problems:
            click.echo(f"  - {p}")
        sys.exit(1)
    click.echo(f"{manifest}: ok (run_id {m.run_id})")
